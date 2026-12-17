"""Contexto de request: `user_id` e `request_id` por `ContextVar` (CHATR-148).

O `user_id` é argumento de entrada da tool (`get_user_memory(user_id, ...)`),
vindo do cliente MCP, e não da autenticação. A fronteira da tool é, portanto,
onde ele chega, e o `RequestContextMiddleware` é quem o publica daí para baixo:
quem está abaixo da fronteira (log, span, código que apenas o repassava) lê
`get_user_id()` em vez de recebê-lo por parâmetro, camada por camada.

Duas propriedades importam:

- **Escopo de request.** O middleware seta os `ContextVar`s com `set()` e
  restaura o valor anterior com o token no `finally`, inclusive em exceção, e
  cada chamada de tool roda na própria task, então o contexto não vaza de uma
  chamada para outra.
- **Atravessa o executor.** `ContextVar` acompanha o `await`, mas não o
  `loop.run_in_executor`; `src.utils.executor.run_in_executor_with_context`
  copia o contexto para a thread.

LGPD: `user_id` é telefone do cidadão. Este módulo nunca o loga nem o põe em
mensagem de erro; quem o lê decide onde ele pode ir (o span `mcp.tool_call` o
leva, as métricas não).

Execução local (`IS_LOCAL=true`): o `FastMCP` de `mcp.server.fastmcp` não tem
middleware (o construtor não aceita `middleware=`), então o `create_app()` não
o anexa e os `ContextVar`s ficam sem valor nessa execução: `get_user_id()` devolve
`"unknown"` e `get_request_id()`, `None`. Em produção, e em qualquer ambiente com o
`fastmcp` do pacote, o middleware é sempre anexado.
"""

from __future__ import annotations

import uuid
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
    return uuid.uuid4().hex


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
        user_id = _user_id_dos_argumentos(context.message.arguments)
        request_id = _request_id_do_contexto(context)

        user_token = _user_id.set(user_id)
        request_token = _request_id.set(request_id)
        try:
            return await call_next(context)
        finally:
            _request_id.reset(request_token)
            _user_id.reset(user_token)
