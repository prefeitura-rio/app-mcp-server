"""SIGTERM sob a uvicorn de verdade: a linha do buffer chega ao BigQuery (CHATR-499).

O que este teste prende:

1. Em SIGTERM, o que estava no buffer de escrita do BigQuery é gravado antes de
   o processo morrer. É o contrato que o rollout do Kubernetes exige: cada pod
   que sai leva um lote em memória, e sem o flush ele some em silêncio.
2. Se o BigQuery estiver fora do ar nessa hora, a linha cai na DLQ em arquivo
   (o Redis também está inacessível) em vez de se perder.
3. O teardown do lifespan do FastMCP NÃO roda em SIGTERM (premissa C1 do ADR
   CHATR-146). Quem drena é o handler que `src.utils.bigquery` instala no
   import, antes de a uvicorn capturar os sinais: ela o guarda como "anterior",
   restaura ao sair de `serve()` e re-levanta o sinal.

Por que subprocesso: o comportamento depende do handler de sinal da uvicorn e
de o processo morrer de fato por ele. Dentro do pytest, `signal.signal` não
funciona fora da thread principal e um SIGTERM de verdade mataria a suíte.

Só a API pública de `src.utils.bigquery` é usada no filho (`enqueue_bigquery_row`
e o atributo de módulo `get_bigquery_client`), de propósito: o teste precisa
passar antes e depois de o estado interno do módulo ser reorganizado.

Isolamento: o filho roda com `cwd=tmp_path`, porque a partir da raiz do
repositório `src/config/env.py` carregaria `src/config/.env`, que pode ter
credenciais reais. O ambiente é montado do zero e o cliente do BigQuery é
sempre um dublê. Só dados sintéticos.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[4]
CI_ENV = PROJECT_ROOT / ".github" / "ci.env"

TABELA = "projeto-sintetico.dataset_sintetico.tabela_sigterm"
LINHA = {"id_sintetico": "linha-sigterm-0001", "valor": 1}

PRAZO_SUBIDA_SEGUNDOS = 60.0
PRAZO_ENCERRAMENTO_SEGUNDOS = 30.0
LINHAS_DE_SAIDA_NO_DIAGNOSTICO = 60


# Roda no processo filho. Usa só a API pública de `src.utils.bigquery`.
SCRIPT_DO_FILHO = '''
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

config = json.loads(sys.argv[1])
sys.path.insert(0, config["raiz"])

from src.utils import bigquery  # noqa: E402


class ClienteFalso:
    """Dublê do cliente do BigQuery: grava cada insert num JSONL, com flush."""

    def insert_rows_json(self, tabela, linhas, **kwargs):
        if config["bigquery_fora"]:
            raise ConnectionError("BigQuery fora do ar (dublê do teste)")
        with open(config["arquivo_inserts"], "a", encoding="utf-8") as arquivo:
            arquivo.write(json.dumps({"tabela": tabela, "linhas": linhas}) + "\\n")
            arquivo.flush()
        return []


bigquery.get_bigquery_client = lambda: ClienteFalso()

from fastmcp import FastMCP  # noqa: E402


@asynccontextmanager
async def lifespan(_servidor):
    Path(config["arquivo_inicio"]).write_text("startup do lifespan rodou")
    try:
        yield {}
    finally:
        Path(config["arquivo_teardown"]).write_text("teardown do lifespan rodou")


mcp = FastMCP("bq-sigterm-teste", lifespan=lifespan)

# O flush periódico está desligado na prática (intervalo de 3600 s no ambiente):
# a linha só sai do buffer pelo SIGTERM.
bigquery.enqueue_bigquery_row(config["tabela"], config["linha"])

mcp.run(
    transport="streamable-http",
    host="127.0.0.1",
    port=config["porta"],
    stateless_http=True,
    show_banner=False,
)
'''


@dataclass
class Filho:
    """O processo filho e os arquivos pelos quais o teste o observa."""

    processo: subprocess.Popen
    porta: int
    arquivo_inserts: Path
    arquivo_inicio: Path
    arquivo_teardown: Path
    arquivo_saida: Path
    diretorio_dlq: Path


def _porta_livre() -> int:
    """Pede uma porta ao SO (bind em 0) e a solta para o filho usar."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _ler_ci_env() -> dict:
    """Lê `.github/ci.env` (KEY=VALUE; ignora comentário e linha vazia)."""
    variaveis = {}
    for linha in CI_ENV.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#") or "=" not in linha:
            continue
        chave, valor = linha.split("=", 1)
        variaveis[chave.strip()] = valor
    return variaveis


def _ambiente_isolado(tmp_path: Path, os_environ: dict) -> dict:
    """Ambiente do filho montado do zero: nada herdado além de PATH e locale."""
    ambiente = {
        nome: os_environ[nome]
        for nome in ("PATH", "LANG", "LC_ALL")
        if nome in os_environ
    }
    ambiente.update(_ler_ci_env())
    ambiente.update(
        {
            # Redis inacessível: a DLQ tem de cair no arquivo sob DATA_DIR.
            "REDIS_URL": "redis://127.0.0.1:1/0",
            "MONGODB_URL": "mongodb://127.0.0.1:1",
            "DATA_DIR": str(tmp_path),
            "HOME": str(tmp_path),
            "GCP_SERVICE_ACCOUNT_CREDENTIALS": "e30=",
            # O flush periódico não pode interferir: a linha só sai por SIGTERM.
            "BIGQUERY_FLUSH_INTERVAL_SECONDS": "3600",
        }
    )
    return ambiente


def _cauda_da_saida(arquivo_saida: Path) -> str:
    """Final da saída (stdout e stderr) do filho, para a mensagem do assert."""
    try:
        linhas = arquivo_saida.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
    except OSError as erro:
        return f"(saída do filho ilegível: {erro})"
    return "\n".join(linhas[-LINHAS_DE_SAIDA_NO_DIAGNOSTICO:]) or "(saída vazia)"


def _diagnostico(filho: Filho) -> str:
    return f"\n--- final da saída do filho ---\n{_cauda_da_saida(filho.arquivo_saida)}"


def _esperar_aceitar_conexao(filho: Filho) -> None:
    """Espera a porta aceitar conexão TCP, com prazo e sem sleep fixo.

    Quando a uvicorn aceita conexão, já passou por `capture_signals`: o handler
    dela está instalado por cima do nosso, que é a situação de produção.
    """
    prazo = time.monotonic() + PRAZO_SUBIDA_SEGUNDOS
    while time.monotonic() < prazo:
        codigo = filho.processo.poll()
        assert codigo is None, (
            f"o filho terminou antes de aceitar conexão (código {codigo})"
            + _diagnostico(filho)
        )
        try:
            with socket.create_connection(("127.0.0.1", filho.porta), timeout=0.5):
                return
        except OSError:
            time.sleep(0.05)
    pytest.fail(
        f"o filho não aceitou conexão na porta {filho.porta} em "
        f"{PRAZO_SUBIDA_SEGUNDOS:.0f} s" + _diagnostico(filho)
    )


@contextmanager
def _filho_em_execucao(tmp_path: Path, *, bigquery_fora: bool):
    """Sobe o servidor num subprocesso e garante o kill no final."""
    arquivo_saida = tmp_path / "saida_do_filho.log"
    config = {
        "raiz": str(PROJECT_ROOT),
        "porta": _porta_livre(),
        "tabela": TABELA,
        "linha": LINHA,
        "bigquery_fora": bigquery_fora,
        "arquivo_inserts": str(tmp_path / "inserts.jsonl"),
        "arquivo_inicio": str(tmp_path / "inicio.marcador"),
        "arquivo_teardown": str(tmp_path / "teardown.marcador"),
    }
    with arquivo_saida.open("wb") as saida:
        processo = subprocess.Popen(
            [sys.executable, "-u", "-c", SCRIPT_DO_FILHO, json.dumps(config)],
            cwd=tmp_path,
            env=_ambiente_isolado(tmp_path, dict(os.environ)),
            stdin=subprocess.DEVNULL,
            stdout=saida,
            stderr=subprocess.STDOUT,
        )
        filho = Filho(
            processo=processo,
            porta=config["porta"],
            arquivo_inserts=Path(config["arquivo_inserts"]),
            arquivo_inicio=Path(config["arquivo_inicio"]),
            arquivo_teardown=Path(config["arquivo_teardown"]),
            arquivo_saida=arquivo_saida,
            diretorio_dlq=tmp_path / "bq_dlq",
        )
        try:
            _esperar_aceitar_conexao(filho)
            yield filho
        finally:
            if processo.poll() is None:
                processo.kill()
            processo.wait()


def _enviar_sigterm_e_esperar(filho: Filho) -> int:
    """Envia SIGTERM ao filho e espera o fim, com prazo."""
    filho.processo.send_signal(signal.SIGTERM)
    try:
        return filho.processo.wait(timeout=PRAZO_ENCERRAMENTO_SEGUNDOS)
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"o filho não terminou em {PRAZO_ENCERRAMENTO_SEGUNDOS:.0f} s após o "
            "SIGTERM (no Kubernetes isso vira SIGKILL e perde o buffer)"
            + _diagnostico(filho)
        )


def _inserts_registrados(filho: Filho) -> list:
    if not filho.arquivo_inserts.exists():
        return []
    return [
        json.loads(linha)
        for linha in filho.arquivo_inserts.read_text(encoding="utf-8").splitlines()
        if linha.strip()
    ]


def test_sigterm_sob_uvicorn_grava_no_bigquery_a_linha_do_buffer(tmp_path):
    """SIGTERM com uma linha no buffer: 1 insert com a linha e morte por sinal.

    O processo morre pelo próprio SIGTERM (a uvicorn re-levanta o sinal depois
    que o handler do módulo drenou o buffer), então o código de saída do Popen é
    `-SIGTERM`, o equivalente a 143 na shell. O lifespan do FastMCP inicia, mas o
    teardown dele não chega a rodar: é a premissa C1 do ADR CHATR-146, e é por
    isso que o flush não pode morar nele.
    """
    with _filho_em_execucao(tmp_path, bigquery_fora=False) as filho:
        assert _inserts_registrados(filho) == [], (
            "o buffer foi gravado antes do SIGTERM: o flush periódico não "
            "deveria ter rodado (intervalo de 3600 s)" + _diagnostico(filho)
        )
        # Sem o startup, a ausência do marcador de teardown abaixo não provaria
        # nada: o lifespan podia simplesmente nunca ter sido usado.
        assert filho.arquivo_inicio.exists(), (
            "o lifespan do FastMCP não chegou a iniciar: a conferência do "
            "teardown ao final não valeria" + _diagnostico(filho)
        )

        codigo = _enviar_sigterm_e_esperar(filho)

        assert _inserts_registrados(filho) == [{"tabela": TABELA, "linhas": [LINHA]}], (
            "esperava exatamente 1 insert com a linha que estava no buffer"
            + _diagnostico(filho)
        )
        assert codigo == -signal.SIGTERM, (
            f"esperava morrer pelo SIGTERM re-levantado (código {-signal.SIGTERM}); "
            f"veio {codigo}" + _diagnostico(filho)
        )
        assert not filho.arquivo_teardown.exists(), (
            "o teardown do lifespan do FastMCP passou a rodar em SIGTERM: a "
            "premissa C1 do ADR CHATR-146 mudou. Reavalie onde o flush do "
            "BigQuery deve morar antes de ajustar este teste." + _diagnostico(filho)
        )


def test_sigterm_com_bigquery_fora_e_redis_inacessivel_deixa_a_linha_na_dlq_em_arquivo(
    tmp_path,
):
    """BigQuery fora do ar e Redis inacessível: a linha vai para a DLQ em arquivo.

    A DLQ em arquivo fica em `DATA_DIR/bq_dlq/*.jsonl`. O encerramento é o
    mesmo do caso feliz: morte pelo SIGTERM re-levantado.
    """
    with _filho_em_execucao(tmp_path, bigquery_fora=True) as filho:
        codigo = _enviar_sigterm_e_esperar(filho)

        assert _inserts_registrados(filho) == [], (
            "o dublê do BigQuery estava fora do ar: nenhum insert deveria "
            "ter sido confirmado" + _diagnostico(filho)
        )
        arquivos = sorted(filho.diretorio_dlq.glob("*.jsonl"))
        assert arquivos, (
            f"nenhum arquivo de DLQ em {filho.diretorio_dlq}: a linha se perdeu"
            + _diagnostico(filho)
        )
        itens = [
            json.loads(linha)
            for arquivo in arquivos
            for linha in arquivo.read_text(encoding="utf-8").splitlines()
            if linha.strip()
        ]
        linhas_na_dlq = [
            linha
            for item in itens
            if item.get("table_full_name") == TABELA
            for linha in item.get("payload", [])
        ]
        assert LINHA in linhas_na_dlq, (
            f"a linha enfileirada não está na DLQ em arquivo (itens: {itens})"
            + _diagnostico(filho)
        )
        assert codigo == -signal.SIGTERM, (
            f"esperava morrer pelo SIGTERM re-levantado (código {-signal.SIGTERM}); "
            f"veio {codigo}" + _diagnostico(filho)
        )
