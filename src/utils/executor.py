"""`run_in_executor` que não perde o contexto do chamador.

Todo estado "de request" do servidor vive em `contextvars`: o span corrente do
OpenTelemetry e, desde o CHATR-148, o `user_id`/`request_id` de
`src.middleware.request_context`. `loop.run_in_executor` executa a função numa
thread do pool sem copiar esse contexto, então qualquer trabalho síncrono
empurrado para fora do event loop (cliente do BigQuery, geocodificação, LLM,
Redis síncrono da DLQ) perderia os dois de uma vez.

O helper é o único caminho para o executor em código de produção: usar
`loop.run_in_executor` cru num site novo reabre o buraco, e o site só denuncia
isso depois, num trace órfão ou num log sem usuário.
"""

from __future__ import annotations

import asyncio
import contextvars
from concurrent.futures import Executor, Future
from typing import Any, Callable, TypeVar

_T = TypeVar("_T")


def run_in_executor_with_context(
    loop: asyncio.AbstractEventLoop,
    executor: Executor | None,
    func: Callable[..., _T],
    *args: Any,
) -> Future[_T]:
    """`loop.run_in_executor` que leva o contexto inteiro para a thread.

    O span corrente do OpenTelemetry vive num `contextvar`, e
    `run_in_executor` executa a função numa thread do pool sem copiar o
    contexto do chamador. O efeito é que todo span aberto dentro do executor
    (`bigquery.query`, `bigquery.save_response`, …) nascia como raiz de um
    trace próprio em vez de filho do `mcp.tool_call` que o originou: os spans
    existiam, com duração e status, mas não havia como ir da tool lenta até a
    query que a segurou. O mesmo vale para o `user_id` e o `request_id` do
    request, que seriam lidos como ausentes dentro da thread.

    `contextvars.copy_context()` tira um retrato do contexto aqui, do lado do
    event loop, e `ctx.run(...)` o restaura dentro da thread — que é
    exatamente o que `asyncio.to_thread` faz. Não usamos `to_thread` direto
    porque ele não aceita escolher o executor, e as leituras de BigQuery
    rodam num pool dedicado (ver `_get_read_executor`).

    O retrato é uma cópia: a thread enxerga os valores do momento da chamada, e
    o que ela setar no contexto não volta para o chamador.
    """
    ctx = contextvars.copy_context()
    return loop.run_in_executor(executor, lambda: ctx.run(func, *args))
