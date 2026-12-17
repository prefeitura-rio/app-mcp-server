"""CHATR-502 (grupo 4 do 148b): os `api_service` dos workflows não guardam `user_id`.

`DividaAtivaAPIService`, `IPTUAPIService`, `IPTUAPIServiceFake` e
`IPTUPixPageService` recebiam `user_id` no construtor (padrão "unknown") e o
guardavam em `self.user_id`, que o `@interceptor` lê (`args[0].user_id`) antes
do contexto de request. Um serviço construído sem usuário reportaria "unknown"
dentro de uma tool call que tem usuário. Agora os serviços não têm o parâmetro
nem o atributo, e o `user_id` do report vem de `get_user_id()`, no momento do
envio.

Aqui se prova, pelo caminho real e com só o HTTP trocado por um transporte em
memória (o destino é o `customer_whatsapp_number` que `send_error_to_interceptor`
receberia):

- Dívida Ativa: o workflow executado pelo LangGraph, o serviço, a tool
  `consultar_debitos` e o `internal_request` reportam o usuário da request;
- IPTU: o mesmo, pelo nó de inscrição e `get_imovel_info`;
- IPTU, Pix: o `IPTUPixPageService` que o `consultar_darm` constrói (sem
  usuário) leva o usuário da request ao report do encurtador;
- fora de uma request o report é "unknown", mesmo com `user_id` no estado do
  workflow: o estado é dado (chave de persistência), não fonte do report.

O guard AST de que os serviços não voltam a aceitar `user_id` está em
`src/tests/unit/utils/test_user_id_do_contexto_chatr498.py`.

Todos os ids e valores são sintéticos.
"""

import sys

import httpx
import pytest

import src.tools.multi_step_service.workflows.divida_ativa.api_service as da_api_service_mod
import src.tools.multi_step_service.workflows.iptu_pagamento.api.api_service as iptu_api_service_mod
import src.tools.multi_step_service.workflows.iptu_pagamento.iptu_workflow as iptu_workflow_mod
import src.tools.multi_step_service.workflows.iptu_pagamento.pix_page_service as pix_page_mod
import src.tools.utils as tools_utils_mod
import src.utils.short_url as short_url_mod
from src.middleware.request_context import contexto_de_request
from src.tools.multi_step_service.workflows.divida_ativa import (
    divida_ativa_workflow as da_workflow_mod,
)
from src.utils.http_client import InterceptedHTTPClient

USUARIO = "u-sintetico-chatr502"
USUARIO_DO_ESTADO = "u-sintetico-do-estado"
# Dados sintéticos, evidentemente falsos
INSCRICAO = "00000001"
IDENTIFICADOR_DA_CONSULTA = "00000000002"
URL_ASSINADA = "https://storage.sintetico.local/pagina-pix"

# O `DividaAtivaWorkflow.api_service` importa o serviço de dentro da função, e
# outros testes de `workflows/` trocam esses módulos em `sys.modules` sem
# restaurar. Guardar o módulo do import faz o teste usar o código real.
_MODULO_DO_SERVICO_DA = (
    "src.tools.multi_step_service.workflows.divida_ativa.api_service"
)


@pytest.fixture(autouse=True)
def modulo_real_do_servico_da(monkeypatch):
    monkeypatch.setitem(sys.modules, _MODULO_DO_SERVICO_DA, da_api_service_mod)


@pytest.fixture
def reportados(block_real_error_interceptor):
    """Os `customer_whatsapp_number` que chegariam ao interceptor, em ordem."""

    def usuarios() -> list[str]:
        return [
            chamada.kwargs["customer_whatsapp_number"]
            for chamada in block_real_error_interceptor.await_args_list
        ]

    return usuarios


def _transport_que_responde(status_code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="falha sintetica")

    return httpx.MockTransport(handler)


def _transport_que_falha():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("falha sintetica", request=request)

    return httpx.MockTransport(handler)


def _factory_com_transport(transport):
    """Fábrica que injeta o transporte no `InterceptedHTTPClient` real."""

    def factory(**kwargs):
        return InterceptedHTTPClient(transport=transport, **kwargs)

    return factory


def _estado(modulo_do_workflow, service_name: str):
    """`ServiceState` da classe que o próprio workflow usa.

    Importar `ServiceState` de `core.models` daria outra classe, conforme a
    ordem de coleta: `workflows/conftest.py` recarrega esse módulo por caminho
    e o `StateGraph` do workflow rejeita a instância de uma classe homônima.
    """
    return modulo_do_workflow.ServiceState(
        user_id=USUARIO_DO_ESTADO, service_name=service_name
    )


# ---------------------------------------------------------------------------
# Dívida Ativa: workflow -> serviço -> tool -> internal_request
# ---------------------------------------------------------------------------


@pytest.fixture
def pgm_fora_do_ar(monkeypatch):
    """O HTTP do `internal_request` (único ponto de saída) responde 503."""
    monkeypatch.setattr(
        tools_utils_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_responde(503)),
    )


@pytest.mark.asyncio
async def test_divida_ativa_reporta_o_usuario_da_request(pgm_fora_do_ar, reportados):
    workflow = da_workflow_mod.DividaAtivaWorkflow()

    with contexto_de_request({"user_id": USUARIO}, "r1"):
        estado = await workflow.execute(
            _estado(da_workflow_mod, "divida_ativa"),
            {"cpf_cnpj": IDENTIFICADOR_DA_CONSULTA},
        )

    # O serviço foi mesmo exercitado e a falha não derrubou o workflow
    assert estado.agent_response is not None
    # O do cliente HTTP e os dos `@interceptor` da tool e do `internal_request`
    assert len(reportados()) >= 2
    assert set(reportados()) == {USUARIO}


@pytest.mark.asyncio
async def test_divida_ativa_fora_de_uma_request_reporta_unknown(
    pgm_fora_do_ar, reportados
):
    """O `user_id` do estado do workflow não é fonte do report."""
    workflow = da_workflow_mod.DividaAtivaWorkflow()

    await workflow.execute(
        _estado(da_workflow_mod, "divida_ativa"),
        {"cpf_cnpj": IDENTIFICADOR_DA_CONSULTA},
    )

    assert len(reportados()) >= 2
    assert set(reportados()) == {"unknown"}


# ---------------------------------------------------------------------------
# IPTU: workflow -> serviço -> InterceptedHTTPClient
# ---------------------------------------------------------------------------


@pytest.fixture
def imovel_fora_do_ar(monkeypatch):
    """A consulta do imóvel não conecta, com o RSA e a URL neutralizados.

    Falha de transporte, e não 503: `get_imovel_info` não passa
    `error_status_codes`, então o cliente só reporta a exceção.
    """
    monkeypatch.delenv(iptu_workflow_mod.FAKE_API_ENV_VAR, raising=False)
    monkeypatch.setattr(
        iptu_api_service_mod.env, "WA_IPTU_URL", "https://imovel.sintetico.local/api"
    )
    monkeypatch.setattr(
        iptu_api_service_mod, "encrypt_token_rsa", lambda **_kwargs: "token-cifrado"
    )
    monkeypatch.setattr(
        iptu_api_service_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_falha()),
    )


@pytest.mark.asyncio
async def test_iptu_reporta_o_usuario_da_request(imovel_fora_do_ar, reportados):
    workflow = iptu_workflow_mod.IPTUWorkflow()

    with contexto_de_request({"user_id": USUARIO}, "r1"):
        estado = await workflow.execute(
            _estado(iptu_workflow_mod, "iptu_pagamento"),
            {"inscricao_imobiliaria": INSCRICAO},
        )

    # A API fora do ar não impede o fluxo: a inscrição é salva sem os dados
    assert estado.data["inscricao_imobiliaria"] == INSCRICAO
    assert reportados() == [USUARIO]


@pytest.mark.asyncio
async def test_iptu_fora_de_uma_request_reporta_unknown(imovel_fora_do_ar, reportados):
    """O `user_id` do estado do workflow não é fonte do report."""
    workflow = iptu_workflow_mod.IPTUWorkflow()

    await workflow.execute(
        _estado(iptu_workflow_mod, "iptu_pagamento"),
        {"inscricao_imobiliaria": INSCRICAO},
    )

    assert reportados() == ["unknown"]


# ---------------------------------------------------------------------------
# IPTU, Pix: o IPTUPixPageService que o consultar_darm constrói sem usuário
# ---------------------------------------------------------------------------


def _darm_com_pix() -> dict:
    return {
        "Cotas": [{"ncota": "01", "valor": "89,44"}],
        "Inscricao": INSCRICAO,
        "Exercicio": "2031",
        "NGuia": "00",
        "Tipo": "ORDINÁRIA",
        "DataVencimento": "30/04/2031",
        "ValorIPTUOriginal": "100,00",
        "ValorDARM": "89,44",
        "ValorDescCotaUnica": "0,00",
        "CreditoNotaCarioca": "0,00",
        "CreditoDECAD": "0,00",
        "CreditoIsencao": "0,00",
        "CreditoEmissao": "0,00",
        "ValorAPagar": "89,44",
        "SequenciaNumerica": "123.456 789",
        "ChavePix": "pix-sintetico",
        "QrCodePIX": "iVBORw0KGgo=",
        "DescricaoDARM": "DARM",
        "CodReceita": "310-7",
        "DesReceita": "RECEITA",
        "Endereco": None,
        "Nome": None,
    }


@pytest.fixture
def encurtador_fora_do_ar(monkeypatch):
    """Com a página Pix gravada, o encurtador responde 503 pelo HTTP real."""

    async def upload_que_funciona(**_kwargs):
        return URL_ASSINADA

    monkeypatch.setattr(pix_page_mod, "upload_to_gcs", upload_que_funciona)
    monkeypatch.setattr(
        short_url_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_responde(503)),
    )
    monkeypatch.setattr(short_url_mod.env, "SHORT_API_URL", "https://curto.sintetico")
    monkeypatch.setattr(short_url_mod.env, "SHORT_API_TOKEN", "token-sintetico")


@pytest.mark.asyncio
async def test_pix_do_iptu_reporta_o_usuario_da_request(
    monkeypatch, encurtador_fora_do_ar, reportados
):
    # Construído fora da request, como o serviço de um workflow que vive entre
    # a criação e o `execute`; sem usuário em lugar nenhum
    servico = iptu_api_service_mod.IPTUAPIService()

    async def resposta_da_api(endpoint, params, expect_json=True):
        assert endpoint == "ConsultarDARM"
        return _darm_com_pix()

    monkeypatch.setattr(servico, "_make_api_request", resposta_da_api)

    with contexto_de_request({"user_id": USUARIO}, "r1"):
        dados = await servico.consultar_darm(INSCRICAO, 2031, "00", ["01"])

    # O encurtador falhou e o cidadão recebe a signed URL crua
    assert dados.darm.pix_page_url == URL_ASSINADA
    assert reportados() == [USUARIO]
