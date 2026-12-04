"""
Upload de arquivos no bucket de workflows e geração de signed URL.

Os fluxos que emitem guia de pagamento precisam entregar ao cidadão um link
para um arquivo que não existe em lugar nenhum: a página Pix montada na hora e
o PDF que a API da Prefeitura devolve em base64. Os dois seguem o mesmo
caminho — sobem para o bucket de workflows e saem como signed URL temporária.

Nada aqui é específico de IPTU: o bucket e as credenciais são os mesmos para
qualquer workflow, e o que varia (caminho do blob, content-type, validade) é
política de cada fluxo e entra por parâmetro.

O SDK do GCS é síncrono: montar o client, subir o arquivo e assinar a URL
seguram a thread. Como todo chamador é uma corrotina servindo um atendimento em
andamento, o trabalho todo vai para uma thread separada — o event loop continua
atendendo os outros enquanto o PDF sobe.

As credenciais seguem `GOOGLE_AUTH_MODE` (INFRAVPIA-927). No modo `key`, a chave
de `WORKFLOWS_GCP_SERVICE_ACCOUNT` assina a URL localmente (V2). No modo `adc`,
não há chave no pod: a URL sai em V4, assinada pelo IAM com a service account
do Workload Identity, que precisa de `iam.serviceAccounts.signBlob` sobre si
mesma.
"""

import asyncio
import base64
import datetime as dt
import functools
import json
import threading

import google.auth
import google.auth.transport.requests
from google.cloud import storage
from google.oauth2 import service_account

from src.config import env

# Teto de validade de uma signed URL V4, a do modo `adc`. A V2 do modo `key`
# não tem teto, mas um TTL acima disto só funcionaria até a troca de modo.
MAX_SIGNED_URL_TTL = dt.timedelta(days=7)

# Os uploads rodam em threads de `asyncio.to_thread` e compartilham as
# credenciais ADC (cacheadas abaixo): o refresh e a leitura de token e e-mail
# precisam acontecer juntos, sem outra thread renovando no meio.
_adc_lock = threading.Lock()


def _modo_adc() -> bool:
    """`GOOGLE_AUTH_MODE=adc` (INFRAVPIA-927). `getattr` por causa dos stubs."""
    return getattr(env, "GOOGLE_AUTH_MODE", "key") == "adc"


def get_credentials_from_env() -> service_account.Credentials:
    """Credenciais da service account de workflows, guardada em base64."""
    info: dict = json.loads(base64.b64decode(env.WORKFLOWS_GCP_SERVICE_ACCOUNT))
    return service_account.Credentials.from_service_account_info(info)


@functools.lru_cache(maxsize=1)
def get_adc_credentials():
    """Application Default Credentials: no GKE, a service account do pod.

    Construídas uma vez por processo, como o cliente do BigQuery: o token fica
    nelas e só é renovado quando expira (ver `_adc_signing_identity`), em vez de
    uma ida ao metadata server a cada upload. `cache_clear()` serve aos testes.
    """
    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    return credentials


def _adc_signing_identity(credentials) -> tuple[str, str]:
    """E-mail e access token com que o IAM assina a URL (`signBlob`).

    Renova só se o token não for mais válido. O refresh vem antes da leitura
    porque é ele que preenche o token e, nas credenciais do metadata server do
    GKE, troca o e-mail "default" pelo da service account.

    Credencial de usuário (`gcloud auth application-default login`) não tem
    e-mail de service account e não assina pelo IAM: falha aqui, antes de
    qualquer upload, em vez de deixar no bucket um arquivo sem link.
    """
    with _adc_lock:
        if not credentials.valid:
            credentials.refresh(google.auth.transport.requests.Request())
        email = getattr(credentials, "service_account_email", None)
        token = credentials.token

    if not email or email == "default":
        raise RuntimeError(
            "GOOGLE_AUTH_MODE=adc, mas as credenciais ADC não são de uma service "
            "account, e a signed URL precisa de uma para assinar pelo IAM. Fora "
            "do GKE, use `gcloud auth application-default login "
            "--impersonate-service-account=<sa>` (exige "
            "roles/iam.serviceAccountTokenCreator na service account)."
        )
    return email, token


def get_workflows_bucket(credentials=None):
    """Bucket onde ficam os arquivos temporários dos workflows.

    Sem `credentials`, usa a chave de `WORKFLOWS_GCP_SERVICE_ACCOUNT` (modo
    `key`), com o projeto da chave, como sempre foi. No modo `adc`, quem chama
    passa as credenciais, porque precisa delas de novo para assinar a URL, e o
    projeto é `BIGQUERY_PROJECT_ID`.
    """
    if credentials is None:
        client = storage.Client(credentials=get_credentials_from_env())
    else:
        client = storage.Client(
            credentials=credentials,
            project=getattr(env, "BIGQUERY_PROJECT_ID", "") or None,
        )
    return client.bucket(env.WORKFLOWS_GCS_BUCKET)


def _upload_sync(
    conteudo: str | bytes,
    blob_path: str,
    content_type: str,
    ttl: dt.timedelta,
) -> str:
    """Parte bloqueante do upload, executada fora do event loop."""
    if ttl > MAX_SIGNED_URL_TTL:
        raise ValueError(
            f"Validade da signed URL acima do teto de {MAX_SIGNED_URL_TTL.days} "
            f"dias: {ttl}"
        )

    if not _modo_adc():
        bucket = get_workflows_bucket()
        blob = bucket.blob(blob_path)
        blob.upload_from_string(conteudo, content_type=content_type)
        return blob.generate_signed_url(expiration=ttl)

    credentials = get_adc_credentials()
    email, token = _adc_signing_identity(credentials)
    bucket = get_workflows_bucket(credentials)
    blob = bucket.blob(blob_path)
    # Sem chave privada no pod, a assinatura sai pelo `signBlob` do IAM: a
    # biblioteca faz isso quando recebe e-mail e access token. Assina antes de
    # subir, porque a assinatura não depende do objeto existir e, ao contrário
    # da V2 local, pode falhar (403, quota, IAM fora): falhando, nada sobe.
    signed_url = blob.generate_signed_url(
        version="v4",
        expiration=ttl,
        method="GET",
        service_account_email=email,
        access_token=token,
    )
    blob.upload_from_string(conteudo, content_type=content_type)
    return signed_url


async def upload_to_gcs(
    conteudo: str | bytes,
    blob_path: str,
    content_type: str,
    ttl: dt.timedelta,
) -> str:
    """
    Sobe um arquivo para o bucket de workflows e devolve a signed URL.

    Args:
        conteudo: Texto ou bytes do arquivo. Quem tem base64 decodifica antes.
        blob_path: Caminho do blob dentro do bucket.
        content_type: Content-Type com que o arquivo será servido.
        ttl: Por quanto tempo a signed URL continua válida. No máximo
            `MAX_SIGNED_URL_TTL` (7 dias, o teto da V4); acima disso, `ValueError`.

    Returns:
        URL assinada para acesso ao arquivo.
    """
    return await asyncio.to_thread(_upload_sync, conteudo, blob_path, content_type, ttl)
