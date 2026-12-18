"""CHATR-505: `internal_request` aceita o prazo de quem chama.

O default continua 600s, para nenhum outro chamador mudar de comportamento.
"""

import httpx
import pytest

from src.tools import utils


class _ClienteFalso:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def post(self, url, **kwargs):
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def prazos(monkeypatch):
    monkeypatch.setattr(utils.env, "CHATBOT_INTEGRATIONS_URL", "https://relay.local")
    monkeypatch.setattr(utils.env, "CHATBOT_INTEGRATIONS_KEY", "chave-sintetica")
    recebidos = []

    def cliente(**kwargs):
        recebidos.append(kwargs["timeout"])
        return _ClienteFalso()

    monkeypatch.setattr(utils, "InterceptedHTTPClient", cliente)
    return recebidos


@pytest.mark.asyncio
async def test_sem_prazo_continua_com_600s(prazos):
    assert await utils.internal_request("https://pgm.local/x", method="POST") == {
        "ok": True
    }
    assert prazos == [600.0]


@pytest.mark.asyncio
async def test_prazo_de_quem_chama_chega_ao_cliente(prazos):
    prazo = httpx.Timeout(12.0, connect=5.0)

    await utils.internal_request("https://pgm.local/x", method="POST", timeout=prazo)

    assert prazos == [prazo]
