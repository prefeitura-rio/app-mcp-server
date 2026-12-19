"""Compatibilidade: reexporta os contextos de `src/config/` (CHATR-154).

A declaração de cada variável, com tipo, default e motivo, está no módulo do
contexto. Código novo usa `settings.<contexto>.<VARIAVEL>`; este arquivo sai no
CHATR-162, quando ninguém mais o importar.
"""

from src.config import settings
from src.config.base import validate_all
from src.config.google_auth import ENV_NAME as GOOGLE_AUTH_MODE_ENV_NAME
from src.config.google_auth import parse_google_auth_mode
from src.config.loader import load_dotenv
from src.utils.infisical import getenv_or_action

load_dotenv()

# Modo inválido continua levantando o erro próprio, `GoogleAuthModeError`.
parse_google_auth_mode(getenv_or_action(GOOGLE_AUTH_MODE_ENV_NAME, action="ignore"))

# Trava de quem não passa pelo preflight (o `bq_dlq_replay`, por exemplo).
_problemas = validate_all()
if _problemas:
    raise EnvironmentError(
        f"Configuração inválida ({len(_problemas)} erro(s)):\n"
        + "\n".join(f"  - {p.variavel or p.contexto}: {p.mensagem}" for p in _problemas)
    )

ENVIRONMENT = settings.runtime.ENVIRONMENT
IS_LOCAL = settings.runtime.IS_LOCAL
MCP_STATELESS_HTTP = settings.runtime.MCP_STATELESS_HTTP
EXCLUDED_TOOLS = settings.runtime.EXCLUDED_TOOLS
DATA_DIR = settings.runtime.DATA_DIR
SHUTDOWN_GRACE_SECONDS = settings.runtime.SHUTDOWN_GRACE_SECONDS

VALID_TOKENS = settings.auth.VALID_TOKENS
KEYCLOAK_JWKS_URI = settings.auth.KEYCLOAK_JWKS_URI
KEYCLOAK_ISSUER = settings.auth.KEYCLOAK_ISSUER
KEYCLOAK_TRUSTED_CLIENTS = settings.auth.KEYCLOAK_TRUSTED_CLIENTS

GOOGLE_AUTH_MODE = settings.gcp.GOOGLE_AUTH_MODE
GCP_SERVICE_ACCOUNT_CREDENTIALS = settings.gcp.GCP_SERVICE_ACCOUNT_CREDENTIALS
WORKFLOWS_GCP_SERVICE_ACCOUNT = settings.gcp.WORKFLOWS_GCP_SERVICE_ACCOUNT
BIGQUERY_PROJECT_ID = settings.gcp.BIGQUERY_PROJECT_ID
WORKFLOWS_GCS_BUCKET = settings.gcp.WORKFLOWS_GCS_BUCKET

BIGQUERY_LOGS_PROJECT_ID = settings.bigquery.BIGQUERY_LOGS_PROJECT_ID
BIGQUERY_LOGS_DATASET_ID = settings.bigquery.BIGQUERY_LOGS_DATASET_ID
GOOGLE_BIGQUERY_PAGE_SIZE = settings.bigquery.GOOGLE_BIGQUERY_PAGE_SIZE
BIGQUERY_CACHE_TTL_SECONDS = settings.bigquery.BIGQUERY_CACHE_TTL_SECONDS
REDIS_CACHE_TIMEOUT_SECONDS = settings.bigquery.REDIS_CACHE_TIMEOUT_SECONDS
REDIS_DLQ_TIMEOUT_SECONDS = settings.bigquery.REDIS_DLQ_TIMEOUT_SECONDS
BIGQUERY_TIMEOUT_SECONDS = settings.bigquery.BIGQUERY_TIMEOUT_SECONDS
BIGQUERY_READ_MAX_WORKERS = settings.bigquery.BIGQUERY_READ_MAX_WORKERS
BIGQUERY_BATCH_SIZE = settings.bigquery.BIGQUERY_BATCH_SIZE
BIGQUERY_FLUSH_INTERVAL_SECONDS = settings.bigquery.BIGQUERY_FLUSH_INTERVAL_SECONDS
BIGQUERY_BATCH_MAX_BUFFERED_ROWS = settings.bigquery.BIGQUERY_BATCH_MAX_BUFFERED_ROWS
BIGQUERY_WRITE_MAX_WORKERS = settings.bigquery.BIGQUERY_WRITE_MAX_WORKERS
BIGQUERY_WRITE_TIMEOUT_SECONDS = settings.bigquery.BIGQUERY_WRITE_TIMEOUT_SECONDS
BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS = settings.bigquery.BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS
BIGQUERY_SHUTDOWN_DRAIN_SECONDS = settings.bigquery.BIGQUERY_SHUTDOWN_DRAIN_SECONDS
BIGQUERY_DLQ_MAX_ITEMS = settings.bigquery.BIGQUERY_DLQ_MAX_ITEMS
BIGQUERY_DLQ_TTL_SECONDS = settings.bigquery.BIGQUERY_DLQ_TTL_SECONDS
BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS = (
    settings.bigquery.BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS
)
BIGQUERY_DLQ_DRAIN_BATCH = settings.bigquery.BIGQUERY_DLQ_DRAIN_BATCH
BIGQUERY_DLQ_DRAIN_ENABLED = settings.bigquery.BIGQUERY_DLQ_DRAIN_ENABLED
COR_ALERT_WRITE_DEADLINE_SECONDS = settings.bigquery.COR_ALERT_WRITE_DEADLINE_SECONDS

REDIS_URL = settings.redis.REDIS_URL
REDIS_TTL_SECONDS = settings.redis.REDIS_TTL_SECONDS

GEMINI_API_KEY = settings.gemini.GEMINI_API_KEY
GEMINI_SEARCH_CONFIG = settings.gemini.GEMINI_SEARCH_MODELS
GEMINI_SEARCH_RETRY_BASE_SECONDS = settings.gemini.GEMINI_SEARCH_RETRY_BASE_SECONDS
GEMINI_SEARCH_RETRY_MAX_BACKOFF_SECONDS = (
    settings.gemini.GEMINI_SEARCH_RETRY_MAX_BACKOFF_SECONDS
)

TYPESENSE_ACTIVE = settings.search.TYPESENSE_ACTIVE
TYPESENSE_PARAMETERS = settings.search.TYPESENSE_PARAMETERS
TYPESENSE_HUB_SEARCH_URL = settings.search.TYPESENSE_HUB_SEARCH_URL

GOOGLE_MAPS_API_URL = settings.geo.GOOGLE_MAPS_API_URL
GOOGLE_MAPS_API_KEY = settings.geo.GOOGLE_MAPS_API_KEY
NOMINATIM_API_URL = settings.geo.NOMINATIM_API_URL
GMAPS_API_TOKEN = settings.geo.GMAPS_API_TOKEN

RMI_API_URL = settings.rmi.RMI_API_URL
RMI_OAUTH_ISSUER = settings.rmi.RMI_OAUTH_ISSUER
RMI_OAUTH_CLIENT_ID = settings.rmi.RMI_OAUTH_CLIENT_ID
RMI_OAUTH_CLIENT_SECRET = settings.rmi.RMI_OAUTH_CLIENT_SECRET
RMI_OAUTH_SCOPES = settings.rmi.RMI_OAUTH_SCOPES

CHATBOT_INTEGRATIONS_URL = settings.pgm.CHATBOT_INTEGRATIONS_URL
CHATBOT_INTEGRATIONS_KEY = settings.pgm.CHATBOT_INTEGRATIONS_KEY
CHATBOT_PGM_API_URL = settings.pgm.CHATBOT_PGM_API_URL
CHATBOT_PGM_ACCESS_KEY = settings.pgm.CHATBOT_PGM_ACCESS_KEY
PGM_TOTAL_BUDGET_SECONDS = settings.pgm.PGM_TOTAL_BUDGET_SECONDS
PGM_TOKEN_TIMEOUT_SECONDS = settings.pgm.PGM_TOKEN_TIMEOUT_SECONDS

SGRC_URL = settings.sgrc.SGRC_URL
SGRC_AUTHORIZATION_HEADER = settings.sgrc.SGRC_AUTHORIZATION_HEADER
SGRC_BODY_TOKEN = settings.sgrc.SGRC_BODY_TOKEN

OTEL_SERVICE_NAME = settings.observability.OTEL_SERVICE_NAME
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = (
    settings.observability.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT
)
OTEL_EXPORTER_OTLP_TRACES_HEADERS = (
    settings.observability.OTEL_EXPORTER_OTLP_TRACES_HEADERS
)
K8S_POD_NAME = settings.observability.K8S_POD_NAME
ERROR_INTERCEPTOR_URL = settings.observability.ERROR_INTERCEPTOR_URL
ERROR_INTERCEPTOR_TOKEN = settings.observability.ERROR_INTERCEPTOR_TOKEN

SHORT_API_URL = settings.short_url.SHORT_API_URL
SHORT_API_TOKEN = settings.short_url.SHORT_API_TOKEN

IPTU_API_URL = settings.iptu.IPTU_API_URL
IPTU_API_TOKEN = settings.iptu.IPTU_API_TOKEN
WA_IPTU_URL = settings.iptu.WA_IPTU_URL
WA_IPTU_TOKEN = settings.iptu.WA_IPTU_TOKEN
WA_IPTU_PUBLIC_KEY = settings.iptu.WA_IPTU_PUBLIC_KEY
DIVIDA_ATIVA_API_URL = settings.iptu.DIVIDA_ATIVA_API_URL
DIVIDA_ATIVA_ACCESS_KEY = settings.iptu.DIVIDA_ATIVA_ACCESS_KEY
PROXY_URL = settings.iptu.PROXY_URL

PODA_SERVICE_ID = settings.poda.PODA_SERVICE_ID

EQUIPMENTS_VALID_THEMES = settings.equipments.EQUIPMENTS_VALID_THEMES

# Sem contexto próprio: ninguém lê estas, e falta confirmar se há plano de uso
# (CHATR-155).
# Gov.br / Identidade Carioca OAuth2 + PKCE Configuration
# Used for citizen authentication flow via WhatsApp
GOVBR_CLIENT_ID = getenv_or_action("GOVBR_CLIENT_ID", action="ignore")
GOVBR_CLIENT_SECRET = getenv_or_action("GOVBR_CLIENT_SECRET", action="ignore")
GOVBR_REDIRECT_URI = getenv_or_action("GOVBR_REDIRECT_URI", action="ignore")
GOVBR_AUTH_URL = getenv_or_action(
    "GOVBR_AUTH_URL",
    default="https://identidade.prefeitura.rio/auth",
    action="ignore",
)
GOVBR_TOKEN_URL = getenv_or_action(
    "GOVBR_TOKEN_URL",
    default="https://identidade.prefeitura.rio/token",
    action="ignore",
)
GOVBR_SCOPE = getenv_or_action(
    "GOVBR_SCOPE", default="openid profile email cpf", action="ignore"
)
# TTL for auth state in Redis (seconds) - default 5 minutes
GOVBR_AUTH_STATE_TTL = int(
    getenv_or_action("GOVBR_AUTH_STATE_TTL", default="300", action="ignore")
)
