"""
Testes do upload compartilhado no bucket de workflows.

O que varia entre os chamadores — caminho do blob, content-type e validade da
signed URL — entra por parâmetro, então é isso que os testes fixam: o helper
repassa cada um sem reinterpretar.

O SDK do GCS é síncrono, e o upload roda no meio de um atendimento: o último
teste trava que o trabalho bloqueante sai do event loop.
"""

import asyncio
import datetime as dt
import threading
import types

import pytest

import src.utils.gcs_storage as gcs_mod
from src.utils.gcs_storage import upload_to_gcs


class FakeBlob:
    def __init__(self):
        self.content = None
        self.content_type = None
        self.expiration = None
        self.thread_ident = None

    def upload_from_string(self, content, content_type):
        self.content = content
        self.content_type = content_type
        self.thread_ident = threading.get_ident()

    def generate_signed_url(self, expiration):
        self.expiration = expiration
        return "https://storage.example/signed"


class FakeBucket:
    def __init__(self):
        self.blob_value = FakeBlob()
        self.blob_name = None

    def blob(self, name):
        self.blob_name = name
        return self.blob_value


@pytest.fixture
def bucket(monkeypatch):
    fake_bucket = FakeBucket()
    monkeypatch.setattr(gcs_mod, "get_workflows_bucket", lambda: fake_bucket)
    return fake_bucket


@pytest.mark.asyncio
async def test_upload_de_texto_repassa_parametros(bucket):
    signed_url = await upload_to_gcs(
        conteudo="<html></html>",
        blob_path="iptu/qrcode-pix/abc.html",
        content_type="text/html; charset=utf-8",
        ttl=dt.timedelta(hours=24),
    )

    assert signed_url == "https://storage.example/signed"
    assert bucket.blob_name == "iptu/qrcode-pix/abc.html"
    assert bucket.blob_value.content == "<html></html>"
    assert bucket.blob_value.content_type == "text/html; charset=utf-8"
    assert bucket.blob_value.expiration == dt.timedelta(hours=24)


@pytest.mark.asyncio
async def test_upload_de_bytes_sobe_sem_reencodar(bucket):
    await upload_to_gcs(
        conteudo=b"%PDF-1.4",
        blob_path="iptu/abc.pdf",
        content_type="application/pdf",
        ttl=dt.timedelta(days=7),
    )

    assert bucket.blob_value.content == b"%PDF-1.4"
    assert bucket.blob_value.content_type == "application/pdf"
    assert bucket.blob_value.expiration == dt.timedelta(days=7)


def test_credenciais_vem_do_env_em_base64(monkeypatch):
    capturado = {}

    monkeypatch.setattr(
        gcs_mod,
        "env",
        types.SimpleNamespace(WORKFLOWS_GCP_SERVICE_ACCOUNT="eyJhIjogMX0="),
    )
    monkeypatch.setattr(
        gcs_mod.service_account.Credentials,
        "from_service_account_info",
        lambda info: capturado.setdefault("info", info),
    )

    gcs_mod.get_credentials_from_env()

    assert capturado["info"] == {"a": 1}


def test_bucket_usa_credenciais_e_nome_do_env(monkeypatch):
    capturado = {}

    monkeypatch.setattr(
        gcs_mod, "env", types.SimpleNamespace(WORKFLOWS_GCS_BUCKET="bucket-name")
    )
    monkeypatch.setattr(gcs_mod, "get_credentials_from_env", lambda: "credentials")

    class FakeClient:
        def __init__(self, credentials):
            capturado["credentials"] = credentials

        def bucket(self, name):
            capturado["bucket"] = name
            return "o-bucket"

    monkeypatch.setattr(gcs_mod, "storage", types.SimpleNamespace(Client=FakeClient))

    assert gcs_mod.get_workflows_bucket() == "o-bucket"
    assert capturado["credentials"] == "credentials"
    assert capturado["bucket"] == "bucket-name"


@pytest.mark.asyncio
async def test_upload_nao_bloqueia_o_event_loop(bucket):
    """
    `upload_from_string` e `generate_signed_url` são chamadas de rede síncronas.
    Rodando na thread do loop, seguram todos os outros atendimentos até o
    arquivo terminar de subir — por isso o helper as manda para outra thread.
    """
    loop_ident = threading.get_ident()
    batidas = 0

    async def heartbeat():
        nonlocal batidas
        while True:
            await asyncio.sleep(0)
            batidas += 1

    pulso = asyncio.create_task(heartbeat())
    try:
        await upload_to_gcs(
            conteudo=b"%PDF-1.4",
            blob_path="iptu/abc.pdf",
            content_type="application/pdf",
            ttl=dt.timedelta(days=7),
        )
    finally:
        pulso.cancel()

    assert bucket.blob_value.thread_ident != loop_ident
    # O loop seguiu rodando outras tarefas enquanto o upload acontecia
    assert batidas > 0


# ---------------------------------------------------------------------------
# Modo `adc` (INFRAVPIA-927): sem chave no pod, a URL sai em V4 assinada pelo
# IAM, com o e-mail e o token da credencial do Workload Identity.
# ---------------------------------------------------------------------------


class FakeAdcCredentials:
    """Como as do metadata server: e-mail e token só existem depois do refresh."""

    def __init__(self):
        self.service_account_email = "default"
        self.token = None
        self.refreshes = 0

    def refresh(self, request):
        self.refreshes += 1
        self.service_account_email = "mcp-server@proj.iam.gserviceaccount.com"
        self.token = "token-de-acesso"


class FakeV4Blob(FakeBlob):
    def generate_signed_url(self, **kwargs):
        self.kwargs = kwargs
        return "https://storage.example/signed-v4"


@pytest.fixture
def adc(monkeypatch):
    capturado = {"credentials": FakeAdcCredentials(), "client": None}
    blob = FakeV4Blob()

    monkeypatch.setattr(
        gcs_mod,
        "env",
        types.SimpleNamespace(
            GOOGLE_AUTH_MODE="adc",
            BIGQUERY_PROJECT_ID="proj-dos-jobs",
            WORKFLOWS_GCS_BUCKET="bucket-name",
            # Ainda entregue pelo Infisical durante a migração; não pode ser lida.
            WORKFLOWS_GCP_SERVICE_ACCOUNT="nao-e-base64!!",
        ),
    )

    def fake_default(scopes=None, **_kwargs):
        capturado["scopes"] = scopes
        return capturado["credentials"], "proj-do-metadata"

    monkeypatch.setattr(gcs_mod.google.auth, "default", fake_default)

    def chave_nao_pode_ser_lida():
        raise AssertionError("modo adc não lê WORKFLOWS_GCP_SERVICE_ACCOUNT")

    monkeypatch.setattr(gcs_mod, "get_credentials_from_env", chave_nao_pode_ser_lida)

    class FakeClient:
        def __init__(self, credentials, project=None):
            capturado["client"] = {"credentials": credentials, "project": project}

        def bucket(self, name):
            capturado["bucket"] = name
            fake_bucket = FakeBucket()
            fake_bucket.blob_value = blob
            return fake_bucket

    monkeypatch.setattr(gcs_mod, "storage", types.SimpleNamespace(Client=FakeClient))
    capturado["blob"] = blob
    return capturado


@pytest.mark.asyncio
async def test_modo_adc_assina_v4_pelo_iam(adc):
    signed_url = await upload_to_gcs(
        conteudo=b"%PDF-1.4",
        blob_path="iptu/abc.pdf",
        content_type="application/pdf",
        ttl=dt.timedelta(days=7),
    )

    assert signed_url == "https://storage.example/signed-v4"
    assert adc["scopes"] == ["https://www.googleapis.com/auth/cloud-platform"]
    assert adc["client"] == {
        "credentials": adc["credentials"],
        "project": "proj-dos-jobs",
    }
    assert adc["bucket"] == "bucket-name"
    assert adc["blob"].content == b"%PDF-1.4"
    assert adc["credentials"].refreshes == 1
    # E-mail e token lidos depois do refresh, não o "default" de antes.
    assert adc["blob"].kwargs == {
        "version": "v4",
        "expiration": dt.timedelta(days=7),
        "method": "GET",
        "service_account_email": "mcp-server@proj.iam.gserviceaccount.com",
        "access_token": "token-de-acesso",
    }


@pytest.mark.asyncio
async def test_modo_adc_sem_projeto_deixa_o_client_inferir(adc, monkeypatch):
    gcs_mod.env.BIGQUERY_PROJECT_ID = ""

    await upload_to_gcs(
        conteudo="<html></html>",
        blob_path="iptu/qrcode-pix/abc.html",
        content_type="text/html; charset=utf-8",
        ttl=dt.timedelta(hours=24),
    )

    assert adc["client"]["project"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("modo", ["key", "adc"])
async def test_validade_acima_de_sete_dias_e_recusada_antes_do_upload(
    bucket, adc, monkeypatch, modo
):
    gcs_mod.env.GOOGLE_AUTH_MODE = modo

    with pytest.raises(ValueError, match="7 dias"):
        await upload_to_gcs(
            conteudo=b"%PDF-1.4",
            blob_path="iptu/abc.pdf",
            content_type="application/pdf",
            ttl=dt.timedelta(days=7, seconds=1),
        )

    # Nada subiu: sem o teto, o arquivo ficaria no bucket sem link válido.
    assert bucket.blob_value.content is None
    assert adc["blob"].content is None
