"""Espera os reports ao interceptor no encerramento do processo (CHATR-495).

O POST ao interceptor roda em background, fora da requisição. No SIGTERM a
uvicorn espera as requisições em andamento, mas não as tasks soltas: sem esta
espera, o report de uma falha dos últimos segundos se perderia.

O gancho é o `lifespan.shutdown` da ASGI, que a uvicorn manda depois de drenar
as conexões, com a loop ainda de pé. O `finally` do lifespan do FastMCP não
serve: não roda no SIGTERM (ver `src/app.py`).
"""

from typing import Any, Awaitable, Callable, MutableMapping

from src.utils.error_interceptor import aguardar_no_encerramento

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class AguardarReportsNoEncerramento:
    """Middleware ASGI: antes de repassar o `lifespan.shutdown`, espera os
    POSTs ao interceptor em andamento (até `PRAZO_NO_ENCERRAMENTO`)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            await self.app(scope, receive, send)
            return

        async def receive_aguardando() -> Message:
            message = await receive()
            if message.get("type") == "lifespan.shutdown":
                await aguardar_no_encerramento()
            return message

        await self.app(scope, receive_aguardando, send)
