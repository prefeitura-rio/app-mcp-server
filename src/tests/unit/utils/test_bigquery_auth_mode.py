"""
Credencial, projeto e tabelas de log do BigQuery conforme o `env` (INFRAVPIA-927).

O padrão (`GOOGLE_AUTH_MODE` ausente) precisa reproduzir exatamente o de antes:
a chave de `GCP_SERVICE_ACCOUNT_CREDENTIALS`, o projeto da chave e as tabelas
em `rj-iplanrio.brutos_eai_logs`. No modo `adc`, a credencial vem de
`google.auth.default()` e o projeto, de `BIGQUERY_PROJECT_ID`, que o modo `key`
ignora.
"""

import base64
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[4]

ESCOPOS = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/cloud-platform",
]


def _ensure_package(name: str, path: Path) -> types.ModuleType:
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(path)]
    sys.modules[name] = pkg
    return pkg


def _passthrough_interceptor(*_args, **_kwargs):
    def decorator(func):
        return func

    return decorator


def _carregar_bigquery(monkeypatch, alias: str, **env_attrs) -> types.ModuleType:
    """Carrega `src/utils/bigquery.py` isolado, com um `env` só com `env_attrs`."""
    _ensure_package("src", PROJECT_ROOT / "src")
    _ensure_package("src.config", PROJECT_ROOT / "src" / "config")
    _ensure_package("src.utils", PROJECT_ROOT / "src" / "utils")

    env_module = types.SimpleNamespace(
        GCP_SERVICE_ACCOUNT_CREDENTIALS=base64.b64encode(
            json.dumps({"project_id": "proj-da-chave"}).encode()
        ).decode(),
        GOOGLE_BIGQUERY_PAGE_SIZE=100,
        ENVIRONMENT="test",
        **env_attrs,
    )
    monkeypatch.setitem(sys.modules, "src.config.env", env_module)
    monkeypatch.setitem(
        sys.modules, "src.config", types.SimpleNamespace(env=env_module)
    )
    monkeypatch.setitem(
        sys.modules,
        "src.utils.error_interceptor",
        types.SimpleNamespace(interceptor=_passthrough_interceptor),
    )
    monkeypatch.setitem(
        sys.modules,
        "src.utils.log",
        types.SimpleNamespace(
            logger=types.SimpleNamespace(
                info=lambda *_a, **_k: None,
                error=lambda *_a, **_k: None,
                warning=lambda *_a, **_k: None,
                exception=lambda *_a, **_k: None,
            )
        ),
    )

    spec = importlib.util.spec_from_file_location(
        alias, PROJECT_ROOT / "src" / "utils" / "bigquery.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def capturas():
    """Registra o que chegou ao `Client`, à chave e ao `google.auth.default`."""
    return {"client": [], "chave": [], "adc": []}


def _stub_credenciais(monkeypatch, module, capturas):
    chave = types.SimpleNamespace(
        project_id="proj-da-chave",
        with_scopes=lambda scopes: types.SimpleNamespace(
            origem="chave", project_id="proj-da-chave", scopes=scopes
        ),
    )

    def _da_chave(info):
        capturas["chave"].append(info)
        return chave

    def _adc(scopes=None, **_kwargs):
        capturas["adc"].append(scopes)
        return types.SimpleNamespace(origem="adc", scopes=scopes), "proj-do-metadata"

    def _client(credentials, project):
        capturas["client"].append((credentials, project))
        return types.SimpleNamespace(credentials=credentials, project=project)

    monkeypatch.setattr(
        module.service_account.Credentials, "from_service_account_info", _da_chave
    )
    monkeypatch.setattr(module.google.auth, "default", _adc)
    monkeypatch.setattr(module, "bigquery", types.SimpleNamespace(Client=_client))


def test_sem_modo_usa_a_chave_e_o_projeto_dela(monkeypatch, capturas):
    module = _carregar_bigquery(monkeypatch, "bq_auth_padrao")
    _stub_credenciais(monkeypatch, module, capturas)

    client = module.get_bigquery_client()

    assert capturas["chave"] == [{"project_id": "proj-da-chave"}]
    assert capturas["adc"] == []
    assert client.credentials.origem == "chave"
    assert client.credentials.scopes == ESCOPOS
    assert client.project == "proj-da-chave"


def test_modo_key_ignora_o_projeto_configurado(monkeypatch, capturas):
    """`BIGQUERY_PROJECT_ID` é do modo `adc`: um rollback para `key` que a
    esqueça no manifest continua rodando os jobs no projeto da chave."""
    module = _carregar_bigquery(
        monkeypatch,
        "bq_auth_key_projeto",
        GOOGLE_AUTH_MODE="key",
        BIGQUERY_PROJECT_ID="proj-dos-jobs",
    )
    _stub_credenciais(monkeypatch, module, capturas)

    client = module.get_bigquery_client()

    assert capturas["adc"] == []
    assert client.credentials.origem == "chave"
    assert client.project == "proj-da-chave"


def test_sem_modo_tambem_ignora_o_projeto_configurado(monkeypatch, capturas):
    module = _carregar_bigquery(
        monkeypatch, "bq_auth_padrao_projeto", BIGQUERY_PROJECT_ID="proj-dos-jobs"
    )
    _stub_credenciais(monkeypatch, module, capturas)

    assert module.get_bigquery_client().project == "proj-da-chave"


def test_modo_adc_usa_google_auth_default_e_ignora_a_chave(monkeypatch, capturas):
    module = _carregar_bigquery(
        monkeypatch,
        "bq_auth_adc",
        GOOGLE_AUTH_MODE="adc",
        BIGQUERY_PROJECT_ID="proj-dos-jobs",
    )
    _stub_credenciais(monkeypatch, module, capturas)

    client = module.get_bigquery_client()

    # A chave segue no `env` (o Infisical ainda a entrega), mas não é lida.
    assert capturas["chave"] == []
    assert capturas["adc"] == [ESCOPOS]
    assert client.credentials.origem == "adc"
    # O projeto do metadata server não vale: os jobs vão para o configurado.
    assert client.project == "proj-dos-jobs"


# ---------------------------------------------------------------------------
# Tabelas de log
# ---------------------------------------------------------------------------


def _capturar_tabelas(monkeypatch, module):
    tabelas = []
    monkeypatch.setattr(
        module, "_gravar_linha", lambda tabela, *_a, **_k: tabelas.append(tabela)
    )
    monkeypatch.setattr(module, "get_datetime", lambda: "2026-04-08T10:00:00.000000")
    return tabelas


def _alerta(**extra):
    return dict(
        alert_id="a1",
        user_id="u1",
        alert_type="alagamento",
        severity="baixa",
        description="d",
        address="Rua A",
        latitude=-22.9,
        longitude=-43.2,
        timestamp="2026-04-08T13:00:00",
        environment="test",
        **extra,
    )


def _gravar_um_de_cada(module):
    module.save_response_in_bq(
        data={"ok": True},
        endpoint="/t",
        dataset_id=module.get_logs_dataset_id(),
        table_id="mcp",
    )
    module.save_cor_alert_in_bq(**_alerta())
    module.save_cor_alert_to_queue(**_alerta())


def test_tabelas_de_log_por_padrao_sao_as_de_sempre(monkeypatch):
    module = _carregar_bigquery(monkeypatch, "bq_tabelas_padrao")
    tabelas = _capturar_tabelas(monkeypatch, module)

    _gravar_um_de_cada(module)

    assert tabelas == [
        "rj-iplanrio.brutos_eai_logs.mcp",
        "rj-iplanrio.brutos_eai_logs.cor_alerts",
        "rj-iplanrio.brutos_eai_logs.cor_alerts_queue",
    ]


def test_tabelas_de_log_seguem_o_env(monkeypatch):
    module = _carregar_bigquery(
        monkeypatch,
        "bq_tabelas_env",
        BIGQUERY_LOGS_PROJECT_ID="proj-logs",
        BIGQUERY_LOGS_DATASET_ID="ds_logs",
    )
    tabelas = _capturar_tabelas(monkeypatch, module)

    _gravar_um_de_cada(module)

    assert tabelas == [
        "proj-logs.ds_logs.mcp",
        "proj-logs.ds_logs.cor_alerts",
        "proj-logs.ds_logs.cor_alerts_queue",
    ]


def test_parametros_explicitos_continuam_valendo(monkeypatch):
    module = _carregar_bigquery(
        monkeypatch, "bq_tabelas_explicitas", BIGQUERY_LOGS_PROJECT_ID="proj-logs"
    )
    tabelas = _capturar_tabelas(monkeypatch, module)

    module.save_cor_alert_in_bq(
        **_alerta(dataset_id="ds", table_id="t", project_id="proj-x")
    )

    assert tabelas == ["proj-x.ds.t"]


@pytest.mark.asyncio
async def test_gravacao_em_background_usa_o_projeto_do_env(monkeypatch):
    module = _carregar_bigquery(
        monkeypatch,
        "bq_tabelas_background",
        BIGQUERY_LOGS_PROJECT_ID="proj-logs",
        BIGQUERY_LOGS_DATASET_ID="ds_logs",
    )
    tabelas = _capturar_tabelas(monkeypatch, module)

    await module.save_response_in_bq_background(
        data={"ok": True}, endpoint="/t", dataset_id="ds_logs", table_id="mcp"
    )
    await module.save_cor_alert_in_bq_background(**_alerta())
    await module.save_cor_alert_to_queue_background(**_alerta())

    assert tabelas == [
        "proj-logs.ds_logs.mcp",
        "proj-logs.ds_logs.cor_alerts",
        "proj-logs.ds_logs.cor_alerts_queue",
    ]
