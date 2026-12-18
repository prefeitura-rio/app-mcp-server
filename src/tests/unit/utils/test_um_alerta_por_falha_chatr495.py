"""CHATR-495 PR1: uma falha gera um alerta só.

Antes, a mesma exceção subia por várias camadas que reportam (o
`InterceptedHTTPClient` e um ou mais `@interceptor`), e cada uma mandava o seu.
No incidente do relay da PGM, em dezembro/2026, cada falha eram 3 alertas.

Invariantes:
- quem reporta marca a exceção, e o `@interceptor` de cima não repete;
- a marca só entra se o envio foi aceito: se foi recusado, a camada de cima tenta
  (a falha do POST em background fica só no log);
- a exceção que substitui uma já reportada herda a marca por `herdar_reporte`;
- uma falha diferente, levantada enquanto se trata a primeira, tem o seu alerta;
- na PGM quem reporta é só o `pgm_api`, inclusive os timeouts que ele responde
  sem levantar, e nada é reportado se a renovação do token salvou a consulta.

Dados sintéticos.
"""

import asyncio
import json

import httpx
import pytest

from src.middleware.request_context import contexto_de_request
from src.tools import divida_ativa
from src.tools.multi_step_service.workflows.poda_de_arvore.api import (
    api_service as poda_mod,
)
from src.utils import error_interceptor, rmi_oauth2
from src.utils.error_interceptor import herdar_reporte, interceptor
from src.utils.http_client import InterceptedHTTPClient
from src.utils.tool_errors import JA_REPORTADA

URL = "https://api.sintetica.local/recurso"
USUARIO = "u-sintetico-chatr495"


@pytest.fixture
def flows(block_real_error_interceptor):
    """Os `flowname` que chegariam ao interceptor, em ordem."""
    return lambda: [
        c.kwargs["flowname"] for c in block_real_error_interceptor.await_args_list
    ]


def _cliente(falha=httpx.ConnectError, sync=False, **kwargs):
    def handler(request):
        raise falha("falha sintetica", request=request)

    kwargs.setdefault("source", {"source": "mcp", "tool": "cliente"})
    return InterceptedHTTPClient(
        sync=sync, transport=httpx.MockTransport(handler), **kwargs
    )


# ---------------------------------------------------------------------------
# Camadas empilhadas
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "falha", [httpx.ConnectError, httpx.ReadTimeout, httpx.ReadError]
)
async def test_cliente_e_dois_decorators_geram_um_alerta(flows, falha):
    @interceptor(source={"tool": "dentro"})
    async def dentro():
        async with _cliente(falha) as client:
            await client.get(URL)

    @interceptor(source={"tool": "fora"})
    async def fora():
        await dentro()

    with pytest.raises(falha):
        await fora()

    assert flows() == ["source=mcp | tool=cliente"]


@pytest.mark.asyncio
async def test_decorators_empilhados_geram_um_alerta(flows):
    """O caso do `google_search`: um `TypeError` chegava duas vezes."""

    @interceptor(source={"tool": "dentro"})
    async def dentro():
        raise TypeError("falha sintetica")

    @interceptor(source={"tool": "fora"})
    async def fora():
        await dentro()

    with pytest.raises(TypeError):
        await fora()

    assert flows() == ["tool=dentro | function=dentro"]


def _empilhado_sync():
    @interceptor(source={"tool": "dentro"})
    def dentro():
        raise ValueError("falha sintetica")

    @interceptor(source={"tool": "fora"})
    def fora():
        dentro()

    return fora


def test_decorators_sincronos_fora_de_uma_loop(flows):
    with pytest.raises(ValueError):
        _empilhado_sync()()

    assert flows() == ["tool=dentro | function=dentro"]


@pytest.mark.asyncio
async def test_decorators_sincronos_dentro_de_uma_loop(flows):
    with pytest.raises(ValueError):
        _empilhado_sync()()
    await asyncio.sleep(0.01)

    assert flows() == ["tool=dentro | function=dentro"]


def _cliente_sync_decorado(falha):
    @interceptor(source={"tool": "fora"})
    def fora():
        with _cliente(falha, sync=True) as client:
            client.get_sync(URL)

    return fora


@pytest.mark.parametrize(
    "falha", [httpx.ConnectError, httpx.ReadTimeout, httpx.ReadError]
)
def test_cliente_sincrono_fora_de_uma_loop(flows, falha):
    with pytest.raises(falha):
        _cliente_sync_decorado(falha)()

    assert flows() == ["source=mcp | tool=cliente"]


@pytest.mark.asyncio
async def test_cliente_sincrono_dentro_de_uma_loop(flows):
    with pytest.raises(httpx.ConnectError):
        _cliente_sync_decorado(httpx.ConnectError)()
    # A marca já entrou, então o report não pode se perder: a task é rastreada.
    assert len(error_interceptor._pending_interceptor_tasks) == 1
    await asyncio.sleep(0.01)

    assert flows() == ["source=mcp | tool=cliente"]


@pytest.mark.asyncio
async def test_cliente_sincrono_numa_thread_e_decorator_async(flows):
    """Como nos equipamentos: o geocode roda no executor e a falha volta."""

    def geocode():
        with _cliente(sync=True) as client:
            client.get_sync(URL)

    @interceptor(source={"tool": "fora"})
    async def fora():
        await asyncio.to_thread(geocode)

    with pytest.raises(httpx.ConnectError):
        await fora()

    assert flows() == ["source=mcp | tool=cliente"]


# ---------------------------------------------------------------------------
# Nenhuma falha fica sem alerta
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_envio_recusado_deixa_a_camada_de_cima_reportar(
    flows, block_real_error_interceptor
):
    block_real_error_interceptor.side_effect = [False, False, True]

    @interceptor(source={"tool": "dentro"})
    async def dentro():
        async with _cliente() as client:
            await client.get(URL)

    @interceptor(source={"tool": "fora"})
    async def fora():
        await dentro()

    with pytest.raises(httpx.ConnectError):
        await fora()

    assert len(flows()) == 3


@pytest.mark.parametrize("camada", ["cliente", "decorator"])
def test_envio_sincrono_recusado_deixa_a_camada_de_cima_reportar(
    flows, block_real_error_interceptor, camada
):
    block_real_error_interceptor.side_effect = [False, True]

    with pytest.raises((httpx.ConnectError, ValueError)):
        if camada == "cliente":
            _cliente_sync_decorado(httpx.ConnectError)()
        else:
            _empilhado_sync()()

    assert len(flows()) == 2


@pytest.mark.asyncio
async def test_cliente_sem_interceptar_deixa_o_decorator_reportar(flows):
    @interceptor(source={"tool": "fora"})
    async def fora():
        async with _cliente() as client:
            await client.get(URL, intercept_errors=False)

    with pytest.raises(httpx.ConnectError):
        await fora()

    assert flows() == ["tool=fora | function=fora"]


@pytest.mark.asyncio
async def test_falha_nova_no_tratamento_da_primeira_tem_o_seu_alerta(flows):
    @interceptor(source={"tool": "fora"})
    async def fora():
        try:
            async with _cliente() as client:
                await client.get(URL)
        except httpx.ConnectError:
            raise KeyError("bug no fallback")

    with pytest.raises(KeyError):
        await fora()

    assert flows() == ["source=mcp | tool=cliente", "tool=fora | function=fora"]


class _SemMarca(Exception):
    def __setattr__(self, nome, valor):
        if nome == JA_REPORTADA:
            raise AttributeError(nome)
        super().__setattr__(nome, valor)


@pytest.mark.asyncio
async def test_excecao_que_nao_aceita_marca_sobe_igual(flows):
    """Marcar nunca troca a exceção original; na pior hipótese, um alerta a mais."""

    def handler(_request):
        raise _SemMarca("falha sintetica")

    @interceptor(source={"tool": "fora"})
    async def fora():
        async with InterceptedHTTPClient(
            source={"tool": "cliente"}, transport=httpx.MockTransport(handler)
        ) as client:
            await client.get(URL)

    with pytest.raises(_SemMarca):
        await fora()

    assert flows() == ["tool=cliente", "tool=fora | function=fora"]


# ---------------------------------------------------------------------------
# Exceção trocada no caminho
# ---------------------------------------------------------------------------


def test_herdar_reporte_so_passa_a_marca_que_existe(flows):
    original = ValueError("original")

    @interceptor(source={"tool": "dentro"})
    def dentro():
        raise original

    @interceptor(source={"tool": "fora"})
    def relanca(causa):
        raise herdar_reporte(RuntimeError("trocada"), causa)

    with pytest.raises(RuntimeError):
        relanca(original)
    assert flows() == ["tool=fora | function=relanca"]

    with pytest.raises(ValueError):
        dentro()
    with pytest.raises(RuntimeError):
        relanca(original)
    assert flows() == ["tool=fora | function=relanca", "tool=dentro | function=dentro"]


@pytest.mark.asyncio
async def test_token_do_rmi_fora_do_ar_gera_um_alerta(monkeypatch, flows):
    for nome in (
        "RMI_OAUTH_ISSUER",
        "RMI_OAUTH_CLIENT_ID",
        "RMI_OAUTH_CLIENT_SECRET",
    ):
        monkeypatch.setattr(rmi_oauth2, nome, "https://sso.sintetico.local")
    monkeypatch.setattr(
        rmi_oauth2, "InterceptedHTTPClient", lambda **kw: _cliente(source=kw["source"])
    )

    @interceptor(source={"tool": "memory"})
    async def tool_de_memoria():
        await rmi_oauth2.OAuth2TokenManager().get_access_token()

    with pytest.raises(Exception, match="OAuth2 token request failed"):
        await tool_de_memoria()

    assert flows() == ["source=mcp | tool=oauth2 | function=_request_token"]


@pytest.mark.asyncio
async def test_cadastro_da_poda_fora_do_ar_gera_um_alerta(monkeypatch, flows):
    monkeypatch.setattr(
        poda_mod, "InterceptedHTTPClient", lambda **kw: _cliente(source=kw["source"])
    )

    with pytest.raises(Exception, match="Failed to get user info: ConnectError"):
        await poda_mod.SGRCAPIService().get_user_info("cpf-sintetico")

    assert len(flows()) == 1


# ---------------------------------------------------------------------------
# PGM: só o `pgm_api` reporta
# ---------------------------------------------------------------------------

ENDPOINT = "v2/cdas/dividas-contribuinte"
CONSUMIDOR = "consultar-dividas-contribuinte"
FLOW_DA_PGM = "source=mcp | tool=divida_ativa | function=pgm_api"


def _relay(monkeypatch, *respostas):
    """Troca o `internal_request`; exceção é levantada, função é aguardada."""
    fila = list(respostas)

    async def internal_request(**_kwargs):
        resposta = fila.pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        return await resposta() if callable(resposta) else resposta

    monkeypatch.setattr(divida_ativa, "internal_request", internal_request)
    return fila


@pytest.mark.asyncio
async def test_consulta_com_relay_fora_gera_um_alerta(
    monkeypatch, flows, block_real_error_interceptor
):
    """Critério do card, pela tool inteira: uma falha do relay, um envio."""
    _relay(monkeypatch, {"access_token": "t"}, httpx.ConnectError("relay fora"))

    with contexto_de_request({"user_id": USUARIO}, "r1"):
        resposta = await divida_ativa.consultar_debitos(
            {
                "consulta_debitos": "inscricaoImobiliaria",
                "inscricaoImobiliaria": "00000001",
            }
        )

    assert resposta["api_resposta_sucesso"] is False
    assert flows() == [FLOW_DA_PGM]
    enviado = block_real_error_interceptor.await_args.kwargs
    assert enviado["customer_whatsapp_number"] == USUARIO


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "falha, tipo",
    [
        (httpx.ReadTimeout(""), "ReadTimeout"),
        (TimeoutError("Gateway timeout"), "TimeoutError"),
        (RuntimeError("request timeout no relay"), "RuntimeError"),
    ],
)
async def test_timeout_respondido_pelo_pgm_api_gera_um_alerta(
    monkeypatch, flows, block_real_error_interceptor, falha, tipo
):
    _relay(monkeypatch, {"access_token": "t"}, falha)

    with contexto_de_request({"user_id": USUARIO}, "r1"):
        resposta = await divida_ativa.pgm_api(ENDPOINT, CONSUMIDOR, {"cda": "x"})

    assert resposta["erro"] is True
    assert flows() == [FLOW_DA_PGM]
    enviado = block_real_error_interceptor.await_args.kwargs
    assert enviado["customer_whatsapp_number"] == USUARIO
    assert enviado["api_endpoint"] == f"internal://{tipo}"
    assert enviado["http_status_code"] == 408
    assert enviado["input_body"]["fase"] == "consulta"
    # `ReadTimeout("")` tem mensagem vazia: o alerta leva o tipo no lugar.
    assert (str(falha) or tipo) in enviado["error_message"]


@pytest.mark.asyncio
async def test_pgm_com_envio_recusado_deixa_o_decorator_reportar(
    monkeypatch, flows, block_real_error_interceptor
):
    block_real_error_interceptor.side_effect = [False, True]
    _relay(monkeypatch, httpx.ConnectError("relay fora"))

    with pytest.raises(httpx.ConnectError):
        await divida_ativa.pgm_api(ENDPOINT, CONSUMIDOR, {})

    assert flows() == [FLOW_DA_PGM, FLOW_DA_PGM]


@pytest.mark.asyncio
async def test_rede_de_seguranca_do_orcamento_gera_um_alerta(monkeypatch, flows):
    """Antes do CHATR-495 este corte não gerava alerta: o `asyncio.timeout`
    cancela o `internal_request`, e cancelamento não é `Exception`."""
    monkeypatch.setattr(divida_ativa.env, "PGM_TOTAL_BUDGET_SECONDS", 0.02)
    monkeypatch.setattr(divida_ativa, "_PGM_FOLGA_S", 0.02)

    async def conta_gotas():
        await asyncio.sleep(5)

    _relay(monkeypatch, conta_gotas)

    assert (await divida_ativa.pgm_api(ENDPOINT, CONSUMIDOR, {}))["erro"] is True
    assert flows() == [FLOW_DA_PGM]


@pytest.mark.asyncio
async def test_orcamento_esgotado_antes_da_consulta_gera_um_alerta(monkeypatch, flows):
    """Também era mudo: o `TimeoutError` nasce no `pgm_api`, fora do relay."""
    monkeypatch.setattr(divida_ativa.env, "PGM_TOTAL_BUDGET_SECONDS", 0.02)

    async def token_lento():
        await asyncio.sleep(0.05)
        return {"access_token": "t"}

    fila = _relay(monkeypatch, token_lento, {"success": True, "data": {}})

    assert (await divida_ativa.pgm_api(ENDPOINT, CONSUMIDOR, {}))["erro"] is True
    assert len(fila) == 1  # a consulta não chegou a ser feita
    assert flows() == [FLOW_DA_PGM]


@pytest.mark.asyncio
@pytest.mark.parametrize("segunda_falha", [False, True])
async def test_renovacao_do_token_so_alerta_se_nao_resolver(
    monkeypatch, flows, segunda_falha
):
    """Corpo que não é JSON com um token do cache: renova e repete (CHATR-496)."""
    tokens = [("velho", True), ("novo", False)]

    async def obter_token(*_args, **_kwargs):
        return tokens.pop(0)

    async def invalidar_token(*_args):
        return None

    monkeypatch.setattr(divida_ativa, "obter_token", obter_token)
    monkeypatch.setattr(divida_ativa, "invalidar_token", invalidar_token)
    nao_json = json.JSONDecodeError("inválido", "", 0)
    boa = {"success": True, "data": {"ok": True}}
    _relay(
        monkeypatch,
        nao_json,
        json.JSONDecodeError("inválido", "", 0) if segunda_falha else boa,
    )

    if segunda_falha:
        with pytest.raises(json.JSONDecodeError):
            await divida_ativa.pgm_api(ENDPOINT, CONSUMIDOR, {})
        assert flows() == [FLOW_DA_PGM]
    else:
        assert await divida_ativa.pgm_api(ENDPOINT, CONSUMIDOR, {}) == {"ok": True}
        assert flows() == []
