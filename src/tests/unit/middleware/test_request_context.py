"""Testes de `RequestContextMiddleware` (src/middleware/request_context.py).

O middleware publica `user_id` e `request_id` da tool call em `ContextVar`s
(CHATR-148). Os testes cobrem: a extração do `user_id` (que migrou da
extração própria do tracing), o `request_id`, o reset em sucesso e em
exceção, o isolamento entre chamadas concorrentes, a travessia do executor e o
caminho completo por um `FastMCP` real. Todos os ids são sintéticos.
"""

import asyncio
import types

import pytest
from fastmcp import Client, FastMCP
from mcp.types import CallToolRequestParams

from src.middleware.request_context import (
    UNKNOWN_USER_ID,
    RequestContextMiddleware,
    get_request_id,
    get_user_id,
)
from src.utils.executor import run_in_executor_with_context


def _contexto(arguments, fastmcp_context=None):
    message = CallToolRequestParams(name="tool_sintetica", arguments=arguments)
    return types.SimpleNamespace(message=message, fastmcp_context=fastmcp_context)


class _FastMCPContext:
    """Dublê de `fastmcp.Context`: só o `request_id` interessa."""

    def __init__(self, request_id=None, erro=None):
        self._request_id = request_id
        self._erro = erro

    @property
    def request_id(self):
        if self._erro is not None:
            raise self._erro
        return self._request_id


async def _ver_contexto(middleware, contexto):
    """Roda o middleware e devolve o que um `call_next` enxergou lá dentro."""
    visto = {}

    async def _call_next(_ctx):
        visto["user_id"] = get_user_id()
        visto["request_id"] = get_request_id()
        return "ok"

    resultado = await middleware.on_call_tool(contexto, _call_next)
    assert resultado == "ok"
    return visto


# ---------------------------------------------------------------------------
# Fora de uma chamada
# ---------------------------------------------------------------------------


def test_sem_middleware_os_acessores_devolvem_o_padrao():
    assert get_user_id() == UNKNOWN_USER_ID == "unknown"
    assert get_request_id() is None


# ---------------------------------------------------------------------------
# user_id: mesma extração best-effort que o tracing fazia
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argumentos,esperado",
    [
        (None, "unknown"),
        ({}, "unknown"),
        ({"user_id": ""}, "unknown"),
        ({"user_id": None}, "unknown"),
        ({"outro": "x"}, "unknown"),
        ({"user_id": "usuario-sintetico-001"}, "usuario-sintetico-001"),
        ({"user_id": 123}, "123"),
    ],
)
async def test_user_id_vem_dos_argumentos_da_tool(argumentos, esperado):
    visto = await _ver_contexto(RequestContextMiddleware(), _contexto(argumentos))

    assert visto["user_id"] == esperado


# ---------------------------------------------------------------------------
# request_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_id_vem_do_contexto_do_fastmcp():
    contexto = _contexto({}, fastmcp_context=_FastMCPContext(request_id=42))

    visto = await _ver_contexto(RequestContextMiddleware(), contexto)

    assert visto["request_id"] == "42"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fastmcp_context",
    [
        None,
        _FastMCPContext(erro=RuntimeError("sem request_context")),
    ],
    ids=["sem-contexto-do-fastmcp", "sessao-nao-estabelecida"],
)
async def test_request_id_gerado_quando_o_fastmcp_nao_o_tem(fastmcp_context):
    """Chamada em processo, sem sessão MCP: o `request_id` do FastMCP levanta."""
    contexto = _contexto({}, fastmcp_context=fastmcp_context)

    primeiro = await _ver_contexto(RequestContextMiddleware(), contexto)
    segundo = await _ver_contexto(RequestContextMiddleware(), contexto)

    assert len(primeiro["request_id"]) == 32
    assert primeiro["request_id"] != segundo["request_id"]


# ---------------------------------------------------------------------------
# Escopo: seta e reseta
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_contexto_e_resetado_depois_da_chamada():
    contexto = _contexto({"user_id": "usuario-sintetico-001"})

    visto = await _ver_contexto(RequestContextMiddleware(), contexto)

    assert visto["user_id"] == "usuario-sintetico-001"
    assert get_user_id() == UNKNOWN_USER_ID
    assert get_request_id() is None


@pytest.mark.asyncio
async def test_contexto_e_resetado_quando_a_tool_levanta():
    contexto = _contexto({"user_id": "usuario-sintetico-001"})
    dentro = {}

    async def _call_next(_ctx):
        dentro["user_id"] = get_user_id()
        raise RuntimeError("tool quebrou")

    with pytest.raises(RuntimeError, match="tool quebrou"):
        await RequestContextMiddleware().on_call_tool(contexto, _call_next)

    assert dentro["user_id"] == "usuario-sintetico-001"
    assert get_user_id() == UNKNOWN_USER_ID
    assert get_request_id() is None


@pytest.mark.asyncio
async def test_chamada_aninhada_restaura_o_contexto_da_externa():
    """O reset é por token: a chamada interna devolve o valor da externa."""
    middleware = RequestContextMiddleware()
    externa = _contexto({"user_id": "usuario-externo"})
    interna = _contexto({"user_id": "usuario-interno"})
    visto = []

    async def _na_interna(_ctx):
        visto.append(("interna", get_user_id()))
        return "ok"

    async def _na_externa(_ctx):
        visto.append(("externa-antes", get_user_id()))
        await middleware.on_call_tool(interna, _na_interna)
        visto.append(("externa-depois", get_user_id()))
        return "ok"

    await middleware.on_call_tool(externa, _na_externa)

    assert visto == [
        ("externa-antes", "usuario-externo"),
        ("interna", "usuario-interno"),
        ("externa-depois", "usuario-externo"),
    ]


@pytest.mark.asyncio
async def test_contexto_nao_vaza_entre_chamadas_concorrentes():
    """Duas chamadas em voo ao mesmo tempo, cada uma com o próprio usuário."""
    middleware = RequestContextMiddleware()
    ambas_dentro = asyncio.Event()
    dentro = 0

    async def _call_next(_ctx):
        nonlocal dentro
        dentro += 1
        if dentro == 2:
            ambas_dentro.set()
        # Só segue quando as duas já setaram o contexto: se ele fosse
        # compartilhado, a segunda sobrescreveria a primeira aqui.
        await asyncio.wait_for(ambas_dentro.wait(), timeout=5)
        await asyncio.sleep(0)
        return get_user_id(), get_request_id()

    async def _chamar(user_id):
        contexto = _contexto(
            {"user_id": user_id},
            fastmcp_context=_FastMCPContext(request_id=f"req-{user_id}"),
        )
        return await middleware.on_call_tool(contexto, _call_next)

    a, b = await asyncio.gather(_chamar("usuario-a"), _chamar("usuario-b"))

    assert a == ("usuario-a", "req-usuario-a")
    assert b == ("usuario-b", "req-usuario-b")
    assert get_user_id() == UNKNOWN_USER_ID


# ---------------------------------------------------------------------------
# Caminho completo: FastMCP real, cliente em memória
# ---------------------------------------------------------------------------


def _servidor() -> FastMCP:
    mcp = FastMCP("teste-chatr-148", middleware=[RequestContextMiddleware()])
    barreira = {"dentro": 0, "todas": asyncio.Event()}

    @mcp.tool
    async def quem_sou(user_id: str) -> dict:
        return {"user_id": get_user_id(), "request_id": get_request_id()}

    @mcp.tool
    async def quem_sou_no_executor(user_id: str) -> dict:
        loop = asyncio.get_running_loop()
        na_thread = await run_in_executor_with_context(
            loop, None, lambda: (get_user_id(), get_request_id())
        )
        return {
            "no_loop": [get_user_id(), get_request_id()],
            "na_thread": list(na_thread),
        }

    @mcp.tool
    async def quem_sou_em_paralelo(user_id: str) -> dict:
        barreira["dentro"] += 1
        if barreira["dentro"] == 2:
            barreira["todas"].set()
        await asyncio.wait_for(barreira["todas"].wait(), timeout=5)
        return {"user_id": get_user_id(), "request_id": get_request_id()}

    @mcp.tool
    async def sem_user_id() -> dict:
        return {"user_id": get_user_id()}

    return mcp


@pytest.mark.asyncio
async def test_tool_enxerga_user_id_e_request_id_do_request():
    async with Client(_servidor()) as client:
        resultado = await client.call_tool("quem_sou", {"user_id": "usuario-001"})

    assert resultado.data["user_id"] == "usuario-001"
    # O id JSON-RPC da requisição, que o cliente em memória numera.
    assert resultado.data["request_id"]
    assert get_user_id() == UNKNOWN_USER_ID


@pytest.mark.asyncio
async def test_tool_sem_user_id_enxerga_unknown():
    async with Client(_servidor()) as client:
        resultado = await client.call_tool("sem_user_id", {})

    assert resultado.data == {"user_id": UNKNOWN_USER_ID}


@pytest.mark.asyncio
async def test_chamada_direta_ao_servidor_gera_o_request_id():
    """`mcp.call_tool` em processo não tem sessão: cai no id gerado."""
    resultado = await _servidor().call_tool("quem_sou", {"user_id": "usuario-001"})

    dados = resultado.structured_content
    assert dados["user_id"] == "usuario-001"
    assert len(dados["request_id"]) == 32


@pytest.mark.asyncio
async def test_contexto_atravessa_o_executor_numa_tool_real():
    async with Client(_servidor()) as client:
        resultado = await client.call_tool(
            "quem_sou_no_executor", {"user_id": "usuario-001"}
        )

    assert resultado.data["no_loop"][0] == "usuario-001"
    assert resultado.data["na_thread"] == resultado.data["no_loop"]


@pytest.mark.asyncio
async def test_chamadas_concorrentes_pelo_servidor_nao_se_misturam():
    async with Client(_servidor()) as client:
        a, b = await asyncio.gather(
            client.call_tool("quem_sou_em_paralelo", {"user_id": "usuario-a"}),
            client.call_tool("quem_sou_em_paralelo", {"user_id": "usuario-b"}),
        )

    assert a.data["user_id"] == "usuario-a"
    assert b.data["user_id"] == "usuario-b"
    assert a.data["request_id"] != b.data["request_id"]
