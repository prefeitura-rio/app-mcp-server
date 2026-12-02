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
import json

import google.auth
import google.auth.transport.requests
from google.cloud import storage
from google.oauth2 import service_account

from src.config import env

# Teto de validade de uma signed URL V4, a do modo `adc`. A V2 do modo `key`
# não tem teto, mas um TTL acima disto só funcionaria até a troca de modo.
MAX_SIGNED_URL_TTL = dt.timedelta(days=7)


def _modo_adc() -> bool:
    """`GOOGLE_AUTH_MODE=adc` (INFRAVPIA-927). `getattr` por causa dos stubs."""
    return getattr(env, "GOOGLE_AUTH_MODE", "key") == "adc"


def get_credentials_from_env() -> service_account.Credentials:
    """Credenciais da service account de workflows, guardada em base64."""
    info: dict = json.loads(base64.b64decode(env.WORKFLOWS_GCP_SERVICE_ACCOUNT))
    return service_account.Credentials.from_service_account_info(info)


def get_adc_credentials():
    """Application Default Credentials: no GKE, a service account do pod."""
    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    return credentials


def get_workflows_bucket(credentials=None):
    """Bucket onde ficam os arquivos temporários dos workflows.

    Sem `credentials`, usa a chave de `WORKFLOWS_GCP_SERVICE_ACCOUNT` (modo
    `key`). No modo `adc`, quem chama passa as credenciais, porque precisa
    delas de novo para assinar a URL.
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
    bucket = get_workflows_bucket(credentials)
    blob = bucket.blob(blob_path)
    blob.upload_from_string(conteudo, content_type=content_type)
    # Sem chave privada no pod, a assinatura sai pelo `signBlob` do IAM: a
    # biblioteca faz isso quando recebe e-mail e access token. O refresh vem
    # antes porque é ele que preenche o token e, nas credenciais do metadata
    # server, troca o e-mail "default" pelo da service account.
    credentials.refresh(google.auth.transport.requests.Request())
    return blob.generate_signed_url(
        version="v4",
        expiration=ttl,
        method="GET",
        service_account_email=credentials.service_account_email,
        access_token=credentials.token,
    )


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
