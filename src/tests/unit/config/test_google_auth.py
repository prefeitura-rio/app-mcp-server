"""Testes de `GOOGLE_AUTH_MODE` (src/config/google_auth.py) e do import do env.

O import de `src.config.env` é o que derruba o processo fora do preflight (o
`bq_dlq_replay`, por exemplo, não passa por ele): os testes de import carregam
o módulo de novo, sob outro nome, com o ambiente de cada caso.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from src.config import google_auth

ENV_MODULE = Path(__file__).resolve().parents[3] / "config" / "env.py"


def _importar_env(alias: str):
    spec = importlib.util.spec_from_file_location(alias, ENV_MODULE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    try:
        assert spec.loader is not None
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(alias, None)
    return module


@pytest.fixture
def sem_config_de_gcp(monkeypatch, tmp_path):
    """Ambiente de cada caso sem interferência de `.env` local.

    `env.py` carrega `src/config/.env` e `getenv_or_action` lê `.env` (com
    cache em `infisical._read_dotenv`), os dois relativos ao diretório corrente:
    rodando de um diretório vazio e com o cache zerado, só vale o que o teste
    define. As duas chaves entram preenchidas porque o modo `key` as exige.
    """
    from src.utils import infisical

    monkeypatch.chdir(tmp_path)
    infisical._read_dotenv.cache_clear()
    for nome in (
        "GOOGLE_AUTH_MODE",
        "BIGQUERY_PROJECT_ID",
        "BIGQUERY_LOGS_PROJECT_ID",
        "BIGQUERY_LOGS_DATASET_ID",
    ):
        monkeypatch.delenv(nome, raising=False)
    monkeypatch.setenv("GCP_SERVICE_ACCOUNT_CREDENTIALS", "e30=")
    monkeypatch.setenv("WORKFLOWS_GCP_SERVICE_ACCOUNT", "test-workflows-sa")
    yield
    infisical._read_dotenv.cache_clear()


@pytest.mark.parametrize("valor", [None, "", "   "])
def test_ausente_ou_vazio_vale_key(valor):
    assert google_auth.parse_google_auth_mode(valor) == "key"


@pytest.mark.parametrize(
    ("valor", "esperado"), [("key", "key"), ("adc", "adc"), (" ADC ", "adc")]
)
def test_valores_aceitos(valor, esperado):
    assert google_auth.parse_google_auth_mode(valor) == esperado


@pytest.mark.parametrize("valor", ["workload-identity", "keys", "true"])
def test_valor_invalido_levanta(valor):
    with pytest.raises(google_auth.GoogleAuthModeError, match="GOOGLE_AUTH_MODE"):
        google_auth.parse_google_auth_mode(valor)


def test_env_padrao_reproduz_o_comportamento_de_antes(sem_config_de_gcp):
    env = _importar_env("env_google_auth_padrao")

    assert env.GOOGLE_AUTH_MODE == "key"
    assert env.BIGQUERY_PROJECT_ID == ""
    assert env.BIGQUERY_LOGS_PROJECT_ID == "rj-iplanrio"
    assert env.BIGQUERY_LOGS_DATASET_ID == "brutos_eai_logs"


def test_env_tabelas_de_log_configuraveis(sem_config_de_gcp, monkeypatch):
    monkeypatch.setenv("BIGQUERY_LOGS_PROJECT_ID", "proj-logs")
    monkeypatch.setenv("BIGQUERY_LOGS_DATASET_ID", "ds_logs")

    env = _importar_env("env_google_auth_tabelas")

    assert env.BIGQUERY_LOGS_PROJECT_ID == "proj-logs"
    assert env.BIGQUERY_LOGS_DATASET_ID == "ds_logs"


def test_env_chaves_sao_opcionais_no_modo_adc(sem_config_de_gcp, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "adc")
    monkeypatch.setenv("BIGQUERY_PROJECT_ID", "proj-dos-jobs")
    monkeypatch.delenv("GCP_SERVICE_ACCOUNT_CREDENTIALS")
    monkeypatch.delenv("WORKFLOWS_GCP_SERVICE_ACCOUNT")

    env = _importar_env("env_google_auth_adc_sem_chaves")

    assert env.GCP_SERVICE_ACCOUNT_CREDENTIALS == ""
    assert env.WORKFLOWS_GCP_SERVICE_ACCOUNT == ""


@pytest.mark.parametrize("modo", [None, "key"])
@pytest.mark.parametrize(
    "nome", ["GCP_SERVICE_ACCOUNT_CREDENTIALS", "WORKFLOWS_GCP_SERVICE_ACCOUNT"]
)
@pytest.mark.parametrize("ausente", [True, False])
def test_env_chaves_sao_obrigatorias_no_modo_key(
    sem_config_de_gcp, monkeypatch, modo, nome, ausente
):
    """Fora do preflight (o `bq_dlq_replay`, por exemplo), o import é a trava."""
    if modo is not None:
        monkeypatch.setenv("GOOGLE_AUTH_MODE", modo)
    if ausente:
        monkeypatch.delenv(nome)
    else:
        monkeypatch.setenv(nome, "  ")

    with pytest.raises(EnvironmentError, match=nome):
        _importar_env("env_google_auth_key_sem_chave")


def test_env_com_modo_invalido_falha_no_import(sem_config_de_gcp, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "workload-identity")

    with pytest.raises(google_auth.GoogleAuthModeError):
        _importar_env("env_google_auth_invalido")


def test_env_adc_sem_projeto_falha_no_import(sem_config_de_gcp, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "adc")

    with pytest.raises(EnvironmentError, match="BIGQUERY_PROJECT_ID"):
        _importar_env("env_google_auth_adc_sem_projeto")


def test_env_adc_com_projeto(sem_config_de_gcp, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "adc")
    monkeypatch.setenv("BIGQUERY_PROJECT_ID", "proj-dos-jobs")

    env = _importar_env("env_google_auth_adc")

    assert env.GOOGLE_AUTH_MODE == "adc"
    assert env.BIGQUERY_PROJECT_ID == "proj-dos-jobs"
