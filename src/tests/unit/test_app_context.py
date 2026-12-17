"""`AppContext` e o holder de `src/context.py` (CHATR-147).

O que se verifica aqui é o contrato do contexto em si: o holder, o contexto de
processo criado sob demanda e o encerramento. Que cada acessor (`_get_read_executor`,
`get_async_redis_client`, ...) guarda o recurso no contexto é verificado junto
dos testes de cada um, em `unit/utils/` e `unit/health/`; que o lifespan o
preenche e o fecha, em `unit/app/test_app_factory.py`.

A fixture `app_context` (autouse, em `src/tests/conftest.py`) instala um
contexto novo por teste. Os testes que exercitam o holder "de fábrica" o
limpam à mão, e a fixture restaura o seu no fim.
"""

import threading
import types
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.context import AppContext, get_app_context, set_app_context


# ---------------------------------------------------------------------------
# Holder
# ---------------------------------------------------------------------------


def test_a_fixture_instala_o_contexto_do_teste_no_holder(app_context):
    assert get_app_context() is app_context


def test_sem_ninguem_ter_preenchido_o_holder_cria_um_contexto_vazio():
    """Script, `mcp.run()` local e import-time não passam pelo lifespan."""
    set_app_context(None)

    ctx = get_app_context()

    assert isinstance(ctx, AppContext)
    assert ctx.read_executor is None
    assert ctx.redis_async is None
    assert ctx.redis_sync is None
    assert ctx.token_manager is None
    assert ctx.redis_backend is None
    assert ctx.inflight_locks == {}
    assert ctx.inflight_refs == {}


def test_o_contexto_criado_sob_demanda_e_o_mesmo_nas_chamadas_seguintes():
    set_app_context(None)

    assert get_app_context() is get_app_context()


def test_threads_concorrentes_recebem_o_mesmo_contexto():
    """`_get_sync_redis_client()` roda em thread do executor de escrita."""
    set_app_context(None)
    barreira = threading.Barrier(8)
    recebidos = []

    def _pedir():
        barreira.wait()
        recebidos.append(get_app_context())

    threads = [threading.Thread(target=_pedir) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(recebidos) == 8
    assert all(ctx is recebidos[0] for ctx in recebidos)


def test_set_app_context_devolve_o_anterior_e_passa_a_valer_o_novo(app_context):
    novo = AppContext()

    anterior = set_app_context(novo)

    assert anterior is app_context
    assert get_app_context() is novo


def test_set_app_context_none_limpa_o_holder(app_context):
    assert set_app_context(None) is app_context

    assert get_app_context() is not app_context


def test_o_contexto_nao_faz_io_nem_cria_recursos_ao_nascer():
    """`create_app()` roda no import: nada de rede, disco ou thread aqui."""
    ctx = AppContext()

    assert ctx.read_executor is None
    assert ctx.started_at > 0


# ---------------------------------------------------------------------------
# Encerramento
# ---------------------------------------------------------------------------


def test_shutdown_do_pool_de_leituras_e_idempotente():
    ctx = AppContext()
    executor = ThreadPoolExecutor(max_workers=1)
    ctx.read_executor = executor

    ctx.shutdown_read_executor()
    ctx.shutdown_read_executor()  # `atexit` junto com o lifespan: não pode estourar

    assert ctx.read_executor is None
    with pytest.raises(RuntimeError):
        executor.submit(lambda: None)


@pytest.mark.asyncio
async def test_aclose_fecha_os_recursos_de_leitura_e_zera_os_campos():
    ordem = []
    ctx = AppContext()

    class _Executor:
        def shutdown(self, wait, cancel_futures):
            ordem.append(("executor", wait, cancel_futures))

    class _RedisAsync:
        async def aclose(self):
            ordem.append("redis_async")

    class _Backend:
        async def close(self):
            ordem.append("redis_backend")

    ctx.read_executor = _Executor()
    ctx.redis_async = _RedisAsync()
    ctx.redis_backend = _Backend()
    ctx.token_manager = object()

    await ctx.aclose()

    # Sem esperar query pendurada, e cancelando o que ainda está na fila.
    assert ordem == [("executor", False, True), "redis_async", "redis_backend"]
    assert ctx.read_executor is None
    assert ctx.redis_async is None
    assert ctx.redis_backend is None
    assert ctx.token_manager is None


@pytest.mark.asyncio
async def test_aclose_com_o_contexto_vazio_nao_faz_nada():
    await AppContext().aclose()


@pytest.mark.asyncio
async def test_falha_em_um_recurso_nao_impede_o_fechamento_dos_seguintes():
    """O shutdown tem de chegar ao fim, senão sobra conexão aberta."""
    ctx = AppContext()
    ctx.read_executor = MagicMock()
    ctx.read_executor.shutdown.side_effect = RuntimeError("pool quebrado")
    ctx.redis_async = types.SimpleNamespace(
        aclose=AsyncMock(side_effect=ConnectionError("redis fora"))
    )
    backend = types.SimpleNamespace(close=AsyncMock())
    ctx.redis_backend = backend

    await ctx.aclose()

    backend.close.assert_awaited_once()
    assert ctx.redis_async is None
    assert ctx.redis_backend is None


@pytest.mark.asyncio
async def test_backend_sem_close_nao_quebra_o_aclose():
    ctx = AppContext()
    ctx.redis_backend = object()

    await ctx.aclose()

    assert ctx.redis_backend is None


@pytest.mark.asyncio
async def test_aclose_deixa_o_caminho_de_escrita_em_paz():
    """O Redis síncrono é da DLQ, que sobrevive ao lifespan (e a SIGTERM não o roda).

    Fechar a conexão sob uma thread de escrita em andamento trocaria o registro
    na DLQ por uma queda para arquivo local. Os dicionários do single-flight
    também ficam: uma chamada em voo ainda os usa para liberar a própria chave.
    """
    ctx = AppContext()
    redis_sync = MagicMock()
    ctx.redis_sync = redis_sync
    lock = object()
    ctx.inflight_locks["k"] = lock
    ctx.inflight_refs["k"] = 1

    await ctx.aclose()

    redis_sync.close.assert_not_called()
    assert ctx.redis_sync is redis_sync
    assert ctx.inflight_locks == {"k": lock}
    assert ctx.inflight_refs == {"k": 1}


@pytest.mark.asyncio
async def test_aclose_nao_toca_o_estado_do_rock_in_rio():
    """O estado do line-up é só dado em memória: não há o que fechar nele.

    Um `aclose()` que o zerasse faria o último ciclo (e o cache quente) sumir
    de baixo de uma chamada em voo, sem nenhum recurso liberado em troca.
    """
    ctx = AppContext()
    state = ctx.get_rock_in_rio()
    state.memoria = {"gerado_em_epoch": 1.0, "shows": []}

    await ctx.aclose()

    assert ctx.rock_in_rio is state
    assert state.memoria == {"gerado_em_epoch": 1.0, "shows": []}
