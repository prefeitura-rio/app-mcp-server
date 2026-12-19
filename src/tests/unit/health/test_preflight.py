"""Testes do preflight de configuração (src/health/preflight.py)."""

import base64
import json

import pytest

from src.config import base
from src.health import preflight


@pytest.fixture(autouse=True)
def _reset_gcp_cache(monkeypatch):
    preflight._gcp_credentials_verdict.cache_clear()
    # O veredito do ADC é um global (fora do `lru_cache`); `monkeypatch` o
    # devolve ao valor de antes ao fim do teste.
    monkeypatch.setattr(preflight, "_google_adc_verdict", None)
    yield
    preflight._gcp_credentials_verdict.cache_clear()


@pytest.fixture
def full_env(monkeypatch, tmp_path):
    """Ambiente completo e válido, para os testes partirem de um estado limpo."""
    base._importar_contextos()
    for classe in base._registro.values():
        for name, campo in classe.model_fields.items():
            if campo.is_required():
                monkeypatch.setenv(name, f"valor-{name.lower()}")
    monkeypatch.setenv("REDIS_TTL_SECONDS", "3600")
    # Modo `key`, o padrão: as chaves são obrigatórias.
    monkeypatch.delenv("GOOGLE_AUTH_MODE", raising=False)
    monkeypatch.delenv("BIGQUERY_PROJECT_ID", raising=False)
    monkeypatch.setenv("WORKFLOWS_GCP_SERVICE_ACCOUNT", "valor-workflows-sa")

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for filename in preflight.REQUIRED_DATA_FILES:
        (data_dir / filename).write_text("[]")

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("VALID_TOKENS", "token-a,token-b")
    monkeypatch.setenv("REDIS_URL", "redis://:senha-secreta@localhost:6379/0")
    monkeypatch.setenv(
        "GCP_SERVICE_ACCOUNT_CREDENTIALS",
        base64.b64encode(json.dumps({"type": "service_account"}).encode()).decode(),
    )
    return data_dir


@pytest.fixture(autouse=True)
def _stub_service_account(monkeypatch):
    """Evita gerar uma chave RSA real: só o caminho de parse nos interessa."""
    from google.oauth2 import service_account

    monkeypatch.setattr(
        service_account.Credentials,
        "from_service_account_info",
        classmethod(lambda cls, info, **kwargs: object()),
    )


def test_ambiente_completo_nao_produz_erros(full_env):
    assert preflight.collect_preflight_errors() == []


def test_reporta_todas_as_variaveis_faltantes_de_uma_vez(full_env, monkeypatch):
    monkeypatch.delenv("SGRC_URL")
    monkeypatch.delenv("IPTU_API_URL")
    monkeypatch.delenv("PROXY_URL")

    # O ponto do preflight: as três aparecem juntas, não uma por deploy, e as do
    # mesmo contexto vêm em sequência.
    ausente = "Variável de ambiente obrigatória ausente ou vazia:"
    assert preflight.check_config() == [
        f"[iptu] {ausente} IPTU_API_URL",
        f"[iptu] {ausente} PROXY_URL",
        f"[sgrc] {ausente} SGRC_URL",
    ]


def test_n_problemas_geram_n_erros_numa_execucao_so(full_env, monkeypatch):
    """Ausente fixa, ausente condicional ao modo e valor inválido, juntas."""
    monkeypatch.delenv("REDIS_URL")
    monkeypatch.setenv("REDIS_TTL_SECONDS", "segredo-nao-numerico")
    monkeypatch.delenv("WORKFLOWS_GCP_SERVICE_ACCOUNT")
    monkeypatch.delenv("WORKFLOWS_GCS_BUCKET")

    errors = preflight.check_config()

    assert len(errors) == 4
    assert [e.split("]")[0] for e in errors] == ["[gcp", "[gcp", "[redis", "[redis"]
    (invalido,) = [e for e in errors if "REDIS_TTL_SECONDS" in e]
    assert "REDIS_TTL_SECONDS inválida" in invalido
    assert "segredo" not in invalido


def test_variavel_vazia_conta_como_ausente(full_env, monkeypatch):
    monkeypatch.setenv("SGRC_URL", "   ")
    assert any("SGRC_URL" in error for error in preflight.check_config())


@pytest.mark.parametrize(
    ("valor", "trecho_esperado"),
    [
        ("nao-e-base64!!", "base64"),
        (base64.b64encode(b"nao-e-json").decode(), "JSON"),
        (base64.b64encode(b'"uma-string"').decode(), "objeto JSON"),
    ],
)
def test_credencial_gcp_invalida_e_detectada(
    full_env, monkeypatch, valor, trecho_esperado
):
    monkeypatch.setenv("GCP_SERVICE_ACCOUNT_CREDENTIALS", valor)
    error = preflight.check_gcp_credentials()
    assert error is not None
    assert trecho_esperado in error


def test_credencial_gcp_e_memoizada_por_valor(full_env, monkeypatch):
    chamadas = []

    monkeypatch.setattr(
        preflight,
        "_validate_gcp_credentials",
        lambda raw: chamadas.append(raw) or None,
    )

    preflight.check_gcp_credentials()
    preflight.check_gcp_credentials()
    assert len(chamadas) == 1, "mesmo valor não deve revalidar"

    monkeypatch.setenv("GCP_SERVICE_ACCOUNT_CREDENTIALS", "outro-valor")
    preflight.check_gcp_credentials()
    assert len(chamadas) == 2, "valor diferente deve revalidar"


@pytest.mark.parametrize("valor", ["token-a,,token-b", "token-a,", ",token-a"])
def test_valid_tokens_com_entrada_vazia_e_rejeitado(full_env, monkeypatch, valor):
    monkeypatch.setenv("VALID_TOKENS", valor)
    assert preflight.check_valid_tokens() is not None


def test_valid_tokens_bem_formado_passa(full_env, monkeypatch):
    monkeypatch.setenv("VALID_TOKENS", "token-a, token-b")
    assert preflight.check_valid_tokens() is None


def test_arquivo_de_dados_ausente_e_detectado(full_env, monkeypatch):
    (full_env / "logradouros.json").unlink()
    errors = preflight.check_data_files()
    assert len(errors) == 1
    assert "logradouros.json" in errors[0]


def test_data_dir_inexistente_e_detectado(full_env, monkeypatch):
    monkeypatch.setenv("DATA_DIR", "/caminho/que/nao/existe")
    errors = preflight.check_data_files()
    assert len(errors) == 1
    assert "DATA_DIR" in errors[0]


def test_redis_url_malformada_nao_vaza_a_senha(full_env, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "protocolo-invalido://:senha-secreta@host:6379")
    error = preflight.check_redis_url()
    assert error is not None
    assert "senha-secreta" not in error


def test_preflight_aborta_o_processo_quando_ha_erro(full_env, monkeypatch):
    monkeypatch.delenv("REDIS_URL")

    with pytest.raises(SystemExit) as exc_info:
        preflight.run_startup_preflight()

    assert exc_info.value.code == 1


def test_preflight_nao_aborta_com_ambiente_valido(full_env):
    preflight.run_startup_preflight()  # não deve levantar


def test_lista_de_modelos_da_busca_ausente_e_valida(full_env, monkeypatch):
    monkeypatch.delenv("GEMINI_SEARCH_MODELS", raising=False)
    assert preflight.check_config() == []


def test_lista_de_modelos_da_busca_valida_passa(full_env, monkeypatch):
    monkeypatch.setenv(
        "GEMINI_SEARCH_MODELS", '[{"model": "gemini-3.5-flash-lite", "timeout_s": 20}]'
    )
    assert preflight.check_config() == []


def test_lista_de_modelos_da_busca_com_limite_de_consultas_passa(full_env, monkeypatch):
    """O valor de produção depois do CHATR-314."""
    monkeypatch.setenv(
        "GEMINI_SEARCH_MODELS",
        '[{"model": "gemini-2.5-flash-lite", "timeout_s": 35, "thinking_budget": 1024}, '
        '{"model": "gemini-3.5-flash-lite", "timeout_s": 20, '
        '"thinking_level": "MINIMAL", "max_search_queries": 1}]',
    )
    assert preflight.check_config() == []


def test_limite_de_consultas_invalido_aborta_o_boot(full_env, monkeypatch):
    monkeypatch.setenv(
        "GEMINI_SEARCH_MODELS",
        '[{"model": "gemini-3.5-flash-lite", "max_search_queries": 0}]',
    )

    assert preflight.check_config() == [
        "[gemini] GEMINI_SEARCH_MODELS[0] (gemini-3.5-flash-lite).max_search_queries: "
        "precisa ser ≥ 1 (recebido: 0)"
    ]


def test_lista_de_modelos_da_busca_invalida_aborta_o_boot(full_env, monkeypatch):
    """Cada problema da lista vira um erro, junto com os demais do preflight."""
    monkeypatch.setenv(
        "GEMINI_SEARCH_MODELS",
        '[{"model": "gemini-2.5-flash-lite", "timout_s": 45}, {"timeout_s": 20}]',
    )

    errors = preflight.collect_preflight_errors()

    assert errors == [
        "[gemini] GEMINI_SEARCH_MODELS[0] (gemini-2.5-flash-lite).timout_s: campo desconhecido "
        "(recebido: 45)",
        "[gemini] GEMINI_SEARCH_MODELS[1].model: campo obrigatório ausente",
    ]
    with pytest.raises(SystemExit):
        preflight.run_startup_preflight()


# --------------------------------------------------------------------------
# GOOGLE_AUTH_MODE (INFRAVPIA-927)
# --------------------------------------------------------------------------


@pytest.fixture
def adc_env(full_env, monkeypatch):
    """Modo `adc` completo, com `google.auth.default()` encontrando credencial."""
    import google.auth

    chamadas = []

    def fake_default(scopes=None, **_kwargs):
        chamadas.append(scopes)
        return object(), "proj-do-metadata"

    monkeypatch.setattr(google.auth, "default", fake_default)
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "adc")
    monkeypatch.setenv("BIGQUERY_PROJECT_ID", "proj-dos-jobs")
    return chamadas


@pytest.mark.parametrize(
    "nome", ["GCP_SERVICE_ACCOUNT_CREDENTIALS", "WORKFLOWS_GCP_SERVICE_ACCOUNT"]
)
def test_modo_key_exige_as_chaves(full_env, monkeypatch, nome):
    monkeypatch.delenv(nome)

    errors = preflight.collect_preflight_errors()

    assert errors == [
        f"[gcp] Variável de ambiente obrigatória ausente ou vazia: {nome}"
    ]


def test_modo_key_explicito_e_igual_ao_padrao(full_env, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "key")
    assert preflight.collect_preflight_errors() == []


def test_modo_key_nao_consulta_o_adc(full_env, monkeypatch):
    import google.auth

    def nao_pode(*_a, **_k):
        raise AssertionError("modo key não chama google.auth.default()")

    monkeypatch.setattr(google.auth, "default", nao_pode)
    assert preflight.collect_preflight_errors() == []


def test_modo_adc_completo_passa_sem_as_chaves(adc_env, monkeypatch):
    monkeypatch.delenv("GCP_SERVICE_ACCOUNT_CREDENTIALS")
    monkeypatch.delenv("WORKFLOWS_GCP_SERVICE_ACCOUNT")

    assert preflight.collect_preflight_errors() == []
    assert adc_env == [["https://www.googleapis.com/auth/cloud-platform"]]


def test_modo_adc_ignora_chave_invalida(adc_env, monkeypatch):
    """O Infisical ainda entrega as chaves; no `adc` nem o formato importa."""
    monkeypatch.setenv("GCP_SERVICE_ACCOUNT_CREDENTIALS", "nao-e-base64!!")

    assert preflight.check_gcp_credentials() is None
    assert preflight.collect_preflight_errors() == []


@pytest.mark.parametrize("nome", ["BIGQUERY_PROJECT_ID", "WORKFLOWS_GCS_BUCKET"])
def test_modo_adc_exige_projeto_e_bucket(adc_env, monkeypatch, nome):
    monkeypatch.setenv(nome, "")

    errors = preflight.collect_preflight_errors()

    assert errors == [
        f"[gcp] Variável de ambiente obrigatória ausente ou vazia: {nome}"
    ]


def test_modo_adc_sem_credencial_aborta_o_boot(full_env, monkeypatch):
    import google.auth
    import google.auth.exceptions

    def sem_credencial(*_a, **_k):
        raise google.auth.exceptions.DefaultCredentialsError(
            "File /segredo/caminho.json was not found."
        )

    monkeypatch.setattr(google.auth, "default", sem_credencial)
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "adc")
    monkeypatch.setenv("BIGQUERY_PROJECT_ID", "proj-dos-jobs")

    errors = preflight.collect_preflight_errors()

    assert len(errors) == 1
    assert "google.auth.default()" in errors[0]
    assert "DefaultCredentialsError" in errors[0]
    # Só a classe do erro: a mensagem do google-auth não vai para o log.
    assert "/segredo/caminho.json" not in errors[0]
    with pytest.raises(SystemExit):
        preflight.run_startup_preflight()


def test_veredito_do_adc_e_memoizado(adc_env):
    preflight.check_google_adc()
    preflight.check_google_adc()
    assert len(adc_env) == 1


@pytest.mark.parametrize("valor", ["ADC", " adc "])
def test_modo_aceita_caixa_e_espacos(adc_env, monkeypatch, valor):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", valor)
    assert preflight.get_google_auth_mode() == "adc"
    assert preflight.collect_preflight_errors() == []


def test_modo_invalido_aborta_o_boot(full_env, monkeypatch):
    monkeypatch.setenv("GOOGLE_AUTH_MODE", "workload-identity")

    errors = preflight.collect_preflight_errors()

    assert errors == [
        "[gcp] GOOGLE_AUTH_MODE inválida: 'workload-identity' (valores aceitos: key, adc)"
    ]
    with pytest.raises(SystemExit):
        preflight.run_startup_preflight()
