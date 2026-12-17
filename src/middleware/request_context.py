"""Contexto de request: `user_id` e `request_id` por `ContextVar` (CHATR-148).

O `user_id` é argumento de entrada da tool (`get_user_memory(user_id, ...)`),
vindo do cliente MCP, e não da autenticação. A fronteira da tool é, portanto,
onde ele chega, e o `RequestContextMiddleware` é quem o publica daí para baixo:
quem está abaixo da fronteira (log, span, código que apenas o repassava) lê
`get_user_id()` em vez de recebê-lo por parâmetro, camada por camada.

Duas propriedades importam:

- **Escopo de request.** `contexto_de_request()` seta os `ContextVar`s com
  `set()` e restaura o valor anterior com o token no `finally`, inclusive em
  exceção, e cada chamada de tool roda na própria task, então o contexto não
  vaza de uma chamada para outra.
- **Atravessa o executor.** `ContextVar` acompanha o `await`, mas não o
  `loop.run_in_executor`; `src.utils.executor.run_in_executor_with_context`
  copia o contexto para a thread.

LGPD: `user_id` é telefone do cidadão. Este módulo nunca o loga nem o põe em
mensagem de erro; quem o lê decide onde ele pode ir (o span `mcp.tool_call` o
leva, as métricas não).

Execução local (`IS_LOCAL=true`): o `FastMCP` de `mcp.server.fastmcp` não tem
middleware (o construtor não aceita `middleware=`), então o `create_app()` não
anexa o `RequestContextMiddleware` nessa execução. O contexto vem do mesmo
`contexto_de_request()`, aplicado por tool em `com_contexto_de_request()`
(CHATR-498), e a tool enxerga os mesmos valores que em produção. A diferença é
o `request_id`: o SDK local não expõe o id JSON-RPC, então o wrapper gera um
UUID por chamada. Em produção, e em qualquer ambiente com o `fastmcp` do
pacote, o middleware é o caminho e o wrapper não entra.
"""

from __future__ import annotations

import functools
import inspect
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import CallToolRequestParams

# Valor de `get_user_id()` fora de uma chamada de tool, ou quando a tool não
# recebeu `user_id`. Mesma convenção de `src/utils/error_interceptor.py` e do
# atributo `mcp.tool.user_id` do span.
UNKNOWN_USER_ID = "unknown"

_user_id: ContextVar[str | None] = ContextVar("request_user_id", default=None)
_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_user_id() -> str:
    """`user_id` da chamada de tool em curso, ou `"unknown"` se não houver.

    Não distingue "tool sem `user_id`" de "fora de uma chamada de tool": nos
    dois casos não há usuário a atribuir.
    """
    return _user_id.get() or UNKNOWN_USER_ID


def get_request_id() -> str | None:
    """`request_id` da chamada de tool em curso, ou `None` fora de uma."""
    return _request_id.get()


def _user_id_dos_argumentos(arguments: dict[str, Any] | None) -> str | None:
    """Extrai `user_id` dos argumentos de uma chamada de tool, com melhor esforço.

    Segue a convenção de `src/utils/error_interceptor.py` (`extract_user_id`):
    a chave `user_id` explícita, e ausência, vazio ou `None` valem "sem usuário".
    """
    if not arguments:
        return None
    valor = arguments.get("user_id")
    return str(valor) if valor else None


def _request_id_gerado() -> str:
    """`request_id` próprio, para quando não há um id de requisição MCP a usar."""
    return uuid.uuid4().hex


@contextmanager
def contexto_de_request(
    arguments: dict[str, Any] | None, request_id: str
) -> Iterator[None]:
    """Publica `user_id` (dos `arguments` da tool) e `request_id` no bloco.

    É o miolo comum ao `RequestContextMiddleware` (produção) e ao
    `com_contexto_de_request` (`IS_LOCAL`): um só lugar que seta os
    `ContextVar`s e os restaura por token no `finally`, inclusive em exceção,
    devolvendo à chamada externa o valor que ela tinha (o reset é por token,
    não por "limpar").

    Síncrono de propósito: `ContextVar.set()` não suspende, então o mesmo
    gerenciador serve a tools síncronas e a `async`, e o `await` dentro do
    bloco continua na mesma task, no mesmo contexto.
    """
    user_token = _user_id.set(_user_id_dos_argumentos(arguments))
    request_token = _request_id.set(request_id)
    try:
        yield
    finally:
        _request_id.reset(request_token)
        _user_id.reset(user_token)


def com_contexto_de_request(func: Callable[..., Any]) -> Callable[..., Any]:
    """Embrulha uma tool para que ela rode dentro de `contexto_de_request()`.

    Só para o `IS_LOCAL`, cujo `FastMCP` não tem middleware (CHATR-498). Por
    chamada, extrai `user_id` dos argumentos da tool, ligados pela assinatura
    (a tool recebe `user_id` por nome ou por posição, e o middleware o lê do
    dicionário de argumentos), gera um `request_id` (o SDK local não expõe o
    id JSON-RPC) e executa a tool no contexto.

    Preserva nome, docstring, anotações e `__wrapped__`: o SDK deriva o schema
    do `inspect.signature`, que segue `__wrapped__`, então o `tools/list` sai
    igual ao da função sem o wrapper. Tool síncrona continua síncrona e `async`
    continua `async`, porque o SDK escolhe entre `await` e chamada direta pelo
    tipo da função registrada.
    """
    assinatura = inspect.signature(func)

    def _argumentos(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            return dict(assinatura.bind_partial(*args, **kwargs).arguments)
        except TypeError:
            # Chamada que não casa com a assinatura: a própria tool levantará o
            # erro. Aqui basta não mascará-lo, e os kwargs ainda dizem o usuário.
            return kwargs

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def _tool_async(*args: Any, **kwargs: Any) -> Any:
            with contexto_de_request(_argumentos(args, kwargs), _request_id_gerado()):
                return await func(*args, **kwargs)

        return _tool_async

    @functools.wraps(func)
    def _tool_sync(*args: Any, **kwargs: Any) -> Any:
        with contexto_de_request(_argumentos(args, kwargs), _request_id_gerado()):
            return func(*args, **kwargs)

    return _tool_sync


def _request_id_do_contexto(context: MiddlewareContext[Any]) -> str:
    """`request_id` do FastMCP, ou um gerado quando ele não está disponível.

    O `request_id` do FastMCP é o id JSON-RPC da requisição MCP, que o cliente
    escolhe e que só é único dentro de uma sessão: serve para casar com a
    requisição do lado do cliente, não como chave global. Chamada direta ao
    servidor (`mcp.call_tool(...)` em processo, sem sessão) não tem
    `request_context`, e aí `Context.request_id` levanta `RuntimeError`.
    """
    fastmcp_context = getattr(context, "fastmcp_context", None)
    if fastmcp_context is not None:
        try:
            return str(fastmcp_context.request_id)
        except RuntimeError:
            pass
    return _request_id_gerado()


class RequestContextMiddleware(Middleware):
    """Publica `user_id` e `request_id` da tool call nos `ContextVar`s.

    Incondicional: diferente do `ToolCallTracingMiddleware`, que só existe com
    OTel configurado, este é sempre anexado pelo `create_app()`, e vai à frente
    do de tracing para o span já enxergar o contexto.
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, Any],
    ) -> Any:
        with contexto_de_request(
            context.message.arguments, _request_id_do_contexto(context)
        ):
            return await call_next(context)
