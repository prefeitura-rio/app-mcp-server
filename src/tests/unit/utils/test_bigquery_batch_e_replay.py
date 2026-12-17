"""Agrupamento de escritas e reprocessamento da DLQ (CHATR-118 / CHATR-126).

O que estes testes prendem, em ordem de gravidade:

1. O buffer é drenado no encerramento por sinal. Sem isso, `atexit` era a única
   rede — e ela não fecha em SIGTERM, porque a uvicorn re-levanta o sinal com o
   handler default e o processo morre antes. O efeito era perder até um lote
   inteiro por rollout, em silêncio.
2. A DLQ tem volta. Persistir o payload sem caminho de retorno só troca "dado
   perdido" por "dado parado numa lista que ninguém lê".
3. Um payload que o BigQuery nunca vai aceitar sai da frente. Sem isso, um
   registro malformado na cabeça da fila bloquearia todos os que vieram depois.
"""

import base64
import importlib.util
import json
import signal
import sys
import threading
import types
from pathlib import Path

import pytest

from google.api_core.exceptions import BadRequest, ServiceUnavailable


PROJECT_ROOT = Path(__file__).resolve().parents[4]


def _ensure_package(name: str, path: Path) -> None:
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(path)]
    sys.modules[name] = pkg


def _passthrough_interceptor(*_args, **_kwargs):
    def decorator(func):
        return func

    return decorator


# Cada teste carrega o módulo sob um alias próprio, e o módulo sobrevive ao
# teste. Sem limpar o buffer no teardown, as linhas que sobraram nele chegam ao
# `atexit` registrado no import — já sem os monkeypatches — e o flush final
# tenta o BigQuery de verdade, caindo na DLQ em arquivo dentro do repositório.
_MODULOS_CARREGADOS: list = []


@pytest.fixture(autouse=True)
def _esvaziar_buffers():
    yield
    for module in _MODULOS_CARREGADOS:
        with module._writer._buffer_lock:
            module._writer._buffer.clear()
    _MODULOS_CARREGADOS.clear()


def _carregar_bigquery(monkeypatch, alias: str, **env_extra):
    """Carrega `src/utils/bigquery.py` isolado, com um `env` sintético."""
    _ensure_package("src", PROJECT_ROOT / "src")
    _ensure_package("src.config", PROJECT_ROOT / "src" / "config")
    _ensure_package("src.utils", PROJECT_ROOT / "src" / "utils")

    env_module = types.SimpleNamespace(
        GCP_SERVICE_ACCOUNT_CREDENTIALS=base64.b64encode(
            json.dumps({"project_id": "proj-batch-test"}).encode()
        ).decode(),
        GOOGLE_BIGQUERY_PAGE_SIZE=100,
        BIGQUERY_CACHE_TTL_SECONDS=3600,
        BIGQUERY_TIMEOUT_SECONDS=10.0,
        # Intervalo alto: nestes testes o flush é sempre disparado à mão, e uma
        # thread periódica acordando no meio tornaria as asserções instáveis.
        BIGQUERY_FLUSH_INTERVAL_SECONDS=3600,
    )
    for chave, valor in env_extra.items():
        setattr(env_module, chave, valor)

    monkeypatch.setitem(sys.modules, "src.config.env", env_module)
    monkeypatch.setitem(
        sys.modules, "src.config", types.SimpleNamespace(env=env_module)
    )
    monkeypatch.setitem(
        sys.modules,
        "src.utils.error_interceptor",
        types.SimpleNamespace(interceptor=_passthrough_interceptor),
    )
    monkeypatch.setitem(
        sys.modules,
        "src.utils.log",
        types.SimpleNamespace(
            logger=types.SimpleNamespace(
                info=lambda *_a, **_k: None,
                error=lambda *_a, **_k: None,
                warning=lambda *_a, **_k: None,
                critical=lambda *_a, **_k: None,
                exception=lambda *_a, **_k: None,
            )
        ),
    )

    spec = importlib.util.spec_from_file_location(
        alias, PROJECT_ROOT / "src" / "utils" / "bigquery.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    # A thread periódica é irrelevante aqui e só adiciona ruído entre testes.
    module._writer._stop_event.set()
    _MODULOS_CARREGADOS.append(module)
    return module


def _espionar_bigquery(monkeypatch, module, erro=None):
    """Substitui o client do BigQuery por um que registra cada insert."""
    chamadas = []

    def _insert_rows_json(tabela, linhas, **_kwargs):
        chamadas.append((tabela, list(linhas)))
        if erro is not None:
            raise erro
        return []

    monkeypatch.setattr(
        module,
        "get_bigquery_client",
        lambda: types.SimpleNamespace(insert_rows_json=_insert_rows_json),
    )
    return chamadas


# ---------------------------------------------------------------------------
# Agrupamento
# ---------------------------------------------------------------------------


def test_linhas_abaixo_do_limiar_nao_vao_ao_bigquery(monkeypatch):
    """O ganho do batching é exatamente este: não chamar o BigQuery por linha."""
    module = _carregar_bigquery(monkeypatch, "bq_batch_limiar", BIGQUERY_BATCH_SIZE=5)
    chamadas = _espionar_bigquery(monkeypatch, module)

    for i in range(4):
        module.enqueue_bigquery_row("proj.ds.tbl", {"i": i})

    assert chamadas == []
    assert module.get_bigquery_write_metrics()["rows_buffered"] == 4


def test_ao_atingir_o_limiar_o_lote_vai_numa_chamada_so(monkeypatch):
    """Cinco linhas, uma chamada — é o critério de aceite do CHATR-118."""
    module = _carregar_bigquery(monkeypatch, "bq_batch_lote", BIGQUERY_BATCH_SIZE=5)
    chamadas = _espionar_bigquery(monkeypatch, module)

    for i in range(5):
        module.enqueue_bigquery_row("proj.ds.tbl", {"i": i})

    assert len(chamadas) == 1
    assert chamadas[0][0] == "proj.ds.tbl"
    assert len(chamadas[0][1]) == 5

    metricas = module.get_bigquery_write_metrics()
    assert metricas["rows_enqueued"] == 5
    assert metricas["rows_written"] == 5
    assert metricas["insert_calls"] == 1
    assert metricas["rows_buffered"] == 0


def test_flush_manual_drena_o_que_sobrou(monkeypatch):
    """Volume baixo não pode deixar linha presa em memória para sempre."""
    module = _carregar_bigquery(monkeypatch, "bq_batch_flush", BIGQUERY_BATCH_SIZE=100)
    chamadas = _espionar_bigquery(monkeypatch, module)

    module.enqueue_bigquery_row("proj.ds.a", {"i": 1})
    module.enqueue_bigquery_row("proj.ds.b", {"i": 2})
    assert chamadas == []

    module.flush_bigquery_batch_buffer()

    assert sorted(tabela for tabela, _ in chamadas) == ["proj.ds.a", "proj.ds.b"]
    assert module.get_bigquery_write_metrics()["rows_buffered"] == 0


def test_flush_por_tabela_nao_toca_nas_outras(monkeypatch):
    module = _carregar_bigquery(monkeypatch, "bq_batch_tabela", BIGQUERY_BATCH_SIZE=100)
    chamadas = _espionar_bigquery(monkeypatch, module)

    module.enqueue_bigquery_row("proj.ds.a", {"i": 1})
    module.enqueue_bigquery_row("proj.ds.b", {"i": 2})
    module.flush_bigquery_batch_buffer("proj.ds.a")

    assert [tabela for tabela, _ in chamadas] == ["proj.ds.a"]
    assert module.get_bigquery_write_metrics()["rows_buffered"] == 1


def test_teto_do_buffer_desvia_para_a_dlq_em_vez_de_crescer(monkeypatch):
    """O buffer não pode crescer até derrubar o pod por memória.

    E o excedente não é descartado: vai para a DLQ, de onde é recuperável.
    """
    module = _carregar_bigquery(
        monkeypatch,
        "bq_batch_teto",
        BIGQUERY_BATCH_SIZE=1000,
        BIGQUERY_BATCH_MAX_BUFFERED_ROWS=3,
    )
    _espionar_bigquery(monkeypatch, module)

    desviados = []
    monkeypatch.setattr(
        module,
        "_persist_to_dlq",
        lambda tabela, linhas, erro: desviados.append((tabela, linhas, erro)),
    )

    for i in range(5):
        module.enqueue_bigquery_row("proj.ds.tbl", {"i": i})

    assert module.get_bigquery_write_metrics()["rows_buffered"] == 3
    assert sum(len(linhas) for _, linhas, _ in desviados) == 2
    # As mais antigas são as que saem.
    assert desviados[0][1][0] == {"i": 0}


# ---------------------------------------------------------------------------
# Encerramento
# ---------------------------------------------------------------------------


def test_sinal_de_encerramento_drena_o_buffer(monkeypatch):
    """O teste que prende a correção do CHATR-118.

    Antes, o buffer só era drenado por `atexit` — que não roda quando o
    processo morre por sinal com handler default, exatamente o que acontece com
    a uvicorn em SIGTERM. Cada rollout levava junto o que estivesse em memória.
    """
    module = _carregar_bigquery(monkeypatch, "bq_sinal", BIGQUERY_BATCH_SIZE=1000)
    chamadas = _espionar_bigquery(monkeypatch, module)

    module.enqueue_bigquery_row("proj.ds.tbl", {"i": 1})
    assert chamadas == []

    anterior_chamado = []
    module._writer._previous_handlers[signal.SIGTERM] = lambda *_a: (
        anterior_chamado.append(True)
    )

    module._writer._on_signal(signal.SIGTERM, None)

    assert len(chamadas) == 1, "o buffer não foi drenado no sinal"
    assert chamadas[0][1] == [{"i": 1}]
    assert anterior_chamado == [True], "o handler anterior deixou de ser chamado"


def test_handler_de_sinal_nao_deixa_falha_de_flush_escapar(monkeypatch):
    """Encerramento nunca pode quebrar por causa do flush.

    Uma exceção aqui roubaria do handler anterior a chance de rodar, e o
    processo terminaria de um jeito que o Kubernetes lê como crash.
    """
    module = _carregar_bigquery(monkeypatch, "bq_sinal_erro")

    def _explode():
        raise RuntimeError("BigQuery fora do ar")

    monkeypatch.setattr(module._writer, "stop", _explode)

    anterior_chamado = []
    module._writer._previous_handlers[signal.SIGTERM] = lambda *_a: (
        anterior_chamado.append(True)
    )

    module._writer._on_signal(signal.SIGTERM, None)

    assert anterior_chamado == [True]


def test_recarregar_o_modulo_nao_encadeia_handlers(monkeypatch):
    """Duas cargas no mesmo processo não podem empilhar dois flushes."""
    primeiro = _carregar_bigquery(monkeypatch, "bq_sinal_1")
    handler_apos_primeira = signal.getsignal(signal.SIGTERM)
    segundo = _carregar_bigquery(monkeypatch, "bq_sinal_2")

    assert primeiro is not segundo
    assert signal.getsignal(signal.SIGTERM) is handler_apos_primeira


def test_escrita_de_background_roda_no_pool_dedicado(monkeypatch):
    """Escrita lenta não pode disputar thread com o resto do app.

    O retry de `insert_rows_json_with_retry_and_dlq` dorme entre as tentativas;
    no executor default essas threads são as mesmas de qualquer outra chamada
    bloqueante — o mesmo motivo que já havia justificado o pool de leitura.
    """
    import asyncio

    module = _carregar_bigquery(monkeypatch, "bq_pool_escrita")

    threads = []
    monkeypatch.setattr(
        module,
        "save_response_in_bq",
        lambda *_a, **_k: threads.append(threading.current_thread().name),
    )

    asyncio.run(
        module.save_response_in_bq_background(
            data={"x": 1}, endpoint="/t", dataset_id="ds", table_id="tbl"
        )
    )

    assert threads and threads[0].startswith("bq-write"), threads


# ---------------------------------------------------------------------------
# DLQ: teto, validade e sanitização
# ---------------------------------------------------------------------------


class _Pipeline:
    def __init__(self, registro, tamanho_apos_push=1):
        self._registro = registro
        self._comandos = []
        self._tamanho = tamanho_apos_push

    def rpush(self, *args):
        self._comandos.append(("rpush",) + args)
        return self

    def ltrim(self, *args):
        self._comandos.append(("ltrim",) + args)
        return self

    def expire(self, *args):
        self._comandos.append(("expire",) + args)
        return self

    def lpop(self, *args):
        self._comandos.append(("lpop",) + args)
        return self

    def execute(self):
        self._registro.extend(self._comandos)
        return [self._tamanho] + [True] * (len(self._comandos) - 1)


def test_dlq_grava_com_teto_e_validade(monkeypatch, app_context):
    """A DLQ divide instância com o cache: sem teto ela derruba o cache junto."""
    module = _carregar_bigquery(
        monkeypatch,
        "bq_dlq_teto",
        BIGQUERY_DLQ_MAX_ITEMS=250,
        BIGQUERY_DLQ_TTL_SECONDS=3600,
    )
    comandos = []
    app_context.redis_sync = types.SimpleNamespace(pipeline=lambda: _Pipeline(comandos))

    module._persist_to_dlq("proj.ds.tbl", [{"a": 1}], "falhou")

    tipos = [c[0] for c in comandos]
    assert tipos == ["rpush", "ltrim", "expire"]
    assert comandos[1] == ("ltrim", "bq_dlq:proj.ds.tbl", -250, -1)
    assert comandos[2] == ("expire", "bq_dlq:proj.ds.tbl", 3600)


def test_estouro_do_teto_da_dlq_e_logado_como_critico(monkeypatch, app_context):
    """Descarte de DLQ é perda definitiva — não pode passar como aviso."""
    module = _carregar_bigquery(
        monkeypatch, "bq_dlq_estouro", BIGQUERY_DLQ_MAX_ITEMS=10
    )
    criticos = []
    monkeypatch.setattr(module.logger, "critical", lambda msg: criticos.append(msg))
    # RPUSH devolvendo 12 com teto 10: dois itens foram descartados.
    app_context.redis_sync = types.SimpleNamespace(pipeline=lambda: _Pipeline([], 12))

    module._persist_to_dlq("proj.ds.tbl", [{"a": 1}], "falhou")

    assert criticos and "DESCARTADOS" in criticos[0]


def _dlq_indisponivel(monkeypatch, module):
    """Redis fora e arquivo que não grava."""

    def _disco_cheio(*_):
        raise OSError("disco sintético cheio")

    monkeypatch.setattr(module, "_get_sync_redis_client", lambda: None)
    monkeypatch.setattr(module, "_anexar_com_teto", _disco_cheio)


def test_dlq_sem_redis_nem_arquivo_levanta_e_nao_conta_a_linha(monkeypatch):
    """Sem a exceção, o encerramento contaria como salvo o que se perdeu."""
    module = _carregar_bigquery(monkeypatch, "bq_dlq_indisponivel")
    _dlq_indisponivel(monkeypatch, module)

    with pytest.raises(module.DlqIndisponivelError):
        module._persist_to_dlq("proj.ds.tbl", [{"a": 1}], "falhou")

    assert module.get_bigquery_write_metrics()["rows_to_dlq"] == 0


def test_insert_com_dlq_indisponivel_propaga_a_falha_do_insert(monkeypatch):
    """Quem chamou precisa saber por que a escrita falhou, não por que a DLQ falhou."""
    module = _carregar_bigquery(monkeypatch, "bq_dlq_indisponivel_insert")
    _dlq_indisponivel(monkeypatch, module)

    def _bigquery_fora(*_args, **_kwargs):
        raise RuntimeError("BigQuery sintético fora")

    monkeypatch.setattr(module, "_insert_rows_json_raw", _bigquery_fora)

    with pytest.raises(RuntimeError, match="BigQuery sintético fora"):
        module.insert_rows_json_with_retry_and_dlq("proj.ds.tbl", [{"a": 1}])


@pytest.mark.parametrize(
    "nome, esperado",
    [
        ("../../etc/passwd", ".._.._etc_passwd"),
        ("proj.ds.tbl", "proj.ds.tbl"),
        ("tbl;rm -rf /", "tbl_rm_-rf__"),
    ],
)
def test_nome_de_tabela_e_sanitizado(monkeypatch, nome, esperado):
    """O nome vira caminho de arquivo e chave de Redis — travessia fecha aqui."""
    module = _carregar_bigquery(monkeypatch, f"bq_sanit_{abs(hash(nome))}")
    assert module._sanitize_table_name(nome) == esperado


def test_arquivo_da_dlq_nao_escapa_do_diretorio(monkeypatch, tmp_path):
    module = _carregar_bigquery(
        monkeypatch, "bq_dlq_path", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    caminho = module._dlq_file_path("../../etc/passwd")
    assert caminho.parent == tmp_path / "bq_dlq"
    assert caminho.resolve().is_relative_to((tmp_path / "bq_dlq").resolve())


# ---------------------------------------------------------------------------
# DLQ: reprocessamento
# ---------------------------------------------------------------------------


class _RedisFalso:
    """Redis em memória com o subconjunto de comandos que o drain usa."""

    def __init__(self, listas=None):
        self.listas = {k: list(v) for k, v in (listas or {}).items()}
        self.strings = {}
        self.ttls = {}

    def set(self, chave, valor, nx=False, ex=None):
        if nx and chave in self.strings:
            return None
        self.strings[chave] = valor
        return True

    def get(self, chave):
        return self.strings.get(chave)

    def delete(self, chave):
        self.strings.pop(chave, None)
        self.listas.pop(chave, None)
        return 1

    def scan_iter(self, match=None, count=None):
        prefixo = (match or "*").rstrip("*")
        return [c for c in list(self.listas) if c.startswith(prefixo)]

    def lrange(self, chave, inicio, fim):
        lista = self.listas.get(chave, [])
        return lista[inicio : (None if fim == -1 else fim + 1)]

    def lpop(self, chave):
        lista = self.listas.get(chave, [])
        return lista.pop(0) if lista else None

    def llen(self, chave):
        return len(self.listas.get(chave, []))

    def rpush(self, chave, valor):
        self.listas.setdefault(chave, []).append(valor)
        return len(self.listas[chave])

    def ttl(self, chave):
        # `-1` é o que o Redis devolve para chave sem validade definida.
        return self.ttls.get(chave, -1)

    def pipeline(self):
        return _PipelineReal(self)


class _PipelineReal:
    """Pipeline que aplica de verdade no `_RedisFalso`, na ordem enfileirada."""

    def __init__(self, redis):
        self._redis = redis
        self._ops = []

    def rpush(self, chave, valor):
        self._ops.append(lambda: self._redis.rpush(chave, valor))
        return self

    def ltrim(self, chave, inicio, fim):
        def _aplicar():
            lista = self._redis.listas.get(chave, [])
            self._redis.listas[chave] = lista[inicio:] if fim == -1 else lista
            return True

        self._ops.append(_aplicar)
        return self

    def expire(self, *_args):
        self._ops.append(lambda: True)
        return self

    def lpop(self, chave):
        self._ops.append(lambda: self._redis.lpop(chave))
        return self

    def execute(self):
        return [op() for op in self._ops]


def _item_dlq(tabela="proj.ds.tbl", payload=None):
    return json.dumps(
        {
            "table_full_name": tabela,
            "failed_at": "2026-08-20T10:00:00.000000",
            "error": "falha anterior",
            "payload": payload if payload is not None else [{"a": 1}],
        }
    )


def test_replay_devolve_o_item_ao_bigquery_e_esvazia_a_fila(monkeypatch, app_context):
    """O critério de aceite do CHATR-126: o payload volta para a tabela."""
    module = _carregar_bigquery(monkeypatch, "bq_replay_ok")
    chamadas = _espionar_bigquery(monkeypatch, module)
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq()]})
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=10)

    assert resumo["itens"] == 1
    assert resumo["linhas"] == 1
    assert resumo["pendentes"] == 0
    assert chamadas == [("proj.ds.tbl", [{"a": 1}])]
    assert redis.listas["bq_dlq:proj.ds.tbl"] == []
    assert module.get_bigquery_write_metrics()["rows_replayed"] == 1


def test_falha_transitoria_mantem_o_item_na_fila(monkeypatch, app_context):
    """Se o BigQuery ainda está fora, o item não pode sair da DLQ."""
    module = _carregar_bigquery(monkeypatch, "bq_replay_transitorio")
    _espionar_bigquery(monkeypatch, module, erro=ServiceUnavailable("503"))
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq()]})
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=10)

    assert resumo["itens"] == 0
    assert resumo["erros"]
    assert len(redis.listas["bq_dlq:proj.ds.tbl"]) == 1, "o item foi perdido"


def test_replay_interrompido_pelo_encerramento_deixa_o_item_na_fila(
    monkeypatch, app_context
):
    """No encerramento o replay desiste na primeira falha, sem tirar nada da DLQ."""
    module = _carregar_bigquery(monkeypatch, "bq_replay_encerrando")
    chamadas = _espionar_bigquery(monkeypatch, module, erro=ServiceUnavailable("503"))
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq()]})
    app_context.redis_sync = redis
    module._writer._encerrando.set()

    resumo = module._replay_dlq_redis(limite=10)

    assert len(chamadas) == 1, "insistiu depois de o encerramento começar"
    assert resumo["erros"]
    assert len(redis.listas["bq_dlq:proj.ds.tbl"]) == 1, "o item foi perdido"


def test_payload_recusado_para_sempre_sai_da_frente(monkeypatch, app_context):
    """Um registro malformado não pode bloquear a fila inteira atrás dele."""
    module = _carregar_bigquery(monkeypatch, "bq_replay_poison")
    _espionar_bigquery(monkeypatch, module, erro=BadRequest("schema inválido"))
    redis = _RedisFalso(
        {"bq_dlq:proj.ds.tbl": [_item_dlq(), _item_dlq(payload=[{"b": 2}])]}
    )
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=10)

    assert resumo["poison"] == 2
    assert redis.listas["bq_dlq:proj.ds.tbl"] == []
    # Não descartado: guardado à parte para correção manual.
    assert len(redis.listas["bq_dlq_poison:proj.ds.tbl"]) == 2


def test_poison_cheio_descarta_o_mais_antigo_com_log_critico(monkeypatch, app_context):
    """O poison tem o mesmo teto da DLQ — e o mesmo corte pela cabeça.

    Mover um item para uma chave que já está no teto empurra o mais antigo para
    fora, em definitivo. É perda de dado como qualquer outra: se sair em
    silêncio, o operador inspeciona o poison, não encontra o item e não tem como
    saber que ele existiu.
    """
    module = _carregar_bigquery(monkeypatch, "bq_poison_teto", BIGQUERY_DLQ_MAX_ITEMS=2)
    _espionar_bigquery(monkeypatch, module, erro=BadRequest("schema inválido"))
    mais_antigo = _item_dlq(payload=[{"antigo": True}])
    redis = _RedisFalso(
        {
            "bq_dlq:proj.ds.tbl": [_item_dlq(payload=[{"novo": True}])],
            "bq_dlq_poison:proj.ds.tbl": [
                mais_antigo,
                _item_dlq(payload=[{"meio": True}]),
            ],
        }
    )
    app_context.redis_sync = redis
    criticos = []
    monkeypatch.setattr(
        module.logger, "critical", lambda msg, *_a, **_k: criticos.append(msg)
    )

    module._replay_dlq_redis(limite=10)

    poison = redis.listas["bq_dlq_poison:proj.ds.tbl"]
    assert len(poison) == 2, "o teto do poison não foi aplicado"
    assert mais_antigo not in poison
    assert any("DESCARTADOS" in msg for msg in criticos), (
        "item cortado do poison sumiu sem log crítico"
    )
    assert module.get_bigquery_write_metrics()["dlq_items_dropped"] == 1


def test_item_ilegivel_vai_para_poison_em_vez_de_travar(monkeypatch, app_context):
    module = _carregar_bigquery(monkeypatch, "bq_replay_ilegivel")
    _espionar_bigquery(monkeypatch, module)
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": ["{isso não é json", _item_dlq()]})
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=10)

    assert resumo["poison"] == 1
    assert resumo["itens"] == 1, "o item válido atrás do ilegível não foi processado"


def test_replay_respeita_o_limite(monkeypatch, app_context):
    module = _carregar_bigquery(monkeypatch, "bq_replay_limite")
    chamadas = _espionar_bigquery(monkeypatch, module)
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq() for _ in range(5)]})
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=2)

    assert resumo["itens"] == 2
    assert len(chamadas) == 2
    assert resumo["pendentes"] == 3


def test_dry_run_nao_consome_a_fila(monkeypatch, app_context):
    """Conferir o que está parado não pode alterar nada."""
    module = _carregar_bigquery(monkeypatch, "bq_replay_dryrun")
    chamadas = _espionar_bigquery(monkeypatch, module)
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq(), _item_dlq()]})
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=10, dry_run=True)

    assert chamadas == []
    assert len(redis.listas["bq_dlq:proj.ds.tbl"]) == 2
    assert resumo["pendentes"] == 2


def test_drain_concorrente_e_serializado_pelo_lock(monkeypatch, app_context):
    """Duas réplicas drenando ao mesmo tempo duplicariam as linhas."""
    module = _carregar_bigquery(monkeypatch, "bq_replay_lock")
    _espionar_bigquery(monkeypatch, module)
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq()]})
    redis.strings[module._DLQ_DRAIN_LOCK_KEY] = "outra-replica"
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=10)

    assert resumo["itens"] == 0
    assert len(redis.listas["bq_dlq:proj.ds.tbl"]) == 1
    assert redis.strings[module._DLQ_DRAIN_LOCK_KEY] == "outra-replica"


def test_lock_e_liberado_ao_fim_do_drain(monkeypatch, app_context):
    module = _carregar_bigquery(monkeypatch, "bq_replay_lock_livre")
    _espionar_bigquery(monkeypatch, module)
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq()]})
    app_context.redis_sync = redis

    module._replay_dlq_redis(limite=10)

    assert module._DLQ_DRAIN_LOCK_KEY not in redis.strings


# ---------------------------------------------------------------------------
# DLQ em arquivo
# ---------------------------------------------------------------------------


def test_replay_de_arquivo_reprocessa_e_remove(monkeypatch, tmp_path):
    module = _carregar_bigquery(
        monkeypatch, "bq_replay_arquivo", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    chamadas = _espionar_bigquery(monkeypatch, module)

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    (dlq_dir / "dlq_proj_ds_tbl.jsonl").write_text(
        _item_dlq() + "\n" + _item_dlq(payload=[{"b": 2}]) + "\n", encoding="utf-8"
    )

    resumo = module._replay_dlq_arquivos(limite=10)

    assert resumo["itens"] == 2
    assert len(chamadas) == 2
    assert not (dlq_dir / "dlq_proj_ds_tbl.jsonl").exists()
    assert not list(dlq_dir.glob("*.processing"))


def test_replay_de_arquivo_preserva_o_que_nao_conseguiu_escrever(monkeypatch, tmp_path):
    """Falha transitória tem que deixar o registro em disco, não sumir com ele."""
    module = _carregar_bigquery(
        monkeypatch, "bq_replay_arquivo_falha", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    _espionar_bigquery(monkeypatch, module, erro=ServiceUnavailable("503"))

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    (dlq_dir / "dlq_proj_ds_tbl.jsonl").write_text(_item_dlq() + "\n", encoding="utf-8")

    resumo = module._replay_dlq_arquivos(limite=10)

    assert resumo["itens"] == 0
    assert resumo["pendentes"] == 1
    sobras = list(dlq_dir.glob("dlq_proj_ds_tbl.jsonl*"))
    assert sobras, "o registro foi perdido no reprocessamento"
    assert _item_dlq() in sobras[0].read_text(encoding="utf-8")


def test_arquivo_processing_orfao_e_adotado(monkeypatch, tmp_path):
    """Sobra de uma execução que morreu no meio não pode envelhecer sozinha."""
    module = _carregar_bigquery(
        monkeypatch, "bq_replay_orfao", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    chamadas = _espionar_bigquery(monkeypatch, module)

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    (dlq_dir / "dlq_proj_ds_tbl.jsonl.processing").write_text(
        _item_dlq() + "\n", encoding="utf-8"
    )

    resumo = module._replay_dlq_arquivos(limite=10)

    assert resumo["itens"] == 1
    assert len(chamadas) == 1
    assert not list(dlq_dir.glob("*.processing"))


# ---------------------------------------------------------------------------
# Profundidade
# ---------------------------------------------------------------------------


def test_profundidade_soma_redis_poison_e_arquivos(monkeypatch, tmp_path, app_context):
    """Sem esta medida ninguém descobre que há dado parado."""
    module = _carregar_bigquery(monkeypatch, "bq_profundidade", DATA_DIR=str(tmp_path))
    redis = _RedisFalso(
        {
            "bq_dlq:proj.ds.a": [_item_dlq(), _item_dlq()],
            "bq_dlq_poison:proj.ds.b": [_item_dlq()],
        }
    )
    app_context.redis_sync = redis

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    (dlq_dir / "dlq_proj_ds_c.jsonl").write_text(_item_dlq() + "\n", encoding="utf-8")

    profundidade = module.get_dlq_depth()

    assert profundidade["redis"] == 2
    assert profundidade["poison"] == 1
    assert profundidade["arquivos"] == 1
    assert profundidade["total"] == 4


def test_profundidade_zero_com_dlq_vazia(monkeypatch, tmp_path, app_context):
    module = _carregar_bigquery(
        monkeypatch, "bq_profundidade_zero", DATA_DIR=str(tmp_path)
    )
    app_context.redis_sync = _RedisFalso()
    assert module.get_dlq_depth()["total"] == 0


# ---------------------------------------------------------------------------
# Classificação de falha
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "erro, permanente",
    [
        (BadRequest("schema"), True),
        (ServiceUnavailable("503"), False),
        (TimeoutError("socket"), False),
    ],
)
def test_classificacao_de_falha(monkeypatch, erro, permanente):
    module = _carregar_bigquery(monkeypatch, f"bq_classif_{type(erro).__name__}")
    assert module._e_falha_permanente(erro) is permanente


def test_linha_recusada_por_schema_nao_e_retentada(monkeypatch):
    """Repetir linha malformada só segura a thread do pool de escrita."""
    module = _carregar_bigquery(monkeypatch, "bq_sem_retry_schema")
    chamadas = []

    def _insert_rows_json(tabela, linhas, **_kwargs):
        chamadas.append(tabela)
        return [{"index": 0, "errors": [{"reason": "invalid"}]}]

    monkeypatch.setattr(
        module,
        "get_bigquery_client",
        lambda: types.SimpleNamespace(insert_rows_json=_insert_rows_json),
    )

    with pytest.raises(module.BigQueryRowRejectedError):
        module._insert_rows_json_raw("proj.ds.tbl", [{"a": 1}], max_retries=3)

    assert len(chamadas) == 1, "houve retry de uma falha permanente"


# ---------------------------------------------------------------------------
# Worker de drain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_de_drain_sobrevive_a_erro_inesperado(monkeypatch):
    """O laço é a única coisa que devolve dado à tabela de destino.

    Deixar uma exceção escapar o mataria em silêncio, e a DLQ voltaria a ser um
    depósito sem saída — o defeito que o CHATR-126 existe para corrigir.
    """
    import asyncio

    module = _carregar_bigquery(
        monkeypatch, "bq_drain_erro", BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS=0.01
    )

    tentativas = []

    def _replay():
        tentativas.append(True)
        if len(tentativas) == 1:
            raise RuntimeError("Redis caiu no meio da varredura")
        return {"itens": 0, "linhas": 0, "poison": 0, "pendentes": 0, "erros": []}

    monkeypatch.setattr(module, "replay_bigquery_dlq", _replay)

    task = asyncio.create_task(module.drain_bigquery_dlq_loop())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if len(tentativas) >= 2:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(tentativas) >= 2, "o worker morreu na primeira exceção"


@pytest.mark.asyncio
async def test_worker_de_drain_encerra_no_cancelamento(monkeypatch):
    """Task pendurada no shutdown deixaria o lifespan travado."""
    import asyncio

    module = _carregar_bigquery(
        monkeypatch, "bq_drain_cancel", BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS=60
    )
    task = asyncio.create_task(module.drain_bigquery_dlq_loop())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


@pytest.mark.asyncio
async def test_drain_nao_bloqueia_a_event_loop(monkeypatch):
    """Redis síncrono e insert do BigQuery precisam sair para uma thread.

    Se a varredura rodasse na event loop, uma DLQ cheia congelaria o servidor
    inteiro enquanto ela escoa.
    """
    import asyncio

    module = _carregar_bigquery(
        monkeypatch, "bq_drain_thread", BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS=0.01
    )

    threads = []

    def _replay():
        threads.append(threading.current_thread().name)
        return {"itens": 0, "linhas": 0, "poison": 0, "pendentes": 0, "erros": []}

    monkeypatch.setattr(module, "replay_bigquery_dlq", _replay)

    task = asyncio.create_task(module.drain_bigquery_dlq_loop())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if threads:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert threads and threads[0].startswith("bq-write"), threads


def test_insert_leva_teto_de_tempo(monkeypatch):
    """Chamada sem teto pendura o handler de sinal até o SIGKILL.

    É o caminho do flush de encerramento: sem `timeout`, `insert_rows_json`
    herda o default do transporte e pode não voltar — e aí não sobra nem o que
    a DLQ salvaria.
    """
    module = _carregar_bigquery(
        monkeypatch, "bq_timeout_escrita", BIGQUERY_WRITE_TIMEOUT_SECONDS=7.5
    )
    recebidos = []

    def _insert_rows_json(tabela, linhas, **kwargs):
        recebidos.append(kwargs)
        return []

    monkeypatch.setattr(
        module,
        "get_bigquery_client",
        lambda: types.SimpleNamespace(insert_rows_json=_insert_rows_json),
    )

    module._insert_rows_json_raw("proj.ds.tbl", [{"a": 1}])

    assert len(recebidos) == 1
    (kwargs,) = recebidos
    assert set(kwargs) == {"row_ids", "retry", "timeout"}
    assert kwargs["timeout"] == 7.5
    assert kwargs["retry"].timeout == 7.5, "o retry da lib ficou sem o nosso teto"
    assert len(kwargs["row_ids"]) == 1


def test_flush_de_encerramento_usa_teto_mais_curto(monkeypatch):
    """No shutdown o orçamento é o `terminationGracePeriod`, não a escrita."""
    module = _carregar_bigquery(
        monkeypatch,
        "bq_timeout_shutdown",
        BIGQUERY_BATCH_SIZE=1000,
        BIGQUERY_WRITE_TIMEOUT_SECONDS=30.0,
        BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS=2.0,
    )
    recebidos = []

    def _insert_rows_json(tabela, linhas, **kwargs):
        recebidos.append(kwargs)
        return []

    monkeypatch.setattr(
        module,
        "get_bigquery_client",
        lambda: types.SimpleNamespace(insert_rows_json=_insert_rows_json),
    )

    module.enqueue_bigquery_row("proj.ds.tbl", {"i": 1})
    module._writer.stop()

    assert len(recebidos) == 1
    (kwargs,) = recebidos
    assert set(kwargs) == {"row_ids", "retry", "timeout"}
    assert kwargs["timeout"] == 2.0
    assert kwargs["retry"] is None, "o encerramento não pode herdar o retry da lib"


# ---------------------------------------------------------------------------
# Teto real do insert, com o `bigquery.Client` de verdade (CHATR-499)
#
# Os testes acima trocam o cliente inteiro, e foi isso que escondeu o defeito:
# o `timeout` do `insert_rows_json` vale por requisição, e o retry padrão da lib
# repete a requisição por até 10 minutos. Aqui só o transporte HTTP é falso.
# ---------------------------------------------------------------------------


class _Relogio:
    """Substitui o módulo `time`: dormir e esperar a rede só avançam o ponteiro."""

    def __init__(self):
        self.agora = 1000.0

    def monotonic(self):
        return self.agora

    def time(self):
        return self.agora

    def sleep(self, segundos):
        self.agora += segundos


def _cliente_real(monkeypatch, module, responder):
    """`bigquery.Client` real sobre uma sessão falsa. Devolve (relógio, requisições).

    `responder(n, timeout, relogio)` decide o desfecho da n-ésima requisição:
    levanta a falha de rede ou devolve uma `requests.Response`.
    """
    import requests
    from google.api_core.retry import retry_base, retry_unary
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import bigquery

    relogio = _Relogio()
    requisicoes = []

    class _Sessao(requests.Session):
        is_mtls = False

        def request(self, method, url, data=None, timeout=None, **_kwargs):
            requisicoes.append(json.loads(data)["rows"])
            return responder(len(requisicoes), timeout, relogio)

    cliente = bigquery.Client(
        project="proj", credentials=AnonymousCredentials(), _http=_Sessao()
    )
    monkeypatch.setattr(module, "get_bigquery_client", lambda: cliente)
    # Os dois módulos: um calcula o prazo, o outro confere se ele venceu. Trocar
    # só um compara relógio falso com real, e todo retry se esgota na hora.
    monkeypatch.setattr(retry_unary, "time", relogio)
    monkeypatch.setattr(retry_base, "time", relogio)
    monkeypatch.setattr(module._writer, "esperar_backoff", relogio.sleep)
    return relogio, requisicoes


def _rede_fora(_n, timeout, relogio):
    """A requisição consome o prazo inteiro e cai, como numa partição de rede."""
    import requests

    relogio.sleep(timeout)
    raise requests.exceptions.ReadTimeout("sem resposta")


def _rede_recusada(_n, _timeout, _relogio):
    """Falha imediata: sem custo por requisição, é onde a lib mais insistiria."""
    import requests

    raise requests.exceptions.ConnectionError("conexão recusada")


def _resposta_ok():
    import requests

    resposta = requests.Response()
    resposta.status_code = 200
    resposta.headers["Content-Type"] = "application/json"
    resposta._content = b"{}"
    return resposta


def _espionar_dlq(monkeypatch, module):
    desviados = []
    monkeypatch.setattr(
        module,
        "_persist_to_dlq",
        lambda tabela, linhas, erro: desviados.append((tabela, linhas)),
    )
    return desviados


def test_bigquery_fora_chega_a_dlq_dentro_do_teto(monkeypatch):
    """Com o retry padrão da lib, cada tentativa segurava a thread por 10 min.

    O alerta do COR de severidade alta usa este caminho: só chegava à DLQ, de
    onde é reprocessado, depois de até 30 minutos.
    """
    module = _carregar_bigquery(
        monkeypatch, "bq_teto_real", BIGQUERY_WRITE_TIMEOUT_SECONDS=10.0
    )
    desviados = _espionar_dlq(monkeypatch, module)
    relogio, _ = _cliente_real(monkeypatch, module, _rede_fora)
    inicio = relogio.agora

    with pytest.raises(Exception):
        module.insert_rows_json_with_retry_and_dlq("proj.ds.tbl", [{"a": 1}])

    # 3 tentativas x (até 10s de retry + a última requisição de 10s) + backoff.
    assert relogio.agora - inicio <= 3 * 20 + 1.5
    assert desviados == [("proj.ds.tbl", [{"a": 1}])]


@pytest.mark.parametrize("rede, duracao", [(_rede_fora, 10.0), (_rede_recusada, 0.0)])
def test_encerramento_com_bigquery_fora_faz_uma_requisicao_por_tabela(
    monkeypatch, rede, duracao
):
    """O defeito que prendia o SIGTERM até o SIGKILL, com a DLQ ainda vazia.

    O relógio falso soma o tempo das duas tabelas; de verdade elas vão em paralelo.
    """
    module = _carregar_bigquery(
        monkeypatch,
        "bq_teto_encerramento",
        BIGQUERY_BATCH_SIZE=1000,
        BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS=5.0,
    )
    desviados = _espionar_dlq(monkeypatch, module)
    relogio, requisicoes = _cliente_real(monkeypatch, module, rede)
    module.enqueue_bigquery_row("proj.ds.a", {"i": 1})
    module.enqueue_bigquery_row("proj.ds.b", {"i": 2})
    inicio = relogio.agora

    module._writer.stop()

    assert len(requisicoes) == 2
    assert relogio.agora - inicio == duracao
    assert sorted(desviados) == [
        ("proj.ds.a", [{"i": 1}]),
        ("proj.ds.b", [{"i": 2}]),
    ]


def test_falha_curta_da_rede_ainda_e_absorvida(monkeypatch):
    """O teto não pode virar desistência: um soluço não deve custar a DLQ."""
    module = _carregar_bigquery(
        monkeypatch, "bq_teto_soluco", BIGQUERY_WRITE_TIMEOUT_SECONDS=10.0
    )
    desviados = _espionar_dlq(monkeypatch, module)

    def _cai_uma_vez(n, _timeout, _relogio):
        if n == 1:
            raise ConnectionError("conexão derrubada")
        return _resposta_ok()

    _, requisicoes = _cliente_real(monkeypatch, module, _cai_uma_vez)

    module.insert_rows_json_with_retry_and_dlq("proj.ds.tbl", [{"a": 1}])

    assert len(requisicoes) == 2
    assert desviados == []
    assert module.get_bigquery_write_metrics()["insert_calls"] == 1


def test_insert_id_e_o_mesmo_em_todas_as_tentativas(monkeypatch):
    """Sem isso, tentativa gravada mas não confirmada é duplicada pela seguinte."""
    module = _carregar_bigquery(
        monkeypatch, "bq_insert_id", BIGQUERY_WRITE_TIMEOUT_SECONDS=10.0
    )
    _espionar_dlq(monkeypatch, module)
    _, requisicoes = _cliente_real(monkeypatch, module, _rede_fora)

    with pytest.raises(Exception):
        module.insert_rows_json_with_retry_and_dlq("proj.ds.tbl", [{"a": 1}, {"a": 2}])

    assert module.get_bigquery_write_metrics()["insert_calls"] == 3
    ids = {tuple(linha["insertId"] for linha in lote) for lote in requisicoes}
    assert len(ids) == 1, "cada tentativa usou um insertId diferente"
    (por_linha,) = ids
    assert len(set(por_linha)) == 2, "linhas distintas dividiram o mesmo insertId"


def test_retry_esgotado_da_lib_segue_transitorio(monkeypatch):
    """`RetryError` tratado como permanente mandaria o item do replay ao poison."""
    from google.api_core.exceptions import RetryError

    module = _carregar_bigquery(
        monkeypatch, "bq_retry_error", BIGQUERY_WRITE_TIMEOUT_SECONDS=10.0
    )
    _cliente_real(monkeypatch, module, _rede_fora)

    with pytest.raises(RetryError) as capturado:
        module._insert_rows_json_raw("proj.ds.tbl", [{"a": 1}])

    assert module._e_falha_permanente(capturado.value) is False


def test_falha_ao_mover_para_poison_nao_vira_laco_infinito(monkeypatch, app_context):
    """Item que não sai da cabeça da lista prenderia a thread para sempre.

    O laço relê a cabeça a cada iteração: sem tratar a remoção que falha, o
    mesmo item seria reprocessado indefinidamente, segurando uma thread do pool
    de escrita e impedindo o worker de drain de voltar.
    """
    module = _carregar_bigquery(monkeypatch, "bq_poison_travado")
    _espionar_bigquery(monkeypatch, module, erro=BadRequest("schema"))
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq(), _item_dlq()]})
    app_context.redis_sync = redis
    monkeypatch.setattr(
        module,
        "_mover_para_poison",
        lambda *_a, **_k: False,  # Redis recusa a remoção
    )

    resumo = module._replay_dlq_redis(limite=10)

    assert resumo["erros"], "a falha de remoção não foi reportada"
    assert len(redis.listas["bq_dlq:proj.ds.tbl"]) == 2, "o item foi perdido"


def test_item_sem_payload_e_descartado_sem_travar(monkeypatch, app_context):
    """Registro vazio não tem o que reprocessar, mas não pode bloquear a fila."""
    module = _carregar_bigquery(monkeypatch, "bq_payload_vazio")
    chamadas = _espionar_bigquery(monkeypatch, module)
    redis = _RedisFalso({"bq_dlq:proj.ds.tbl": [_item_dlq(payload=[]), _item_dlq()]})
    app_context.redis_sync = redis

    resumo = module._replay_dlq_redis(limite=10)

    assert resumo["itens"] == 1
    assert len(chamadas) == 1
    assert redis.listas["bq_dlq:proj.ds.tbl"] == []


# ---------------------------------------------------------------------------
# Paridade do fallback em arquivo com o Redis
#
# O caminho em arquivo roda exatamente quando o Redis — a proteção principal —
# está fora. Ele tinha três furos que o caminho no Redis já não tinha: item
# recusado era descartado, o arquivo crescia sem teto e nada expirava. Os três
# são perda de dado ou risco operacional no momento de maior fragilidade.
# ---------------------------------------------------------------------------


def test_item_recusado_vai_para_arquivo_de_poison_em_vez_de_sumir(
    monkeypatch, tmp_path
):
    """Antes, a linha recusada era pulada e sumia no rewrite final do arquivo."""
    module = _carregar_bigquery(
        monkeypatch, "bq_poison_arquivo", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    _espionar_bigquery(monkeypatch, module, erro=BadRequest("schema inválido"))

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    (dlq_dir / "dlq_proj_ds_tbl.jsonl").write_text(_item_dlq() + "\n", encoding="utf-8")

    resumo = module._replay_dlq_arquivos(limite=10)

    assert resumo["poison"] == 1
    poison = dlq_dir / "dlq_proj_ds_tbl.poison.jsonl"
    assert poison.exists(), "o payload recusado foi descartado"

    # O payload chega inteiro, e o item ganha o motivo da recusa definitiva —
    # que é o que o operador precisa ler para corrigir a causa. Comparar a
    # linha byte a byte com a original prenderia a ausência dessa anotação.
    gravado = json.loads(poison.read_text(encoding="utf-8").strip())
    assert gravado["payload"] == json.loads(_item_dlq())["payload"]
    assert "schema inválido" in gravado["poison_error"]


def test_linha_ilegivel_em_arquivo_vai_para_poison(monkeypatch, tmp_path):
    """Entrada corrompida também é dado — some da fila, não do disco."""
    module = _carregar_bigquery(
        monkeypatch, "bq_poison_ilegivel", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    _espionar_bigquery(monkeypatch, module)

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    (dlq_dir / "dlq_proj_ds_tbl.jsonl").write_text(
        "{isso não é json}\n", encoding="utf-8"
    )

    resumo = module._replay_dlq_arquivos(limite=10)

    assert resumo["poison"] == 1
    poison = dlq_dir / "dlq_proj_ds_tbl.poison.jsonl"
    assert "{isso não é json}" in poison.read_text(encoding="utf-8")


def test_arquivo_de_poison_nao_e_reprocessado(monkeypatch, tmp_path):
    """`dlq_*.jsonl` casa com o nome do poison; reprocessá-lo seria um laço."""
    module = _carregar_bigquery(
        monkeypatch, "bq_poison_nao_reprocessa", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    chamadas = _espionar_bigquery(monkeypatch, module)

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    poison = dlq_dir / "dlq_proj_ds_tbl.poison.jsonl"
    poison.write_text(_item_dlq() + "\n", encoding="utf-8")

    resumo = module._replay_dlq_arquivos(limite=10)

    assert chamadas == [], "o BigQuery foi chamado com um payload já recusado"
    assert resumo["itens"] == 0
    assert poison.exists(), "o arquivo de poison foi consumido"


def test_poison_em_arquivo_conta_como_poison_na_profundidade(monkeypatch, tmp_path):
    """`check_bigquery_dlq` usa a distinção para dizer se precisa de gente."""
    module = _carregar_bigquery(
        monkeypatch,
        "bq_profundidade_poison_arquivo",
        DATA_DIR=str(tmp_path),
        REDIS_URL=None,
    )

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    (dlq_dir / "dlq_proj_ds_a.jsonl").write_text(_item_dlq() + "\n", encoding="utf-8")
    (dlq_dir / "dlq_proj_ds_a.poison.jsonl").write_text(
        _item_dlq() + "\n" + _item_dlq() + "\n", encoding="utf-8"
    )

    profundidade = module.get_dlq_depth()

    assert profundidade["arquivos"] == 1
    assert profundidade["poison"] == 2
    assert profundidade["total"] == 3


def test_dlq_em_arquivo_respeita_o_teto_de_itens(monkeypatch, tmp_path):
    """Sem teto, uma indisponibilidade longa do Redis enche o disco do pod."""
    module = _carregar_bigquery(
        monkeypatch,
        "bq_teto_arquivo",
        DATA_DIR=str(tmp_path),
        REDIS_URL=None,
        BIGQUERY_DLQ_MAX_ITEMS=3,
    )
    # Força a conferência a cada append, em vez de esperar o arquivo passar de
    # `max_items * _DLQ_LINHA_MEDIA_BYTES`.
    monkeypatch.setattr(module, "_DLQ_LINHA_MEDIA_BYTES", 1)

    criticos = []
    monkeypatch.setattr(
        module.logger, "critical", lambda msg, *_a, **_k: criticos.append(msg)
    )

    for i in range(6):
        module._persist_to_dlq("proj.ds.tbl", [{"i": i}], "erro")

    linhas = [
        json.loads(linha)
        for linha in (tmp_path / "bq_dlq" / "dlq_proj_ds_tbl.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if linha.strip()
    ]

    assert len(linhas) == 3, "o teto não foi aplicado"
    # As mais antigas é que saem, como no `LTRIM(-max, -1)` do Redis.
    assert [linha["payload"][0]["i"] for linha in linhas] == [3, 4, 5]
    assert any("DESCARTADOS" in msg for msg in criticos), (
        "descarte de DLQ passou sem log crítico"
    )


def test_arquivo_de_dlq_expira_apos_o_ttl(monkeypatch, tmp_path):
    """O TTL limita disco e, sobretudo, a retenção do dado pessoal do payload."""
    module = _carregar_bigquery(
        monkeypatch,
        "bq_ttl_arquivo",
        DATA_DIR=str(tmp_path),
        REDIS_URL=None,
        BIGQUERY_DLQ_TTL_SECONDS=100,
    )

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    velho = dlq_dir / "dlq_proj_ds_velho.jsonl"
    novo = dlq_dir / "dlq_proj_ds_novo.jsonl"
    velho.write_text(_item_dlq() + "\n", encoding="utf-8")
    novo.write_text(_item_dlq() + "\n", encoding="utf-8")

    import os

    antigo = module._time.time() - 500
    os.utime(velho, (antigo, antigo))

    module._expirar_arquivos_dlq()

    assert not velho.exists(), "arquivo vencido continuou em disco"
    assert novo.exists(), "arquivo dentro da validade foi removido"


def test_arquivo_que_ainda_recebe_escrita_nao_expira(monkeypatch, tmp_path):
    """O relógio é o `mtime`: append renova, como o `EXPIRE` renova no Redis."""
    module = _carregar_bigquery(
        monkeypatch,
        "bq_ttl_renova",
        DATA_DIR=str(tmp_path),
        REDIS_URL=None,
        BIGQUERY_DLQ_TTL_SECONDS=100,
    )

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    arquivo = dlq_dir / "dlq_proj_ds_tbl.jsonl"
    arquivo.write_text(_item_dlq() + "\n", encoding="utf-8")

    import os

    antigo = module._time.time() - 500
    os.utime(arquivo, (antigo, antigo))

    module._persist_to_dlq("proj.ds.tbl", [{"novo": 1}], "erro")
    module._expirar_arquivos_dlq()

    assert arquivo.exists(), "o append não renovou a validade do arquivo"


# ---------------------------------------------------------------------------
# Contadores expostos
# ---------------------------------------------------------------------------


def test_taxa_de_agrupamento_mede_o_criterio_de_aceite(monkeypatch):
    """`rows_written / insert_calls` é o CHATR-118 em um número."""
    module = _carregar_bigquery(monkeypatch, "bq_taxa", BIGQUERY_BATCH_SIZE=5)
    _espionar_bigquery(monkeypatch, module)

    for i in range(10):
        module.enqueue_bigquery_row("proj.ds.tbl", {"i": i})

    metricas = module.get_bigquery_write_metrics()

    assert metricas["insert_calls"] == 2
    assert metricas["rows_written"] == 10
    assert metricas["taxa_agrupamento"] == 5.0


def test_metricas_nao_penduram_quando_o_buffer_esta_travado(monkeypatch):
    """A leitura roda na event loop (`/health/detail`); não pode esperar sem teto."""
    module = _carregar_bigquery(monkeypatch, "bq_metricas_lock")
    # Pelos globais do método, e não por `src.utils.bq_writer`: o teste troca
    # módulos em `sys.modules`, e o nome poderia resolver para outra carga.
    monkeypatch.setitem(
        type(module._writer).metrics.__globals__, "METRICS_LOCK_TIMEOUT_SECONDS", 0.01
    )

    module._writer._buffer_lock.acquire()
    try:
        metricas = module.get_bigquery_write_metrics()
    finally:
        module._writer._buffer_lock.release()

    # `None`, e não `0`: quem lê precisa distinguir "buffer vazio" de "não deu
    # para medir" — o contrário faria concluir que não há linha parada.
    assert metricas["rows_buffered"] is None
    assert metricas["tables_buffered"] is None
    assert "rows_enqueued" in metricas


# ---------------------------------------------------------------------------
# Operação sobre o poison
#
# O poison era write-only: escrito por `_mover_para_poison`, nunca lido de
# volta. A única saída era o TTL expirando — em silêncio, no caso do Redis. É o
# mesmo defeito que a D3 corrigiu para a DLQ principal, um nível abaixo, e
# deixava o critério "disponível para reprocessamento manual" do CHATR-126 sem
# atender para esses itens.
# ---------------------------------------------------------------------------


def test_inspecao_de_poison_nao_consome_a_fila(monkeypatch, app_context):
    """É a operação que vem antes de decidir; não pode alterar nada."""
    module = _carregar_bigquery(monkeypatch, "bq_poison_inspeciona")
    redis = _RedisFalso({"bq_dlq_poison:proj.ds.tbl": [_item_dlq(), _item_dlq()]})
    app_context.redis_sync = redis

    resultado = module.inspecionar_poison()

    assert resultado["total"] == 2
    assert len(redis.listas["bq_dlq_poison:proj.ds.tbl"]) == 2, "a inspeção consumiu"


def test_inspecao_omite_o_payload_por_padrao(monkeypatch, app_context):
    """O payload carrega telefone, endereço e coordenada.

    A saída do CLI vai para o terminal do operador e, com frequência, para o
    scrollback ou para o log de um job — espalhar o dado pessoal ali seria
    tirá-lo justamente dos lugares onde ele é controlado. O nome do campo é
    estrutura e basta para diagnosticar schema; o valor é que não sai.
    """
    module = _carregar_bigquery(monkeypatch, "bq_poison_sem_payload")
    item = json.dumps(
        {
            "table_full_name": "proj.ds.tbl",
            "failed_at": "2026-08-20T10:00:00.000000",
            "error": "campo user_id inválido",
            "payload": [{"user_id": "5521999999999", "feedback": "texto"}],
        }
    )
    redis = _RedisFalso({"bq_dlq_poison:proj.ds.tbl": [item]})
    app_context.redis_sync = redis

    resultado = module.inspecionar_poison()
    primeiro = resultado["itens"][0]

    assert "payload" not in primeiro
    assert "5521999999999" not in json.dumps(resultado, ensure_ascii=False)
    # O que sobra é o que resolve um erro de schema.
    assert primeiro["campos"] == ["feedback", "user_id"]
    assert primeiro["erro"] == "campo user_id inválido"
    assert primeiro["linhas"] == 1


def test_inspecao_inclui_o_payload_sob_pedido_explicito(monkeypatch, app_context):
    module = _carregar_bigquery(monkeypatch, "bq_poison_com_payload")
    redis = _RedisFalso({"bq_dlq_poison:proj.ds.tbl": [_item_dlq()]})
    app_context.redis_sync = redis

    resultado = module.inspecionar_poison(incluir_payload=True)

    assert resultado["itens"][0]["payload"] == [{"a": 1}]


def test_reenfileirar_devolve_o_poison_para_a_dlq(monkeypatch, app_context):
    """O critério do CHATR-126 aplicado ao poison: existe caminho de volta."""
    module = _carregar_bigquery(monkeypatch, "bq_poison_requeue")
    redis = _RedisFalso({"bq_dlq_poison:proj.ds.tbl": [_item_dlq()]})
    app_context.redis_sync = redis

    resumo = module.reenfileirar_poison(limite=10)

    assert resumo["itens"] == 1
    assert redis.listas["bq_dlq_poison:proj.ds.tbl"] == [], "o item ficou no poison"
    assert redis.listas["bq_dlq:proj.ds.tbl"] == [_item_dlq()]


def test_reenfileirar_para_dlq_cheia_registra_o_descarte(monkeypatch, app_context):
    """A volta do poison pode custar o item mais antigo da DLQ de destino.

    A DLQ segue recebendo enquanto o operador reenfileira: devolver para uma
    fila já no teto expulsa a cabeça dela. O comando não pode reportar só o que
    devolveu — o saldo pode ser negativo, e quem rodou é quem precisa saber.
    """
    module = _carregar_bigquery(
        monkeypatch, "bq_poison_requeue_teto", BIGQUERY_DLQ_MAX_ITEMS=2
    )
    mais_antigo = _item_dlq(payload=[{"antigo": True}])
    redis = _RedisFalso(
        {
            "bq_dlq:proj.ds.tbl": [mais_antigo, _item_dlq(payload=[{"meio": True}])],
            "bq_dlq_poison:proj.ds.tbl": [_item_dlq(payload=[{"volta": True}])],
        }
    )
    app_context.redis_sync = redis
    criticos = []
    monkeypatch.setattr(
        module.logger, "critical", lambda msg, *_a, **_k: criticos.append(msg)
    )

    resumo = module.reenfileirar_poison(limite=10)

    dlq = redis.listas["bq_dlq:proj.ds.tbl"]
    assert resumo["itens"] == 1
    assert len(dlq) == 2, "o teto da DLQ não foi aplicado na devolução"
    assert mais_antigo not in dlq
    assert resumo["descartados"] == 1, "a perda não chegou ao resumo do comando"
    assert any("DESCARTADOS" in msg for msg in criticos), (
        "item cortado da DLQ sumiu sem log crítico"
    )
    assert module.get_bigquery_write_metrics()["dlq_items_dropped"] == 1


def test_reenfileirar_nao_perde_item_com_entrada_ilegivel(monkeypatch, app_context):
    """Sem tabela de destino não há para onde voltar — fica, não some."""
    module = _carregar_bigquery(monkeypatch, "bq_poison_requeue_ilegivel")
    redis = _RedisFalso({"bq_dlq_poison:proj.ds.tbl": ["{quebrado}"]})
    app_context.redis_sync = redis

    resumo = module.reenfileirar_poison(limite=10)

    assert resumo["itens"] == 0
    assert resumo["erros"], "a entrada ilegível passou sem ser reportada"
    assert redis.listas["bq_dlq_poison:proj.ds.tbl"] == ["{quebrado}"]


def test_reenfileirar_poison_em_arquivo(monkeypatch, tmp_path):
    module = _carregar_bigquery(
        monkeypatch,
        "bq_poison_requeue_arquivo",
        DATA_DIR=str(tmp_path),
        REDIS_URL=None,
    )

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir()
    poison = dlq_dir / "dlq_proj_ds_tbl.poison.jsonl"
    poison.write_text(_item_dlq() + "\n", encoding="utf-8")

    resumo = module.reenfileirar_poison(limite=10)

    assert resumo["itens"] == 1
    assert not poison.exists(), "o arquivo de poison não foi consumido"
    devolvido = dlq_dir / "dlq_proj_ds_tbl.jsonl"
    assert _item_dlq() in devolvido.read_text(encoding="utf-8")


def test_descartar_poison_apaga_e_registra(monkeypatch, app_context):
    """O TTL faz o mesmo em silêncio; aqui a perda é decidida e fica no log."""
    module = _carregar_bigquery(monkeypatch, "bq_poison_purge")
    redis = _RedisFalso({"bq_dlq_poison:proj.ds.tbl": [_item_dlq(), _item_dlq()]})
    app_context.redis_sync = redis

    criticos = []
    monkeypatch.setattr(
        module.logger, "critical", lambda msg, *_a, **_k: criticos.append(msg)
    )

    resumo = module.descartar_poison()

    assert resumo["itens"] == 2
    assert redis.llen("bq_dlq_poison:proj.ds.tbl") == 0
    assert any("DESCARTADOS" in msg for msg in criticos)


def test_profundidade_reporta_tabela_e_prazo_do_poison(
    monkeypatch, tmp_path, app_context
):
    """Sem prazo, o operador só descobre o TTL quando ele já venceu."""
    module = _carregar_bigquery(
        monkeypatch, "bq_poison_prazo", DATA_DIR=str(tmp_path), REDIS_URL=None
    )
    redis = _RedisFalso({"bq_dlq_poison:proj.ds.tbl": [_item_dlq()]})
    redis.ttls["bq_dlq_poison:proj.ds.tbl"] = 540000
    app_context.redis_sync = redis

    profundidade = module.get_dlq_depth()

    assert profundidade["poison"] == 1
    assert profundidade["poison_tabelas"] == ["proj.ds.tbl"]
    assert profundidade["poison_expira_em_s"] == 540000


def test_formatar_duracao_cobre_as_faixas_uteis(monkeypatch):
    """Carregado isolado como os demais: o import real exigiria o env da aplicação."""
    module = _carregar_bigquery(monkeypatch, "bq_duracao")

    assert module.formatar_duracao(540000) == "6d6h"
    assert module.formatar_duracao(3700) == "1h1m"
    assert module.formatar_duracao(90) == "1m"
    assert module.formatar_duracao(5) == "5s"
    assert module.formatar_duracao(0) == "vencido"
    assert module.formatar_duracao(None) == "sem prazo"


def _relogio() -> float:
    """Relógio monotônico, para medir prazo sem depender do relógio de parede."""
    import time

    return time.monotonic()


def _relogio_parede() -> float:
    """Relógio de parede — é o que o `mtime` do arquivo usa."""
    import time

    return time.time()


# ---------------------------------------------------------------------------
# Encerramento: o que já foi submetido ao pool ainda entra no buffer
# ---------------------------------------------------------------------------


def test_encerramento_espera_a_fila_do_pool_antes_do_flush(monkeypatch):
    """A última janela de perda do caminho de escrita.

    Uma escrita disparada em background é submetida ao pool e só entra no
    buffer quando a thread executa. No encerramento, o que ainda estava na fila
    do executor era cancelado: a linha não estava no buffer (o flush não a
    alcançava) e nunca chegou a falhar no BigQuery (a DLQ não a recebia). Sumia
    sem log nenhum — a mesma perda que o resto do módulo existe para eliminar,
    um passo depois de toda a proteção.
    """
    module = _carregar_bigquery(
        monkeypatch,
        "bq_dreno_encerramento",
        BIGQUERY_WRITE_MAX_WORKERS=1,
        BIGQUERY_SHUTDOWN_DRAIN_SECONDS=5.0,
    )
    chamadas = _espionar_bigquery(monkeypatch, module)

    # Uma única thread no pool: o primeiro job segura a fila enquanto o segundo
    # espera. É o segundo que o encerramento perdia.
    liberar = threading.Event()
    executor = module._get_write_executor()
    executor.submit(liberar.wait)
    futuro = executor.submit(
        module.enqueue_bigquery_row, "proj.ds.tbl", {"id": "na-fila"}
    )

    # Enquanto o job não roda, a linha não existe em lugar nenhum.
    with module._writer._buffer_lock:
        assert module._writer._buffer.get("proj.ds.tbl") is None

    liberar.set()
    module._writer.stop()

    assert futuro.done() and futuro.exception() is None
    linhas = [linha for _tabela, lote in chamadas for linha in lote]
    assert {"id": "na-fila"} in linhas, (
        "a linha que estava na fila do pool não chegou ao BigQuery"
    )


@pytest.mark.parametrize("caminho", ["resposta", "alerta_grave", "fila_do_cor"])
@pytest.mark.asyncio
async def test_escrita_em_background_presa_na_fila_do_pool_nao_se_perde(
    monkeypatch, caminho
):
    """Os três `save_*_background` submetem pelo writer, não pelo pool cru.

    Com o pool preso além do prazo, só o registro de jobs sabe que a escrita
    existe: a linha não chegou ao buffer nem ao BigQuery.
    """
    import asyncio

    module = _carregar_bigquery(
        monkeypatch,
        "bq_jobs_com_dono",
        ENVIRONMENT="teste",
        BIGQUERY_WRITE_MAX_WORKERS=1,
        BIGQUERY_SHUTDOWN_DRAIN_SECONDS=0.05,
    )
    chamadas = _espionar_bigquery(monkeypatch, module)
    travar = threading.Event()
    module._get_write_executor().submit(travar.wait, 10)

    alerta = {
        "alert_id": "alerta-sintetico",
        "user_id": "usuario-sintetico",
        "alert_type": "alagamento",
        "severity": "critica",
        "description": "descricao sintetica",
        "address": "endereco sintetico",
        "latitude": 0.0,
        "longitude": 0.0,
        "timestamp": "2026-01-01T00:00:00",
        "environment": "teste",
    }
    if caminho == "resposta":
        escrita = module.save_response_in_bq_background(
            {"a": 1}, "endpoint-sintetico", "ds", "tbl", "teste"
        )
    elif caminho == "alerta_grave":
        escrita = module.save_cor_alert_in_bq_background(**alerta)
    else:
        escrita = module.save_cor_alert_to_queue_background(**alerta)
    task = asyncio.create_task(escrita)
    await asyncio.sleep(0)

    module._writer.stop()
    travar.set()
    await asyncio.wait_for(task, 5)

    assert sum(len(linhas) for _, linhas in chamadas) == 1


def test_span_so_diz_duravel_quando_a_escrita_direta_foi_confirmada(monkeypatch):
    """No encerramento a escrita direta vai ao buffer: ainda pode acabar na DLQ."""
    module = _carregar_bigquery(monkeypatch, "bq_span_duravel")
    _espionar_bigquery(monkeypatch, module)
    atributos = {}
    span = types.SimpleNamespace(set_attribute=atributos.__setitem__)

    module._gravar_linha("proj.ds.tbl", {"i": 1}, use_batch=False, span=span)
    assert atributos["bigquery.durable"] is True

    module._writer._encerrando.set()
    module._gravar_linha("proj.ds.tbl", {"i": 2}, use_batch=False, span=span)
    assert atributos["bigquery.durable"] is False


def test_dreno_do_pool_respeita_o_prazo(monkeypatch):
    """Esperar sem teto converteria escrita pendurada em pod que não termina.

    E aí o SIGKILL levaria o buffer inteiro — a perda que o dreno existe para
    reduzir. O prazo é o que mantém o encerramento dentro do
    `terminationGracePeriod`.
    """
    module = _carregar_bigquery(
        monkeypatch,
        "bq_dreno_prazo",
        BIGQUERY_WRITE_MAX_WORKERS=1,
        BIGQUERY_SHUTDOWN_DRAIN_SECONDS=0.2,
    )

    travar = threading.Event()
    module._get_write_executor().submit(travar.wait)

    inicio = _relogio()
    module._writer._drenar_pool(0.2)
    decorrido = _relogio() - inicio

    travar.set()
    assert decorrido < 3.0, f"o dreno ignorou o prazo e esperou {decorrido:.1f}s"


def test_dreno_sem_pool_criado_e_no_op(monkeypatch):
    """Encerramento antes da primeira escrita não pode custar prazo nenhum."""
    module = _carregar_bigquery(monkeypatch, "bq_dreno_sem_pool")

    assert module._writer._executor is None
    inicio = _relogio()
    module._writer._drenar_pool(5.0)
    assert _relogio() - inicio < 1.0


# ---------------------------------------------------------------------------
# Manutenção: primeira varredura e expiração independente do drain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_primeira_varredura_nao_espera_o_intervalo_cheio(monkeypatch):
    """A DLQ do Redis sobrevive ao pod; a do processo anterior já está lá no boot.

    Com a espera inicial igual ao intervalo, esse dado ficava parado cinco
    minutos sem motivo. O intervalo folgado existe para não empilhar tentativa
    enquanto o BigQuery está fora — problema da varredura recorrente, não da
    primeira.
    """
    import asyncio

    module = _carregar_bigquery(
        monkeypatch,
        "bq_drain_primeira",
        BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS=3600,
    )
    monkeypatch.setattr(module, "_PRIMEIRA_VARREDURA_SEGUNDOS", 0.01)

    varreduras = []
    monkeypatch.setattr(
        module,
        "replay_bigquery_dlq",
        lambda: (
            varreduras.append(True)
            or {"itens": 0, "linhas": 0, "poison": 0, "pendentes": 0, "erros": []}
        ),
    )

    task = asyncio.create_task(module.drain_bigquery_dlq_loop())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if varreduras:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert varreduras, "a primeira varredura esperou o intervalo cheio"


@pytest.mark.asyncio
async def test_apos_a_primeira_o_worker_volta_ao_intervalo_normal(monkeypatch):
    """A espera curta é só da primeira: repeti-la viraria varredura de 15s."""
    import asyncio

    module = _carregar_bigquery(
        monkeypatch,
        "bq_drain_cadencia",
        BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS=3600,
    )
    monkeypatch.setattr(module, "_PRIMEIRA_VARREDURA_SEGUNDOS", 0.01)

    esperas = []
    sleep_real = asyncio.sleep

    async def _sleep_espiao(segundos):
        esperas.append(segundos)
        await sleep_real(0 if segundos > 1 else segundos)

    monkeypatch.setattr(module.asyncio, "sleep", _sleep_espiao)
    monkeypatch.setattr(
        module,
        "replay_bigquery_dlq",
        lambda: {"itens": 0, "linhas": 0, "poison": 0, "pendentes": 0, "erros": []},
    )

    task = asyncio.create_task(module.drain_bigquery_dlq_loop())
    for _ in range(200):
        await sleep_real(0.01)
        if len(esperas) >= 2:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert esperas[0] == 0.01
    assert esperas[1] == 3600


@pytest.mark.asyncio
async def test_expiracao_de_arquivos_independe_do_worker_de_drain(
    monkeypatch, tmp_path
):
    """O TTL do arquivo é o que limita a retenção de dado pessoal.

    Rodando só dentro de `_replay_dlq_arquivos`, ele não acontecia com o drain
    desligado nem em execução local — e o payload (telefone, endereço,
    coordenada) ficava em disco indefinidamente.
    """
    module = _carregar_bigquery(
        monkeypatch,
        "bq_expira_startup",
        DATA_DIR=str(tmp_path),
        REDIS_URL=None,
        BIGQUERY_DLQ_TTL_SECONDS=60,
    )

    dlq_dir = tmp_path / "bq_dlq"
    dlq_dir.mkdir(parents=True, exist_ok=True)
    vencido = dlq_dir / "dlq_proj_ds_tbl.jsonl"
    vencido.write_text(json.dumps(_item_dlq()) + "\n", encoding="utf-8")
    import os

    antigo = _relogio_parede() - 3600
    os.utime(vencido, (antigo, antigo))

    await module.expirar_arquivos_dlq_async()

    assert not vencido.exists(), "arquivo vencido sobreviveu à expiração no startup"


@pytest.mark.asyncio
async def test_expiracao_no_startup_nao_derruba_o_boot(monkeypatch):
    """Limpeza de disco não pode ser motivo de o servidor não subir."""
    module = _carregar_bigquery(monkeypatch, "bq_expira_falha")

    def _explodir():
        raise OSError("disco indisponível")

    monkeypatch.setattr(module, "_expirar_arquivos_dlq", _explodir)

    await module.expirar_arquivos_dlq_async()


def test_motivo_do_poison_e_anotado_sem_apagar_o_erro_original(monkeypatch):
    """A recusa definitiva não é necessariamente a falha que levou à DLQ.

    Um item pode entrar por indisponibilidade do BigQuery e só depois, numa
    varredura do drain, ser recusado por schema. Mostrar ao operador a mensagem
    da entrada faria a listagem do poison apontar para o lugar errado — e a
    correção proposta pela D15 é justamente ler o campo recusado no erro.
    """
    module = _carregar_bigquery(monkeypatch, "bq_poison_motivo")

    anotado = json.loads(
        module._marcar_motivo_do_poison(_item_dlq(), "400 no such field: cep")
    )

    assert anotado["poison_error"] == "400 no such field: cep"
    assert anotado["error"] == "falha anterior", "o erro original foi sobrescrito"
    assert anotado["payload"] == json.loads(_item_dlq())["payload"]
    assert anotado["poison_at"]

    resumo = module._resumir_item_poison(json.dumps(anotado), "redis", "proj.ds.tbl")
    assert resumo["erro"] == "400 no such field: cep"
    assert resumo["erro_original"] == "falha anterior"


def test_entrada_ilegivel_vai_para_poison_sem_alteracao(monkeypatch):
    """Não há onde anotar num item que não é JSON — e ele não pode ser perdido."""
    module = _carregar_bigquery(monkeypatch, "bq_poison_motivo_ilegivel")

    bruto = "{isso não é json}"
    assert module._marcar_motivo_do_poison(bruto, "qualquer motivo") == bruto
    assert module._marcar_motivo_do_poison(_item_dlq(), None) == _item_dlq()
