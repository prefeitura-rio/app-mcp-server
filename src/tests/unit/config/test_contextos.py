"""Os contextos de `src/config/` e o shim `env.py` (CHATR-158)."""

import importlib.util
import re
from pathlib import Path

import pytest
from loguru import logger
from pydantic import ValidationError

from src.config import base, settings
from src.config.gemini_search import DEFAULT_CONFIG

CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"

# Opcionais e o default de cada uma. As obrigatórias são conferidas contra o
# preflight em `test_required_env_sync.py`.
DEFAULTS = {
    "auth": {
        "KEYCLOAK_JWKS_URI": None,
        "KEYCLOAK_ISSUER": None,
        "KEYCLOAK_TRUSTED_CLIENTS": frozenset(),
    },
    "bigquery": {
        "BIGQUERY_LOGS_PROJECT_ID": "rj-iplanrio",
        "BIGQUERY_LOGS_DATASET_ID": "brutos_eai_logs",
        "GOOGLE_BIGQUERY_PAGE_SIZE": 100,
        "BIGQUERY_CACHE_TTL_SECONDS": 3600,
        "REDIS_CACHE_TIMEOUT_SECONDS": 2.0,
        "REDIS_DLQ_TIMEOUT_SECONDS": 5.0,
        "BIGQUERY_TIMEOUT_SECONDS": 10.0,
        "BIGQUERY_READ_MAX_WORKERS": 8,
        "BIGQUERY_BATCH_SIZE": 50,
        "BIGQUERY_FLUSH_INTERVAL_SECONDS": 30.0,
        "BIGQUERY_BATCH_MAX_BUFFERED_ROWS": 10000,
        "BIGQUERY_WRITE_MAX_WORKERS": 4,
        "BIGQUERY_WRITE_TIMEOUT_SECONDS": 10.0,
        "BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS": 5.0,
        "BIGQUERY_SHUTDOWN_DRAIN_SECONDS": 3.0,
        "BIGQUERY_DLQ_MAX_ITEMS": 1000,
        "BIGQUERY_DLQ_TTL_SECONDS": 604800,
        "BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS": 300.0,
        "BIGQUERY_DLQ_DRAIN_BATCH": 100,
        "BIGQUERY_DLQ_DRAIN_ENABLED": True,
        "COR_ALERT_WRITE_DEADLINE_SECONDS": 8.0,
    },
    "equipments": {
        "EQUIPMENTS_VALID_THEMES": (
            "cultura,saude,educacao,geral,assistencia_social,incidentes_hidricos"
        ),
    },
    "gcp": {
        "GOOGLE_AUTH_MODE": "key",
        "GCP_SERVICE_ACCOUNT_CREDENTIALS": "",
        "WORKFLOWS_GCP_SERVICE_ACCOUNT": "",
        "BIGQUERY_PROJECT_ID": "",
    },
    "gemini": {
        "GEMINI_API_KEY": None,
        "GEMINI_SEARCH_MODELS": DEFAULT_CONFIG,
        "GEMINI_SEARCH_RETRY_BASE_SECONDS": 2.0,
        "GEMINI_SEARCH_RETRY_MAX_BACKOFF_SECONDS": 16.0,
    },
    "geo": {},
    "health": {
        "HEALTH_CHECK_TIMEOUT_S": 2.0,
        "HEALTH_GLOBAL_TIMEOUT_S": 3.0,
        "HEALTH_CACHE_TTL_S": 10.0,
        "READINESS_REDIS_TIMEOUT_S": 2.0,
        "EXTERNAL_TABLES_PROBE_INTERVAL_S": 300.0,
    },
    "iptu": {"IPTU_USE_FAKE_API": False},
    "observability": {
        "OTEL_SERVICE_NAME": "app-mcp-server",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": None,
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS": None,
        "K8S_POD_NAME": "",
    },
    "pgm": {
        "CHATBOT_INTEGRATIONS_URL": None,
        "CHATBOT_INTEGRATIONS_KEY": None,
        "CHATBOT_PGM_API_URL": None,
        "CHATBOT_PGM_ACCESS_KEY": None,
        "PGM_TOTAL_BUDGET_SECONDS": 50.0,
        "PGM_TOKEN_TIMEOUT_SECONDS": 15.0,
    },
    "poda": {"PODA_SERVICE_ID": None},
    "redis": {},
    "rmi": {
        "RMI_API_URL": None,
        "RMI_OAUTH_ISSUER": None,
        "RMI_OAUTH_CLIENT_ID": None,
        "RMI_OAUTH_CLIENT_SECRET": None,
        "RMI_OAUTH_SCOPES": "profile email",
    },
    "rock_in_rio": {
        "ROCK_IN_RIO_MAX_IDADE_S": 3600.0,
        "ROCK_IN_RIO_REFRESH_INTERVAL_S": 900.0,
    },
    "runtime": {
        "ENVIRONMENT": "staging",
        "IS_LOCAL": False,
        "EXCLUDED_TOOLS": frozenset(),
        "SHUTDOWN_GRACE_SECONDS": 2.0,
        "DEBUG": False,
        "LOG_LEVEL": "INFO",
    },
    "search": {"TYPESENSE_ACTIVE": "false", "TYPESENSE_HUB_SEARCH_URL": None},
    "sgrc": {},
    "short_url": {},
}

# Declaradas num contexto, mas ainda lidas direto por quem consome (CHATR-160 e
# CHATR-161): nunca passaram pelo `env.py`.
FORA_DO_SHIM = {
    "DEBUG",
    "LOG_LEVEL",
    "IPTU_USE_FAKE_API",
    *DEFAULTS["health"],
    *DEFAULTS["rock_in_rio"],
}


def _contextos() -> dict:
    base._importar_contextos()
    return dict(base._registro)


def _importar_env():
    spec = importlib.util.spec_from_file_location("env_chatr158", CONFIG_DIR / "env.py")
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture
def so_as_obrigatorias(monkeypatch, tmp_path):
    """Só as obrigatórias no ambiente, com valor sintético e sem `.env` local."""
    monkeypatch.chdir(tmp_path)
    for classe in _contextos().values():
        for nome, campo in classe.model_fields.items():
            if campo.is_required():
                monkeypatch.setenv(nome, "1")
            else:
                monkeypatch.delenv(nome, raising=False)
    monkeypatch.setenv("GCP_SERVICE_ACCOUNT_CREDENTIALS", "chave")
    monkeypatch.setenv("WORKFLOWS_GCP_SERVICE_ACCOUNT", "chave")


def _mensagens_de_log(acao) -> str:
    linhas = []
    destino = logger.add(linhas.append, level="INFO")
    try:
        acao()
    finally:
        logger.remove(destino)
    return "".join(linhas)


def test_todo_modulo_de_contexto_esta_listado():
    """Módulo fora da lista some da fachada e do `validate_all()`."""
    com_contexto = {
        "src.config." + ".".join(p.relative_to(CONFIG_DIR).with_suffix("").parts)
        for p in CONFIG_DIR.rglob("*.py")
        if re.search(r"^class \w+\(BaseConfig,", p.read_text(encoding="utf-8"), re.M)
    }

    assert com_contexto == set(base.MODULOS_DE_CONTEXTO)


def test_cada_variavel_mora_em_um_contexto_so():
    nomes = [n for classe in _contextos().values() for n in classe.model_fields]

    assert sorted(nomes) == sorted(set(nomes))


def test_defaults():
    declarados = {
        contexto: {
            nome: campo.default
            for nome, campo in classe.model_fields.items()
            if not campo.is_required() and campo.default_factory is None
        }
        for contexto, classe in _contextos().items()
    }

    assert declarados == DEFAULTS


def test_shim_reexporta_todos_os_contextos(so_as_obrigatorias):
    env = _importar_env()

    for contexto, classe in _contextos().items():
        config = getattr(settings, contexto)
        for nome in classe.model_fields:
            if nome in FORA_DO_SHIM:
                assert not hasattr(env, nome)
            elif nome == "GEMINI_SEARCH_MODELS":
                assert env.GEMINI_SEARCH_CONFIG is config.GEMINI_SEARCH_MODELS
            else:
                assert getattr(env, nome) == getattr(config, nome), nome


def test_shim_reporta_todas_as_faltantes_de_uma_vez(so_as_obrigatorias, monkeypatch):
    for nome in ("REDIS_URL", "SGRC_URL", "WORKFLOWS_GCS_BUCKET"):
        monkeypatch.delenv(nome)
    monkeypatch.delenv("GCP_SERVICE_ACCOUNT_CREDENTIALS")

    with pytest.raises(EnvironmentError) as erro:
        _importar_env()

    for nome in (
        "REDIS_URL",
        "SGRC_URL",
        "WORKFLOWS_GCS_BUCKET",
        "GCP_SERVICE_ACCOUNT_CREDENTIALS",
    ):
        assert nome in str(erro.value)


@pytest.mark.parametrize(
    ("valor", "esperado"), [("true", True), ("True", False), ("1", False), ("", False)]
)
def test_is_local_so_liga_com_true_exato(
    so_as_obrigatorias, monkeypatch, valor, esperado
):
    monkeypatch.setenv("IS_LOCAL", valor)

    assert settings.runtime.IS_LOCAL is esperado


@pytest.mark.parametrize(
    ("is_local", "stateless", "esperado"),
    [
        (None, None, True),
        ("true", None, False),
        ("true", " Yes ", True),
        (None, "off", False),
        (None, "lixo", False),
    ],
)
def test_stateless_acompanha_is_local_sem_valor_proprio(
    so_as_obrigatorias, monkeypatch, is_local, stateless, esperado
):
    for nome, valor in (("IS_LOCAL", is_local), ("MCP_STATELESS_HTTP", stateless)):
        if valor is not None:
            monkeypatch.setenv(nome, valor)

    assert settings.runtime.MCP_STATELESS_HTTP is esperado


def test_listas_separadas_por_virgula(so_as_obrigatorias, monkeypatch):
    monkeypatch.setenv("EXCLUDED_TOOLS", " a, b,,a ")
    monkeypatch.setenv("KEYCLOAK_TRUSTED_CLIENTS", "cliente-x")

    assert settings.runtime.EXCLUDED_TOOLS == frozenset({"a", "b"})
    assert settings.auth.KEYCLOAK_TRUSTED_CLIENTS == frozenset({"cliente-x"})


@pytest.mark.parametrize(
    ("modo", "faltantes"),
    [
        (
            "key",
            {"GCP_SERVICE_ACCOUNT_CREDENTIALS", "WORKFLOWS_GCP_SERVICE_ACCOUNT"},
        ),
        ("adc", {"BIGQUERY_PROJECT_ID"}),
        ("errado", {"GOOGLE_AUTH_MODE"}),
    ],
)
def test_obrigatorias_do_gcp_dependem_do_modo(
    so_as_obrigatorias, monkeypatch, modo, faltantes
):
    """Saem junto com a obrigatória fixa, e com o nome da variável."""
    monkeypatch.setenv("GOOGLE_AUTH_MODE", modo)
    monkeypatch.delenv("GCP_SERVICE_ACCOUNT_CREDENTIALS")
    monkeypatch.delenv("WORKFLOWS_GCP_SERVICE_ACCOUNT")
    monkeypatch.delenv("WORKFLOWS_GCS_BUCKET")

    problemas = [p.variavel for p in base.validate_all() if p.contexto == "gcp"]

    assert sorted(problemas) == sorted(faltantes | {"WORKFLOWS_GCS_BUCKET"})


def test_adc_avisa_que_as_chaves_sao_ignoradas(so_as_obrigatorias, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "adc")
    monkeypatch.setenv("BIGQUERY_PROJECT_ID", " projeto ")

    log = _mensagens_de_log(lambda: settings.gcp)

    assert settings.gcp.BIGQUERY_PROJECT_ID == "projeto"
    assert "mas são ignoradas" in log


def test_modelos_da_busca_vem_da_variavel(so_as_obrigatorias, monkeypatch):
    monkeypatch.setenv("GEMINI_SEARCH_MODELS", '[{"model": "gemini-2.5-flash"}]')
    monkeypatch.setenv("GEMINI_SEARCH_THINKING_LEVEL", "LOW")

    log = _mensagens_de_log(lambda: settings.gemini)

    (modelo,) = settings.gemini.GEMINI_SEARCH_MODELS.models
    assert modelo.model == "gemini-2.5-flash"
    assert "origem: env" in log
    assert "GEMINI_SEARCH_THINKING_LEVEL não é mais lida" in log


def test_modelos_da_busca_invalidos_dizem_o_que_corrigir(
    so_as_obrigatorias, monkeypatch
):
    monkeypatch.setenv("GEMINI_SEARCH_MODELS", '[{"modelo": "x"}]')

    with pytest.raises(ValidationError, match="campo desconhecido"):
        settings.gemini


@pytest.mark.parametrize(
    ("contexto", "nome", "valor", "esperado"),
    [
        ("health", "HEALTH_CHECK_TIMEOUT_S", "lixo", 2.0),
        ("health", "HEALTH_CHECK_TIMEOUT_S", "4", 4.0),
        ("health", "EXTERNAL_TABLES_PROBE_INTERVAL_S", "1", 10.0),
        ("rock_in_rio", "ROCK_IN_RIO_MAX_IDADE_S", "lixo", 3600.0),
        ("rock_in_rio", "ROCK_IN_RIO_MAX_IDADE_S", "-1", 3600.0),
        ("rock_in_rio", "ROCK_IN_RIO_REFRESH_INTERVAL_S", "60", 60.0),
    ],
)
def test_ajuste_fino_invalido_nao_derruba_o_boot(
    so_as_obrigatorias, monkeypatch, contexto, nome, valor, esperado
):
    monkeypatch.setenv(nome, valor)

    assert base.validate_all() == []
    assert getattr(getattr(settings, contexto), nome) == esperado
