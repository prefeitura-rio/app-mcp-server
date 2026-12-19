"""
Ponto de entrada principal para o servidor FastMCP do Rio de Janeiro.
"""

import sys
from pathlib import Path

# Adiciona o diretório raiz do projeto ao Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

# Antes de qualquer outra coisa: instala a barreira de redação de PII do
# CHATR-167. `src.utils.log` configura o `logger` global do loguru, então a
# primeira linha logada no processo -- inclusive as do preflight -- já sai
# redigida.
import src.utils.log  # noqa: F401,E402

from src.health.preflight import run_startup_preflight

# Precisa rodar ANTES de `src.app`, que importa `src.config.env`: ele também
# recusa variável faltante, mas com um traceback e sem as demais verificações. O
# preflight reporta tudo de uma vez e só então deixa (ou não) a aplicação subir.
run_startup_preflight()

from src.app import mcp  # noqa: E402
from src.config import env  # noqa: E402
from src.observability.tracing import is_tracing_enabled  # noqa: E402

if __name__ == "__main__":
    if env.IS_LOCAL:
        mcp.run()
    else:
        from starlette.middleware import Middleware as StarletteMiddleware

        from src.middleware.encerramento import AguardarReportsNoEncerramento
        from src.middleware.http_guard import (
            DELEGATED_PATH,
            RequireAuthenticatedByDefault,
        )

        # `create_app()` (importado acima via `src.app`) já chamou
        # `setup_tracing()`; aqui apenas verificamos se ficou habilitado
        # para decidir se instrumenta a camada ASGI/HTTP. Vem primeiro para
        # que o 401 do guard abaixo também gere span.
        http_middleware = []
        if is_tracing_enabled():
            from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

            http_middleware.append(StarletteMiddleware(OpenTelemetryMiddleware))

        # Nega por padrão nas rotas HTTP próprias: uma `custom_route` sem
        # `@require_authenticated` não nasce pública. Fica dentro do
        # `AuthenticationMiddleware` do FastMCP, que já populou o usuário.
        http_middleware.append(StarletteMiddleware(RequireAuthenticatedByDefault))

        # No SIGTERM, espera os reports ao interceptor que ainda estão em
        # andamento, em background (CHATR-495). Só age no `lifespan`.
        http_middleware.append(StarletteMiddleware(AguardarReportsNoEncerramento))

        mcp.run(
            transport="streamable-http",
            host="0.0.0.0",
            port=80,
            path=DELEGATED_PATH,
            middleware=http_middleware,
            stateless_http=env.MCP_STATELESS_HTTP,
            # Espera pelas requisições em andamento no SIGTERM (CHATR-493). O
            # fastmcp fixa 2s se ninguém disser nada; o valor vem do ambiente
            # para acompanhar o orçamento de encerramento do manifesto.
            uvicorn_config={"timeout_graceful_shutdown": env.SHUTDOWN_GRACE_SECONDS},
        )
