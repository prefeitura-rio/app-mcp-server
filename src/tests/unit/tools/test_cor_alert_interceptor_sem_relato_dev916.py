"""
Testes da DEV-916: a falha que escapa de `create_cor_alert` (a tool
`report_incident`) não manda o relato nem o endereço do cidadão ao error
interceptor.

Antes, o `@interceptor` de `create_cor_alert` não passava `free_text_params`, e
`_build_input_body` copiava `description` e `address` crus no `input_body`. A
redação por padrão tira CPF, telefone e e-mail, não nome nem endereço escritos
no relato.

Invariantes cobertos aqui, com o envio real ao interceptor e conferindo o
report que sai:
- `description` e `address` viram `resumir_texto_livre` (tamanho e tipos de
  dado pessoal), por nome e por posição;
- `alert_type` e `severity` continuam com o valor, para o diagnóstico;
- o fluxo não muda: a exceção continua subindo com o mesmo tipo.
"""

import json

import httpx
import pytest

from src.tools import cor_alert_tools
from src.utils import error_interceptor
from src.utils.pii import resumir_texto_livre

# Capturado no import, antes do fixture autouse `block_real_error_interceptor`
# (src/tests/unit/conftest.py) trocar o atributo por um mock: o teste precisa
# do payload real que sairia do processo.
_real_send_error_to_interceptor = error_interceptor.send_error_to_interceptor

# Dados sintéticos.
USER_ID = "usuario-sintetico-dev916"
RELATO = "Agua no joelho na garagem, a Quimera Fictilia ficou ilhada no carro"
ENDERECO = "Rua Quimera Inventada 9182 casa dos fundos"
TRECHOS_PROIBIDOS = (
    "Quimera",
    "Fictilia",
    "Inventada",
    "9182",
    "fundos",
    "garagem",
    "ilhada",
)


class _CapturingTransport(httpx.AsyncBaseTransport):
    """Responde ao error interceptor e guarda os envios."""

    def __init__(self):
        self.requests = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return httpx.Response(200, json={"status": "ok"})


@pytest.fixture
def transport(monkeypatch):
    """Envio real ao interceptor, com o HTTP capturado em memória."""
    capturing = _CapturingTransport()
    monkeypatch.setattr(
        error_interceptor.env,
        "ERROR_INTERCEPTOR_URL",
        "https://test.interceptor.local/api",
    )
    monkeypatch.setattr(error_interceptor.env, "ERROR_INTERCEPTOR_TOKEN", "test-token")
    monkeypatch.setattr(
        error_interceptor,
        "send_error_to_interceptor",
        _real_send_error_to_interceptor,
    )

    class _AsyncClientCapturado(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = capturing
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _AsyncClientCapturado)
    return capturing


@pytest.fixture
def get_datetime_que_falha(monkeypatch):
    """O geocode não acha nada e `get_datetime()` falha: uma exceção fora dos
    `try/except` internos escapa de `create_cor_alert` e o decorator reporta."""

    async def _geocode_vazio(_address):
        return {}

    def _falha():
        raise RuntimeError("relogio indisponivel")

    monkeypatch.setattr(cor_alert_tools, "geocode_address", _geocode_vazio)
    monkeypatch.setattr(cor_alert_tools, "get_datetime", _falha)


@pytest.mark.asyncio
@pytest.mark.parametrize("por_nome", [True, False], ids=["por_nome", "por_posicao"])
async def test_create_cor_alert_excecao_que_escapa_nao_envia_relato_nem_endereco(
    transport, get_datetime_que_falha, por_nome
):
    with pytest.raises(RuntimeError, match="relogio indisponivel"):
        if por_nome:
            await cor_alert_tools.create_cor_alert(
                user_id=USER_ID,
                alert_type="alagamento",
                severity="critica",
                description=RELATO,
                address=ENDERECO,
            )
        else:
            await cor_alert_tools.create_cor_alert(
                USER_ID, "alagamento", "critica", RELATO, ENDERECO
            )

    (requisicao,) = transport.requests
    payload = json.loads(requisicao.content.decode("utf-8"))
    corpo = json.dumps(payload, ensure_ascii=False)
    for trecho in TRECHOS_PROIBIDOS:
        assert trecho not in corpo, f"relato ou endereço no report: {trecho!r}"

    assert "function=create_cor_alert" in payload["flowname"]
    assert "RuntimeError" in payload["error_response"]
    assert json.loads(payload["input_body"]) == {
        "user_id": USER_ID,
        "alert_type": "alagamento",
        "severity": "critica",
        "description": resumir_texto_livre(RELATO),
        "address": resumir_texto_livre(ENDERECO),
    }
