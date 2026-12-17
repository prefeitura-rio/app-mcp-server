"""SIGTERM sob a uvicorn de verdade: nenhuma linha do BigQuery se perde (CHATR-499).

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
4. A invariante do encerramento: **toda linha enviada está confirmada no
   BigQuery ou na DLQ em arquivo**, e o processo termina sozinho, morto pelo
   próprio SIGTERM, em menos de 30 s. Cada cenário abaixo põe a linha num lugar
   por onde ela já escapou do buffer sem estar em lugar nenhum: no meio de um
   insert que não volta (flush periódico, lote completo no pool, escrita direta
   do COR), parada na fila do pool, ou atrás de um Redis que não responde.
   Entrega ao menos uma vez: duplicata é aceita, por isso a comparação é por
   conjunto de ids, nunca por contagem.

Por que subprocesso: o comportamento depende do handler de sinal da uvicorn e
de o processo morrer de fato por ele. Dentro do pytest, `signal.signal` não
funciona fora da thread principal e um SIGTERM de verdade mataria a suíte.

Só a API pública de `src.utils.bigquery` é usada no filho (`enqueue_bigquery_row`,
`save_*_background`, `_get_write_executor` e o atributo de módulo
`get_bigquery_client`), de propósito: o teste precisa passar antes e depois de o
estado interno do módulo ser reorganizado.

Sincronia por arquivo-sinal, com prazo: o dublê do BigQuery grava um arquivo ao
entrar num insert, e o teste só manda o SIGTERM depois disso. Um insert
bloqueado do dublê não respeita o `timeout` que recebe, de propósito: é o
BigQuery mudo. Só conta como confirmado o insert que terminou.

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
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[4]
CI_ENV = PROJECT_ROOT / ".github" / "ci.env"

PROJETO = "projeto-sintetico"
DATASET = "dataset_sintetico"
TABELA = f"{PROJETO}.{DATASET}.tabela_sigterm"
LINHA = {"id_sintetico": "linha-sigterm-0001", "valor": 1}

PRAZO_SUBIDA_SEGUNDOS = 60.0
PRAZO_ENCERRAMENTO_SEGUNDOS = 30.0
LINHAS_DE_SAIDA_NO_DIAGNOSTICO = 60

# Quanto o insert do dublê fica preso nos cenários de BigQuery mudo. Maior que
# qualquer orçamento de encerramento: nenhum insert termina sozinho a tempo.
BLOQUEIO_DO_INSERT_SEGUNDOS = 10.0


# Roda no processo filho. Usa só a API pública de `src.utils.bigquery`.
SCRIPT_DO_FILHO = '''
import asyncio
import json
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

config = json.loads(sys.argv[1])
sys.path.insert(0, config["raiz"])

from src.utils import bigquery  # noqa: E402

_trava = threading.Lock()


def _anexar(caminho, objeto):
    """Acrescenta uma linha JSON ao arquivo, com flush."""
    with _trava, open(caminho, "a", encoding="utf-8") as arquivo:
        arquivo.write(json.dumps(objeto) + "\\n")
        arquivo.flush()


class ClienteFalso:
    """Dublê do cliente do BigQuery.

    Todo insert avisa que entrou (arquivo-sinal). Depois pode falhar na hora
    ("fora") ou ficar preso sem olhar o `timeout` (`bloqueio_s`). O arquivo de
    inserts só recebe o que terminou: é a confirmação.
    """

    def insert_rows_json(self, tabela, linhas, **kwargs):
        _anexar(config["arquivo_entrou"], {"tabela": tabela, "linhas": len(linhas)})
        if config["bigquery"] == "fora":
            raise ConnectionError("BigQuery fora do ar (dublê do teste)")
        if config["bloqueio_s"]:
            time.sleep(config["bloqueio_s"])
        _anexar(config["arquivo_inserts"], {"tabela": tabela, "linhas": linhas})
        return []


def _cliente_real_sem_rede():
    """`bigquery.Client` de verdade, com a rede trocada por uma sessão que falha."""
    import requests
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import bigquery as google_bigquery

    class SessaoSemRede:
        is_mtls = False

        def request(self, *args, **kwargs):
            raise requests.exceptions.ConnectionError("sem rede (dublê do teste)")

    return google_bigquery.Client(
        project="projeto-sintetico",
        credentials=AnonymousCredentials(),
        _http=SessaoSemRede(),
    )


_cliente = (
    _cliente_real_sem_rede()
    if config["bigquery"] == "real_sem_rede"
    else ClienteFalso()
)
bigquery.get_bigquery_client = lambda: _cliente

from fastmcp import FastMCP  # noqa: E402


def _enfileirar_linhas():
    for tabela, linha in config["linhas"]:
        bigquery.enqueue_bigquery_row(tabela, linha)


def _respostas():
    """Uma tarefa `save_response_in_bq_background` por id, no event loop."""
    return [
        asyncio.create_task(
            bigquery.save_response_in_bq_background(
                {"id_sintetico": id_}, "/endpoint-sintetico", "dataset_sintetico", "tabela_sigterm"
            )
        )
        for id_ in config["ids"]
    ]


def _alertas_cor():
    """Um alerta crítico (escrita direta em `cor_alerts`) e um na fila do COR."""
    comum = dict(
        user_id="usuario-sintetico-1",
        alert_type="tipo-sintetico",
        severity="critica",
        description="descricao-sintetica",
        address="endereco-sintetico",
        latitude=0.0,
        longitude=0.0,
        timestamp="2026-01-01T00:00:00",
        environment="teste",
    )
    return [
        asyncio.create_task(
            bigquery.save_cor_alert_in_bq_background(alert_id=config["ids"][0], **comum)
        ),
        asyncio.create_task(
            bigquery.save_cor_alert_to_queue_background(
                alert_id=config["ids"][1], **comum
            )
        ),
    ]


@asynccontextmanager
async def lifespan(_servidor):
    tarefas = []
    acao = config["acao"]
    if acao == "enfileirar":
        _enfileirar_linhas()
    elif acao == "lote_no_pool":
        # O lote completo dispara o flush na thread do pool que o enfileirou.
        bigquery._get_write_executor().submit(_enfileirar_linhas)
    elif acao == "respostas":
        tarefas = _respostas()
    elif acao == "alertas_cor":
        tarefas = _alertas_cor()
    # Cede o loop uma vez: cada tarefa roda até o primeiro await, ou seja, até
    # o job estar submetido ao pool. Só então o startup se declara pronto.
    await asyncio.sleep(0)
    Path(config["arquivo_inicio"]).write_text("startup do lifespan rodou")
    try:
        yield {}
    finally:
        Path(config["arquivo_teardown"]).write_text("teardown do lifespan rodou")


mcp = FastMCP("bq-sigterm-teste", lifespan=lifespan)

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
    arquivo_entrou: Path
    arquivo_inicio: Path
    arquivo_teardown: Path
    arquivo_saida: Path
    diretorio_dlq: Path
    sigterm_enviado_em: float = 0.0
    duracao_do_encerramento_s: float = 0.0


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


def _ambiente_isolado(tmp_path: Path, os_environ: dict, extra: dict = None) -> dict:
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
            # Tabelas de log sintéticas para os `save_*_background`.
            "BIGQUERY_LOGS_PROJECT_ID": PROJETO,
            "BIGQUERY_LOGS_DATASET_ID": DATASET,
            # O flush periódico não pode interferir: a linha só sai por SIGTERM.
            "BIGQUERY_FLUSH_INTERVAL_SECONDS": "3600",
        }
    )
    ambiente.update(extra or {})
    return ambiente


def _cenario(**ajustes) -> dict:
    """Configuração do filho. O padrão é um BigQuery que responde na hora.

    Chaves: `bigquery` ("ok", "fora" ou "real_sem_rede"), `bloqueio_s` (insert
    preso), `acao` (o que o lifespan faz na subida), `linhas` (pares
    `[tabela, linha]` para `enfileirar` e `lote_no_pool`) e `ids` (para
    `respostas` e `alertas_cor`).
    """
    return {
        "bigquery": "ok",
        "bloqueio_s": 0.0,
        "acao": "enfileirar",
        "linhas": [],
        "ids": [],
        **ajustes,
    }


def _linha(id_sintetico: str) -> dict:
    return {"id_sintetico": id_sintetico, "valor": 1}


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
def _filho_em_execucao(tmp_path: Path, cenario: dict, ambiente: dict = None):
    """Sobe o servidor num subprocesso e garante o kill no final."""
    arquivo_saida = tmp_path / "saida_do_filho.log"
    config = {
        "raiz": str(PROJECT_ROOT),
        "porta": _porta_livre(),
        "arquivo_inserts": str(tmp_path / "inserts.jsonl"),
        "arquivo_entrou": str(tmp_path / "entrou_no_insert.jsonl"),
        "arquivo_inicio": str(tmp_path / "inicio.marcador"),
        "arquivo_teardown": str(tmp_path / "teardown.marcador"),
        **cenario,
    }
    with arquivo_saida.open("wb") as saida:
        processo = subprocess.Popen(
            [sys.executable, "-u", "-c", SCRIPT_DO_FILHO, json.dumps(config)],
            cwd=tmp_path,
            env=_ambiente_isolado(tmp_path, dict(os.environ), ambiente),
            stdin=subprocess.DEVNULL,
            stdout=saida,
            stderr=subprocess.STDOUT,
        )
        filho = Filho(
            processo=processo,
            porta=config["porta"],
            arquivo_inserts=Path(config["arquivo_inserts"]),
            arquivo_entrou=Path(config["arquivo_entrou"]),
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


@contextmanager
def _redis_mudo():
    """Servidor TCP que aceita conexão e nunca responde: um Redis travado."""
    servidor = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    servidor.bind(("127.0.0.1", 0))
    servidor.listen(128)
    servidor.settimeout(0.2)
    conexoes = []
    parar = threading.Event()

    def _aceitar():
        while not parar.is_set():
            try:
                conexoes.append(servidor.accept()[0])
            except socket.timeout:
                continue
            except OSError:
                return

    thread = threading.Thread(target=_aceitar, name="redis-mudo", daemon=True)
    thread.start()
    try:
        yield f"redis://127.0.0.1:{servidor.getsockname()[1]}/0"
    finally:
        parar.set()
        thread.join(timeout=2)
        for conexao in conexoes:
            conexao.close()
        servidor.close()


def _ler_jsonl(caminho: Path) -> list:
    """Linhas JSON de um arquivo; ignora linha truncada por morte no meio da escrita."""
    if not caminho.exists():
        return []
    itens = []
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        if not linha.strip():
            continue
        try:
            itens.append(json.loads(linha))
        except json.JSONDecodeError:
            continue
    return itens


def _inserts_registrados(filho: Filho) -> list:
    return _ler_jsonl(filho.arquivo_inserts)


def _itens_da_dlq(filho: Filho) -> list:
    """Itens da DLQ em arquivo (`DATA_DIR/bq_dlq/*.jsonl`), de todas as tabelas."""
    return [
        item
        for arquivo in sorted(filho.diretorio_dlq.glob("*.jsonl"))
        for item in _ler_jsonl(arquivo)
    ]


def _id_da_linha(linha: dict) -> str:
    """Id sintético de uma linha, onde quer que o filho o tenha posto.

    No `save_response_in_bq` ele vai dentro de `data` (JSON em texto); no alerta
    do COR, em `alert_id`; nas demais, em `id_sintetico`.
    """
    if "id_sintetico" in linha:
        return linha["id_sintetico"]
    if "alert_id" in linha:
        return linha["alert_id"]
    return json.loads(linha["data"])["id_sintetico"]


def _ids_confirmados(filho: Filho) -> set:
    return {
        _id_da_linha(linha)
        for insert in _inserts_registrados(filho)
        for linha in insert["linhas"]
    }


def _ids_na_dlq(filho: Filho) -> set:
    return {
        _id_da_linha(linha)
        for item in _itens_da_dlq(filho)
        for linha in item.get("payload", [])
    }


def _resumo_do_destino(filho: Filho) -> str:
    return (
        f"linhas confirmadas: {len(_ids_confirmados(filho))}; "
        f"linhas na DLQ em arquivo: {len(_ids_na_dlq(filho))}"
    )


def _esperar_inserts_em_curso(filho: Filho, quantidade: int) -> None:
    """Espera o dublê avisar (arquivo-sinal) que `quantidade` inserts começaram."""
    prazo = time.monotonic() + PRAZO_SUBIDA_SEGUNDOS
    while time.monotonic() < prazo:
        codigo = filho.processo.poll()
        assert codigo is None, (
            f"o filho terminou (código {codigo}) antes de entrar em "
            f"{quantidade} insert(s)" + _diagnostico(filho)
        )
        if len(_ler_jsonl(filho.arquivo_entrou)) >= quantidade:
            return
        time.sleep(0.02)
    pytest.fail(
        f"o dublê não registrou {quantidade} insert(s) em curso em "
        f"{PRAZO_SUBIDA_SEGUNDOS:.0f} s" + _diagnostico(filho)
    )


def _enviar_sigterm(filho: Filho) -> None:
    """Envia SIGTERM ao filho e marca o instante, de onde corre o prazo."""
    filho.sigterm_enviado_em = time.monotonic()
    filho.processo.send_signal(signal.SIGTERM)


def _esperar_encerramento(filho: Filho) -> int:
    """Espera o fim do filho, com prazo contado a partir do primeiro SIGTERM."""
    restante = PRAZO_ENCERRAMENTO_SEGUNDOS - (
        time.monotonic() - filho.sigterm_enviado_em
    )
    try:
        codigo = filho.processo.wait(timeout=max(restante, 0.0))
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"o filho não terminou em {PRAZO_ENCERRAMENTO_SEGUNDOS:.0f} s após o "
            "SIGTERM (no Kubernetes isso vira SIGKILL e perde o buffer); "
            + _resumo_do_destino(filho)
            + _diagnostico(filho)
        )
    filho.duracao_do_encerramento_s = time.monotonic() - filho.sigterm_enviado_em
    return codigo


def _enviar_sigterm_e_esperar(filho: Filho) -> int:
    """Envia SIGTERM ao filho e espera o fim, com prazo."""
    _enviar_sigterm(filho)
    return _esperar_encerramento(filho)


def _afirmar_sem_perda(filho: Filho, esperados: set, codigo: int) -> None:
    """Cada linha enviada está confirmada ou na DLQ, e o filho morreu pelo sinal."""
    destino = _ids_confirmados(filho) | _ids_na_dlq(filho)
    perdidas = esperados - destino
    assert not perdidas, (
        f"{len(perdidas)} de {len(esperados)} linha(s) se perderam: nem confirmadas "
        f"nem na DLQ em arquivo ({_resumo_do_destino(filho)}; "
        f"encerramento em {filho.duracao_do_encerramento_s:.1f} s). "
        f"Perdidas: {sorted(perdidas)}" + _diagnostico(filho)
    )
    assert codigo == -signal.SIGTERM, (
        f"esperava morrer pelo SIGTERM re-levantado (código {-signal.SIGTERM}); "
        f"veio {codigo}" + _diagnostico(filho)
    )


def _rodar_cenario(
    tmp_path: Path,
    cenario: dict,
    esperados: set,
    *,
    ambiente: dict = None,
    inserts_em_curso: int = 0,
) -> None:
    """Sobe o filho, manda SIGTERM com `inserts_em_curso` inserts presos e confere.

    A conferência de que nada foi confirmado antes do sinal protege o próprio
    cenário: se o insert preso já tivesse terminado, o teste passaria sem provar
    nada.
    """
    with _filho_em_execucao(tmp_path, cenario, ambiente) as filho:
        if inserts_em_curso:
            _esperar_inserts_em_curso(filho, inserts_em_curso)
            assert _inserts_registrados(filho) == [], (
                "um insert terminou antes do SIGTERM: o cenário não prova nada"
                + _diagnostico(filho)
            )
        codigo = _enviar_sigterm_e_esperar(filho)
        _afirmar_sem_perda(filho, esperados, codigo)


def test_sigterm_sob_uvicorn_grava_no_bigquery_a_linha_do_buffer(tmp_path):
    """SIGTERM com uma linha no buffer: 1 insert com a linha e morte por sinal.

    O processo morre pelo próprio SIGTERM (a uvicorn re-levanta o sinal depois
    que o handler do módulo drenou o buffer), então o código de saída do Popen é
    `-SIGTERM`, o equivalente a 143 na shell. O lifespan do FastMCP inicia, mas o
    teardown dele não chega a rodar: é a premissa C1 do ADR CHATR-146, e é por
    isso que o flush não pode morar nele.
    """
    cenario = _cenario(linhas=[[TABELA, LINHA]])
    with _filho_em_execucao(tmp_path, cenario) as filho:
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
    cenario = _cenario(bigquery="fora", linhas=[[TABELA, LINHA]])
    with _filho_em_execucao(tmp_path, cenario) as filho:
        codigo = _enviar_sigterm_e_esperar(filho)

        assert _inserts_registrados(filho) == [], (
            "o dublê do BigQuery estava fora do ar: nenhum insert deveria "
            "ter sido confirmado" + _diagnostico(filho)
        )
        itens = _itens_da_dlq(filho)
        assert itens, (
            f"nenhum arquivo de DLQ em {filho.diretorio_dlq}: a linha se perdeu"
            + _diagnostico(filho)
        )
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


def test_sigterm_com_cliente_real_sem_rede_deixa_a_linha_na_dlq_em_arquivo(tmp_path):
    """P1, guarda: `bigquery.Client` de verdade, sem rede, 1 linha no buffer.

    O dublê dos demais cenários não passa pelo retry da lib do BigQuery, que
    repete a requisição por até 10 minutos e segurava o flush final até o
    SIGKILL. Aqui o cliente é o real, com credencial anônima e uma sessão HTTP
    que levanta `ConnectionError`: o flush de encerramento tem de desistir na
    primeira falha e mandar a linha para a DLQ.
    """
    cenario = _cenario(bigquery="real_sem_rede", linhas=[[TABELA, LINHA]])
    _rodar_cenario(tmp_path, cenario, {LINHA["id_sintetico"]})


def test_sigterm_com_a_thread_de_flush_no_meio_do_insert_nao_perde_a_linha(tmp_path):
    """P2: o flush periódico tirou a linha do buffer e o insert não volta.

    O intervalo é de 1 s, então a thread de flush esvazia o buffer e entra num
    insert de 10 s. Quando o SIGTERM chega, a linha não está mais no buffer e
    ainda não foi confirmada: só existe na pilha da thread. O encerramento tem
    de esperar essa thread ou levar a linha à DLQ.
    """
    esperados = {"flush-periodico-1"}
    cenario = _cenario(
        bloqueio_s=BLOQUEIO_DO_INSERT_SEGUNDOS,
        linhas=[[TABELA, _linha(id_)] for id_ in sorted(esperados)],
    )
    _rodar_cenario(
        tmp_path,
        cenario,
        esperados,
        ambiente={"BIGQUERY_FLUSH_INTERVAL_SECONDS": "1"},
        inserts_em_curso=1,
    )


def test_sigterm_com_lote_completo_no_insert_de_uma_thread_do_pool_nao_perde_as_50(
    tmp_path,
):
    """P3: a 50ª linha completa o lote e o flush roda na thread do pool.

    `enqueue` grava o lote na própria thread que o completou. Com o insert preso
    por 10 s, as 50 linhas já saíram do buffer e só existem nessa thread.
    """
    esperados = {f"lote-p3-{i:02d}" for i in range(50)}
    cenario = _cenario(
        bloqueio_s=BLOQUEIO_DO_INSERT_SEGUNDOS,
        acao="lote_no_pool",
        linhas=[[TABELA, _linha(id_)] for id_ in sorted(esperados)],
    )
    _rodar_cenario(
        tmp_path,
        cenario,
        esperados,
        ambiente={"BIGQUERY_BATCH_SIZE": "50"},
        inserts_em_curso=1,
    )


def test_sigterm_com_o_unico_worker_preso_nao_perde_os_jobs_da_fila(tmp_path):
    """P4: 1 worker preso num insert de 10 s e 10 jobs `save_response` na fila.

    Os 11 jobs entram pelo caminho real, `save_response_in_bq_background` dentro
    do event loop do servidor. Com `BIGQUERY_BATCH_SIZE=1`, o primeiro completa
    um lote e prende o único worker no insert; os outros 10 esperam na fila do
    pool, sem terem passado pelo buffer. O encerramento tem de executá-los ou
    levá-los à DLQ.
    """
    ids = [f"resposta-p4-{i:02d}" for i in range(11)]
    cenario = _cenario(
        bloqueio_s=BLOQUEIO_DO_INSERT_SEGUNDOS, acao="respostas", ids=ids
    )
    _rodar_cenario(
        tmp_path,
        cenario,
        set(ids),
        ambiente={"BIGQUERY_WRITE_MAX_WORKERS": "1", "BIGQUERY_BATCH_SIZE": "1"},
        inserts_em_curso=1,
    )


def test_sigterm_com_a_escrita_direta_do_cor_em_curso_nao_perde_os_alertas(tmp_path):
    """COR: alerta crítico (insert direto) e alerta na fila, ambos em insert preso.

    Alerta de severidade crítica e `cor_alerts_queue` não passam pelo buffer: o
    insert acontece na thread do pool, preso por 10 s. É o registro que alguém
    vai procurar durante a ocorrência, então não pode sumir no rollout.
    """
    ids = ["cor-alerta-sintetico-1", "cor-fila-sintetico-1"]
    cenario = _cenario(
        bloqueio_s=BLOQUEIO_DO_INSERT_SEGUNDOS, acao="alertas_cor", ids=ids
    )
    _rodar_cenario(tmp_path, cenario, set(ids), inserts_em_curso=2)


def test_sigterm_com_redis_mudo_e_bigquery_fora_respeita_o_prazo_e_usa_a_dlq_em_arquivo(
    tmp_path,
):
    """Redis que aceita e não responde, BigQuery fora, linhas em 3 tabelas.

    A DLQ tenta o Redis antes do arquivo, e cada item espera o timeout do
    socket. O encerramento tem de terminar dentro do prazo com tudo no arquivo.
    O paralelismo do flush final entre as tabelas não é provado aqui, e sim em
    `test_flush_final_grava_as_tabelas_em_paralelo` (`test_bq_writer.py`).
    """
    tabelas = [f"{PROJETO}.{DATASET}.tabela_{nome}" for nome in "abc"]
    linhas = [
        [tabela, _linha(f"redis-mudo-{nome}-{i}")]
        for tabela, nome in zip(tabelas, "abc")
        for i in range(2)
    ]
    esperados = {linha["id_sintetico"] for _, linha in linhas}
    cenario = _cenario(bigquery="fora", linhas=linhas)
    with _redis_mudo() as redis_url:
        _rodar_cenario(tmp_path, cenario, esperados, ambiente={"REDIS_URL": redis_url})


def test_segundo_sigterm_durante_o_encerramento_nao_mata_antes_de_gravar(tmp_path):
    """Dois SIGTERM: o segundo chega com o flush final no meio do insert.

    O dublê sinaliza por arquivo que o insert do flush final começou, ou seja,
    que o encerramento está em curso, e o insert demora 2 s. O segundo sinal
    entra no meio dele e não pode matar o processo antes de a linha estar
    confirmada ou na DLQ, nem travá-lo.
    """
    esperados = {"dois-sinais-1"}
    cenario = _cenario(
        bloqueio_s=2.0,
        linhas=[[TABELA, _linha(id_)] for id_ in sorted(esperados)],
    )
    with _filho_em_execucao(tmp_path, cenario) as filho:
        _enviar_sigterm(filho)
        _esperar_inserts_em_curso(filho, 1)
        filho.processo.send_signal(signal.SIGTERM)
        codigo = _esperar_encerramento(filho)
        _afirmar_sem_perda(filho, esperados, codigo)
