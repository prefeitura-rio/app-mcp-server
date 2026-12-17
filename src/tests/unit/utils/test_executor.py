"""Testes de `src/utils/executor.py` (`run_in_executor_with_context`).

O helper nasceu no `tracing.py` para o contexto do OpenTelemetry e foi movido
para `src/utils` no CHATR-148: agora leva também o `user_id`/`request_id` do
request. Os três primeiros testes vieram de `test_tracing.py` sem alteração de
comportamento.
"""

import asyncio
import contextvars

import pytest

from src.middleware import request_context
from src.utils.executor import run_in_executor_with_context

_marcador = contextvars.ContextVar("marcador", default="ausente")


@pytest.mark.asyncio
async def test_run_in_executor_leva_o_contexto_para_a_thread():
    """É o que impede o span de BigQuery de virar raiz de trace própria.

    O contexto do OTel vive num `contextvar`; `run_in_executor` puro não o
    copia, e o span aberto na thread perdia o pai — a tool lenta deixava de
    apontar para a query que a segurou.
    """
    loop = asyncio.get_running_loop()
    _marcador.set("mcp.tool_call")

    visto = await run_in_executor_with_context(loop, None, lambda: _marcador.get())

    assert visto == "mcp.tool_call"


@pytest.mark.asyncio
async def test_run_in_executor_repassa_argumentos_posicionais():
    loop = asyncio.get_running_loop()

    resultado = await run_in_executor_with_context(
        loop, None, lambda a, b: (a, b), "query", 42
    )

    assert resultado == ("query", 42)


@pytest.mark.asyncio
async def test_run_in_executor_propaga_excecao_da_thread():
    loop = asyncio.get_running_loop()

    def _explode():
        raise ValueError("falha na thread")

    with pytest.raises(ValueError, match="falha na thread"):
        await run_in_executor_with_context(loop, None, _explode)


@pytest.mark.asyncio
async def test_user_id_e_request_id_sobrevivem_a_travessia_do_executor():
    """O contexto de request chega à thread: é o que permite casar a query lenta
    com o usuário que a disparou (CHATR-148)."""
    loop = asyncio.get_running_loop()
    user_token = request_context._user_id.set("usuario-sintetico-001")
    request_token = request_context._request_id.set("req-sintetico-001")
    try:
        visto = await run_in_executor_with_context(
            loop,
            None,
            lambda: (request_context.get_user_id(), request_context.get_request_id()),
        )
    finally:
        request_context._request_id.reset(request_token)
        request_context._user_id.reset(user_token)

    assert visto == ("usuario-sintetico-001", "req-sintetico-001")


@pytest.mark.asyncio
async def test_run_in_executor_cru_perde_o_contexto_de_request():
    """Controle do teste acima: sem o helper, a thread enxerga o contexto vazio.

    É esta diferença que justifica rotear todo `run_in_executor` de produção
    pelo helper.
    """
    loop = asyncio.get_running_loop()
    user_token = request_context._user_id.set("usuario-sintetico-001")
    try:
        visto = await loop.run_in_executor(None, request_context.get_user_id)
    finally:
        request_context._user_id.reset(user_token)

    assert visto == request_context.UNKNOWN_USER_ID


@pytest.mark.asyncio
async def test_o_que_a_thread_seta_nao_volta_para_o_chamador():
    """O retrato é uma cópia: a thread não contamina o contexto do event loop."""
    loop = asyncio.get_running_loop()

    def _na_thread():
        request_context._user_id.set("usuario-da-thread")

    await run_in_executor_with_context(loop, None, _na_thread)

    assert request_context.get_user_id() == request_context.UNKNOWN_USER_ID
