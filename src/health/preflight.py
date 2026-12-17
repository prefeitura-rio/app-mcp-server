"""Validações de configuração executadas ANTES da aplicação subir.

Este módulo é deliberadamente restrito a verificações determinísticas e
locais — nada aqui faz I/O de rede, com uma exceção: no modo
`GOOGLE_AUTH_MODE=adc`, `google.auth.default()` consulta o metadata server do
nó para descobrir a credencial (ver `check_google_adc`). A regra é: se uma
nova tentativa não pode consertar o problema, ele deve derrubar o processo
agora, com a lista completa de erros, em vez de virar um 500 na primeira
chamada de tool.

Falhas de conectividade (Redis fora do ar, BigQuery inacessível) não
pertencem aqui: são transitórias, e derrubar o pod por causa delas
transformaria degradação parcial em indisponibilidade total. Essas são
reportadas em `/health/detail`.

Restrição de import: este módulo NÃO pode importar `src.config.env`. O
objetivo é justamente relatar todas as variáveis faltantes de uma vez, e o
import de `src.config.env` levanta `EnvironmentError` na primeira que faltar.
Por isso lemos o ambiente via `getenv_or_action`, que não tem essa dependência.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from types import MappingProxyType
from typing import List, Mapping, Optional, Tuple

from src.config import gemini_search, google_auth
from src.utils.infisical import getenv_or_action
from src.utils.log import logger

# `src/config/env.py` carrega este arquivo no import; como o preflight roda
# antes dele, precisa enxergar as mesmas variáveis — caso contrário, quem usa
# `.env` local veria o preflight reprovar tudo. `load_dotenv` não sobrescreve
# variáveis já presentes no ambiente, então a precedência não muda.
if os.path.exists("src/config/.env"):
    import dotenv

    dotenv.load_dotenv(dotenv_path="src/config/.env")

# Variáveis sem `default` e sem `action="ignore"/"warn"` em src/config/env.py,
# ou seja, aquelas cujo import já derruba o processo — só que uma de cada vez.
# `src/tests/unit/health/test_required_env_sync.py` faz o parse de env.py e
# garante que esta lista não saia de sincronia.
REQUIRED_ENV_VARS: tuple[str, ...] = (
    "DATA_DIR",
    "DIVIDA_ATIVA_ACCESS_KEY",
    "DIVIDA_ATIVA_API_URL",
    "ERROR_INTERCEPTOR_TOKEN",
    "ERROR_INTERCEPTOR_URL",
    "GMAPS_API_TOKEN",
    "GOOGLE_MAPS_API_KEY",
    "GOOGLE_MAPS_API_URL",
    "IPTU_API_TOKEN",
    "IPTU_API_URL",
    "NOMINATIM_API_URL",
    "PROXY_URL",
    "REDIS_TTL_SECONDS",
    "REDIS_URL",
    "SGRC_AUTHORIZATION_HEADER",
    "SGRC_BODY_TOKEN",
    "SGRC_URL",
    "SHORT_API_TOKEN",
    "SHORT_API_URL",
    "TYPESENSE_PARAMETERS",
    "VALID_TOKENS",
    "WA_IPTU_PUBLIC_KEY",
    "WA_IPTU_TOKEN",
    "WA_IPTU_URL",
    "WORKFLOWS_GCS_BUCKET",
)

# Obrigatórias conforme `GOOGLE_AUTH_MODE` (INFRAVPIA-927). Em env.py elas têm
# default, então ficam fora da lista acima e do teste de sincronia. No modo
# `adc` as chaves não são exigidas nem validadas, mesmo se preenchidas.
REQUIRED_ENV_VARS_BY_AUTH_MODE: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        google_auth.MODE_KEY: (
            "GCP_SERVICE_ACCOUNT_CREDENTIALS",
            "WORKFLOWS_GCP_SERVICE_ACCOUNT",
        ),
        google_auth.MODE_ADC: ("BIGQUERY_PROJECT_ID",),
    }
)

# Arquivos lidos por src/tools/multi_step_service/workflows/poda_de_arvore.
REQUIRED_DATA_FILES: tuple[str, ...] = ("bairros.json", "logradouros.json")

# (valor bruto da credencial, veredito) — ver `check_gcp_credentials`.
_gcp_credentials_verdict: Optional[Tuple[str, Optional[str]]] = None
# Veredito de `google.auth.default()` — ver `check_google_adc`.
_google_adc_verdict: Optional[Tuple[Optional[str]]] = None


def _get(name: str) -> Optional[str]:
    """Lê uma variável de ambiente sem levantar exceção."""
    return getenv_or_action(name, action="ignore")


def get_google_auth_mode() -> Optional[str]:
    """`GOOGLE_AUTH_MODE` já normalizado, ou `None` se o valor for inválido.

    Inválido é reportado por `check_google_auth_mode`; quem chama aqui só
    precisa saber se há um modo para seguir.
    """
    try:
        return google_auth.parse_google_auth_mode(_get(google_auth.ENV_NAME))
    except google_auth.GoogleAuthModeError:
        return None


def check_google_auth_mode() -> Optional[str]:
    """Valida `GOOGLE_AUTH_MODE` com o mesmo parser do `src.config.env`."""
    try:
        google_auth.parse_google_auth_mode(_get(google_auth.ENV_NAME))
    except google_auth.GoogleAuthModeError as exc:
        return str(exc)
    return None


def check_required_env() -> List[str]:
    """Retorna TODAS as variáveis obrigatórias ausentes ou vazias.

    Diferente do import de `src.config.env`, que aborta na primeira, aqui a
    lista é completa: o operador descobre tudo em um deploy, não em N.
    As que dependem de `GOOGLE_AUTH_MODE` entram conforme o modo; com modo
    inválido, só a lista fixa (o erro do modo sai de `check_google_auth_mode`).
    """
    required = REQUIRED_ENV_VARS + REQUIRED_ENV_VARS_BY_AUTH_MODE.get(
        get_google_auth_mode(), ()
    )
    missing = [name for name in required if not (_get(name) or "").strip()]
    return [
        f"Variável de ambiente obrigatória ausente ou vazia: {name}" for name in missing
    ]


def check_gcp_credentials() -> Optional[str]:
    """Valida que `GCP_SERVICE_ACCOUNT_CREDENTIALS` produz credenciais válidas.

    Reproduz exatamente o que `src.utils.bigquery.get_gcp_credentials()` faz
    (base64 → JSON → `from_service_account_info`), mas no boot. Sem essa
    verificação, uma credencial malformada só se manifesta na primeira
    chamada de BigQuery. Nenhuma chamada de rede é feita.

    O veredito é memoizado pelo valor da credencial: o parse da chave RSA
    custa ~40ms de CPU, e o health check em runtime chama esta função de
    dentro do event loop. Como mesma entrada dá mesmo veredito, e a rotação
    de credencial pelo Infisical reinicia o pod, o cache nunca fica obsoleto.
    """
    global _gcp_credentials_verdict

    if get_google_auth_mode() != google_auth.MODE_KEY:
        return None  # no modo `adc` a chave é ignorada; modo inválido já reportado

    raw = _get("GCP_SERVICE_ACCOUNT_CREDENTIALS")
    if not raw:
        return None  # já reportado por check_required_env

    if _gcp_credentials_verdict is not None and _gcp_credentials_verdict[0] == raw:
        return _gcp_credentials_verdict[1]

    verdict = _validate_gcp_credentials(raw)
    _gcp_credentials_verdict = (raw, verdict)
    return verdict


def reset_gcp_credentials_cache() -> None:
    """Descarta os vereditos memoizados (usado nos testes)."""
    global _gcp_credentials_verdict, _google_adc_verdict
    _gcp_credentials_verdict = None
    _google_adc_verdict = None


def check_google_adc() -> Optional[str]:
    """No modo `adc`, valida que `google.auth.default()` encontra credencial.

    É o par de `check_gcp_credentials` para o Workload Identity: sem
    credencial descobrível, toda chamada ao BigQuery e ao GCS falharia, e isso
    não se conserta sozinho. Mesma severidade do caso da chave inválida.

    A descoberta não busca token: confirma que há credencial (no GKE, o
    metadata server do nó), não que o vínculo da KSA com a service account
    do GCP dá permissão. Isso fica com o check `bigquery` do `/health/detail`.

    O veredito é memoizado: a descoberta pode ir ao metadata server, e o
    health check em runtime chama esta função. O ambiente não muda com o pod
    de pé, então o veredito do boot vale para a vida do processo.
    """
    global _google_adc_verdict

    if get_google_auth_mode() != google_auth.MODE_ADC:
        return None

    if _google_adc_verdict is not None:
        return _google_adc_verdict[0]

    verdict = _validate_google_adc()
    _google_adc_verdict = (verdict,)
    return verdict


def _validate_google_adc() -> Optional[str]:
    # Import tardio: mantém o preflight barato no modo `key`.
    import google.auth

    try:
        google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    except Exception as exc:
        # Só a classe: a mensagem do google-auth pode citar caminhos de
        # arquivo de credencial, e o token nunca chega a existir aqui.
        return (
            "GOOGLE_AUTH_MODE=adc, mas google.auth.default() não encontrou "
            f"credenciais ({type(exc).__name__})"
        )
    return None


def _validate_gcp_credentials(raw: str) -> Optional[str]:
    # `binascii.Error` e `json.JSONDecodeError` derivam de `ValueError`.
    try:
        decoded = base64.b64decode(raw, validate=True)
    except ValueError:
        return "GCP_SERVICE_ACCOUNT_CREDENTIALS não é base64 válido"

    try:
        info = json.loads(decoded)
    except ValueError:
        return "GCP_SERVICE_ACCOUNT_CREDENTIALS não contém JSON válido após decodificar base64"

    if not isinstance(info, dict):
        return "GCP_SERVICE_ACCOUNT_CREDENTIALS deve conter um objeto JSON de service account"

    # Import tardio: mantém o preflight barato quando a validação nem roda.
    from google.oauth2 import service_account

    try:
        service_account.Credentials.from_service_account_info(info)
    except Exception as exc:
        # A mensagem do google-auth cita apenas nomes de campos ausentes,
        # nunca o valor da chave privada.
        return f"GCP_SERVICE_ACCOUNT_CREDENTIALS não é uma service account utilizável: {exc}"

    return None


def check_valid_tokens() -> Optional[str]:
    """Garante que sobra pelo menos um token estático utilizável.

    `"".split(",")` devolve `[""]`, então uma variável vazia — ou com uma
    entrada vazia, como em `"a,,b"` — introduziria um token vazio no set do
    `HybridTokenVerifier`. Sem token válido, 100% das requisições retornam 401.
    """
    raw = _get("VALID_TOKENS")
    if not raw:
        return None  # já reportado por check_required_env

    tokens = [token.strip() for token in raw.split(",")]
    if any(not token for token in tokens):
        return "VALID_TOKENS contém entrada vazia (vírgulas consecutivas ou no final)"
    return None


def check_data_files() -> List[str]:
    """Verifica que os arquivos geográficos existem e são legíveis."""
    raw_dir = _get("DATA_DIR")
    if not raw_dir:
        return []  # já reportado por check_required_env

    data_dir = Path(raw_dir)
    if not data_dir.is_dir():
        return [f"DATA_DIR não é um diretório acessível: {data_dir}"]

    errors = []
    for filename in REQUIRED_DATA_FILES:
        path = data_dir / filename
        if not path.is_file():
            errors.append(f"Arquivo de dados obrigatório ausente: {path}")
        elif not os.access(path, os.R_OK):
            errors.append(f"Arquivo de dados sem permissão de leitura: {path}")
    return errors


def check_redis_url() -> Optional[str]:
    """Valida que `REDIS_URL` é parseável — sem abrir conexão.

    O parse é determinístico (erro de configuração); a conectividade é
    transitória e fica a cargo do check de runtime.
    """
    raw = _get("REDIS_URL")
    if not raw:
        return None  # já reportado por check_required_env

    try:
        import redis.asyncio as redis
    except ImportError:
        return "Biblioteca 'redis' não instalada"

    try:
        redis.Redis.from_url(raw)
    except Exception as exc:
        # Não interpolamos `exc` nem a URL: mensagens de erro de parse
        # costumam ecoar a URL inteira, senha inclusive.
        return f"REDIS_URL malformada ({type(exc).__name__})"
    return None


def check_gemini_search_config() -> List[str]:
    """Valida `GEMINI_SEARCH_MODELS` com o mesmo parser do `src.config.env`.

    Ausente ou vazia é válida (vale a configuração do código). Preenchida e
    inválida, cada problema vira um erro: o import de `src.config.env` também
    falharia, mas só depois de reportar as variáveis obrigatórias.
    """
    try:
        gemini_search.parse_search_config(_get(gemini_search.ENV_NAME))
    except gemini_search.SearchConfigError as exc:
        return exc.errors
    return []


def collect_preflight_errors() -> List[str]:
    """Roda todas as validações e devolve a lista consolidada de erros."""
    errors: List[str] = []
    errors.extend(check_required_env())
    errors.extend(check_data_files())
    errors.extend(check_gemini_search_config())
    for check in (
        check_google_auth_mode,
        check_gcp_credentials,
        check_google_adc,
        check_valid_tokens,
        check_redis_url,
    ):
        error = check()
        if error:
            errors.append(error)
    return errors


def run_startup_preflight() -> None:
    """Executa o preflight e aborta o processo se houver erro de configuração.

    Chamado por `src/main.py` antes de importar `src.app`. Sair com código 1
    é o comportamento desejado sob Argo Rollouts: o pod novo não sobe, o
    rollout é abortado e a versão estável continua servindo.
    """
    errors = collect_preflight_errors()
    if not errors:
        logger.info("Preflight de configuração OK.")
        return

    formatted = "\n".join(f"  - {error}" for error in errors)
    logger.error(
        f"Preflight de configuração falhou com {len(errors)} erro(s). "
        f"A aplicação NÃO será iniciada:\n{formatted}"
    )
    sys.exit(1)
