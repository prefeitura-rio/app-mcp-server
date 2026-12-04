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
import time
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
        self.valid = False
        self.refreshes = 0

    def refresh(self, request):
        self.refreshes += 1
        self.service_account_email = "mcp-server@proj.iam.gserviceaccount.com"
        self.token = f"token-{self.refreshes}"
        self.valid = True


class FakeUserCredentials:
    """Como as de `gcloud auth application-default login`: sem e-mail de SA."""

    def __init__(self):
        self.token = None
        self.valid = False

    def refresh(self, request):
        self.token = "token-de-usuario"
        self.valid = True


class FakeV4Blob(FakeBlob):
    def __init__(self, eventos):
        super().__init__()
        self.eventos = eventos
        self.kwargs = None
        self.erro_ao_assinar = None

    def upload_from_string(self, content, content_type):
        self.eventos.append("upload")
        super().upload_from_string(content, content_type)

    def generate_signed_url(self, **kwargs):
        self.eventos.append("assinatura")
        if self.erro_ao_assinar is not None:
            raise self.erro_ao_assinar
        self.kwargs = kwargs
        return "https://storage.example/signed-v4"


@pytest.fixture(autouse=True)
def _limpa_cache_adc():
    gcs_mod.get_adc_credentials.cache_clear()
    yield
    gcs_mod.get_adc_credentials.cache_clear()


@pytest.fixture
def adc(monkeypatch):
    eventos = []
    capturado = {
        "credentials": FakeAdcCredentials(),
        "client": None,
        "default_calls": 0,
        "eventos": eventos,
        "blob": FakeV4Blob(eventos),
    }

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
        capturado["default_calls"] += 1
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
            fake_bucket.blob_value = capturado["blob"]
            return fake_bucket

    monkeypatch.setattr(gcs_mod, "storage", types.SimpleNamespace(Client=FakeClient))
    return capturado


async def _subir_pdf(ttl=dt.timedelta(days=7)):
    return await upload_to_gcs(
        conteudo=b"%PDF-1.4",
        blob_path="iptu/abc.pdf",
        content_type="application/pdf",
        ttl=ttl,
    )


@pytest.mark.asyncio
async def test_modo_adc_assina_v4_pelo_iam(adc):
    signed_url = await _subir_pdf()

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
        "access_token": "token-1",
    }


@pytest.mark.asyncio
async def test_modo_adc_assina_antes_de_subir(adc):
    await _subir_pdf()

    assert adc["eventos"] == ["assinatura", "upload"]


@pytest.mark.asyncio
async def test_modo_adc_falha_do_sign_blob_nao_sobe_nada(adc):
    """403, quota ou IAM fora: sem URL, o arquivo não pode ficar no bucket."""
    adc["blob"].erro_ao_assinar = RuntimeError("403 signBlob negado")

    with pytest.raises(RuntimeError, match="signBlob"):
        await _subir_pdf()

    assert adc["eventos"] == ["assinatura"]
    assert adc["blob"].content is None


@pytest.mark.asyncio
async def test_modo_adc_reaproveita_as_credenciais_e_so_renova_o_que_expirou(adc):
    await _subir_pdf()
    await _subir_pdf()

    assert adc["default_calls"] == 1
    assert adc["credentials"].refreshes == 1
    assert adc["blob"].kwargs["access_token"] == "token-1"

    # Token expirado: renova uma vez e assina com o novo.
    adc["credentials"].valid = False
    await _subir_pdf()

    assert adc["default_calls"] == 1
    assert adc["credentials"].refreshes == 2
    assert adc["blob"].kwargs["access_token"] == "token-2"


@pytest.mark.asyncio
async def test_modo_adc_uploads_simultaneos_renovam_uma_vez_so(adc):
    """Os uploads rodam em threads; sem o lock, cada uma renovaria o token."""

    class RefreshLento(FakeAdcCredentials):
        def refresh(self, request):
            time.sleep(0.05)
            super().refresh(request)

    adc["credentials"] = RefreshLento()

    await asyncio.gather(*(_subir_pdf() for _ in range(5)))

    assert adc["credentials"].refreshes == 1


@pytest.mark.asyncio
async def test_modo_adc_com_credencial_de_usuario_falha_antes_de_subir(adc):
    adc["credentials"] = FakeUserCredentials()

    with pytest.raises(RuntimeError, match="--impersonate-service-account"):
        await _subir_pdf()

    assert adc["eventos"] == []
    assert adc["blob"].content is None


@pytest.mark.asyncio
async def test_modo_adc_com_email_default_mesmo_apos_refresh_falha(adc):
    """Metadata server que não resolve a service account: e-mail segue "default"."""

    class SemServiceAccount(FakeAdcCredentials):
        def refresh(self, request):
            super().refresh(request)
            self.service_account_email = "default"

    adc["credentials"] = SemServiceAccount()

    with pytest.raises(RuntimeError, match="GOOGLE_AUTH_MODE=adc"):
        await _subir_pdf()

    assert adc["eventos"] == []


@pytest.mark.asyncio
async def test_modo_adc_sem_projeto_deixa_o_client_inferir(adc):
    gcs_mod.env.BIGQUERY_PROJECT_ID = ""

    await upload_to_gcs(
        conteudo="<html></html>",
        blob_path="iptu/qrcode-pix/abc.html",
        content_type="text/html; charset=utf-8",
        ttl=dt.timedelta(hours=24),
    )

    assert adc["client"]["project"] is None


def test_modo_key_ignora_o_projeto_configurado(monkeypatch):
    """O cliente do modo `key` é o de sempre: sem `project`, vale o da chave."""
    capturado = {}
    monkeypatch.setattr(
        gcs_mod,
        "env",
        types.SimpleNamespace(
            GOOGLE_AUTH_MODE="key",
            BIGQUERY_PROJECT_ID="proj-dos-jobs",
            WORKFLOWS_GCS_BUCKET="bucket-name",
        ),
    )
    monkeypatch.setattr(gcs_mod, "get_credentials_from_env", lambda: "credentials")

    class FakeClient:
        def __init__(self, **kwargs):
            capturado.update(kwargs)

        def bucket(self, name):
            return "o-bucket"

    monkeypatch.setattr(gcs_mod, "storage", types.SimpleNamespace(Client=FakeClient))

    gcs_mod.get_workflows_bucket()

    assert capturado == {"credentials": "credentials"}


@pytest.mark.asyncio
@pytest.mark.parametrize("modo", ["key", "adc"])
async def test_validade_acima_de_sete_dias_e_recusada_antes_do_upload(
    bucket, adc, monkeypatch, modo
):
    gcs_mod.env.GOOGLE_AUTH_MODE = modo

    with pytest.raises(ValueError, match="7 dias"):
        await _subir_pdf(ttl=dt.timedelta(days=7, seconds=1))

    # Nada subiu: sem o teto, o arquivo ficaria no bucket sem link válido.
    assert bucket.blob_value.content is None
    assert adc["blob"].content is None
