"""Smoke test do factory da aplicação (`src/app.py`).

`create_app()` é o caminho que monta o servidor MCP de produção e registra as
tools, mas estava com 0% de cobertura: nenhum teste importava `src.app`
(`test_main.py` o substitui por um stub de propósito, para testar o entrypoint
isoladamente). Na prática, uma tool sumir do registro ou um import quebrar em
`src/app.py` passaria pelo CI inteiro sem ninguém notar.

O objetivo não é cobertura de linha e sim travar o contrato de inicialização.

Duas coisas aqui precisam ser independentes de ambiente, porque `src/app.py`
se comporta de forma diferente conforme as variáveis de ambiente:

- `EXCLUDED_TOOLS` vem do ambiente e muda de máquina para máquina; no CI,
  vem vazia. Por isso o teste afirma
  `registradas == catálogo - excluídas`, não uma lista fixa.
- `IS_LOCAL` decide entre **duas implementações distintas** de `FastMCP`:
  `mcp.server.fastmcp` (SDK) quando local, `fastmcp` (pacote) em produção. As
  duas guardam as rotas em atributos privados de nomes diferentes, então o
  teste constrói o app ASGI pela API pública e lê as rotas de lá — o que
  também é mais forte: valida que a rota é de fato servida, não que consta de
  uma lista interna.
"""

import asyncio
import importlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest

from src.config.env import EXCLUDED_TOOLS
from src.health import state as health_state


# Catálogo completo, travado de propósito: uma tool a mais ou a menos precisa
# ser decisão consciente de quem mexe, não efeito colateral silencioso. Inclui
# as excluíveis — o que cada ambiente registra é este conjunto menos
# `EXCLUDED_TOOLS`.
TOOL_CATALOG = {
    "calculator_add",
    "calculator_divide",
    "calculator_multiply",
    "calculator_power",
    "calculator_subtract",
    "equipments_by_address",
    "equipments_instructions",
    "get_user_memory",
    "google_search",
    "multi_step_service",
    "report_incident",
    "rock_in_rio_lineup",
    "time_current",
    "upsert_user_memory",
}


@pytest.fixture
def app_module():
    """Importa `src.app` num `sys.modules` limpo e devolve o original no fim.

    Duas coisas precisam ser isoladas:

    1. `src/tests/unit/workflows/conftest.py` instala stubs permanentes de
       `src.tools.multi_step_service.*` em `sys.modules` no momento da coleta.
       Se este teste rodar depois disso, `src.app` importa os stubs vazios e
       quebra. Purgar `src.*` antes do import elimina a dependência de ordem em
       vez de torcer pela ordem alfabética.
    2. `create_app()` chama `set_ready(True)` no fim. Sem restaurar, este
       módulo influenciaria os testes de `/health/ready`, que dependem do
       estado inicial `False`.

    O snapshot é devolvido no teardown, então os módulos que os outros testes
    já têm em mãos continuam sendo os mesmos objetos.
    """
    ready_antes = health_state.is_ready()
    snapshot = {
        name: mod for name, mod in sys.modules.items() if name.startswith("src")
    }

    for name in list(sys.modules):
        if name.startswith("src"):
            del sys.modules[name]

    try:
        yield importlib.import_module("src.app")
    finally:
        for name in list(sys.modules):
            if name.startswith("src"):
                del sys.modules[name]
        sys.modules.update(snapshot)
        health_state.set_ready(ready_antes)


def _registered_tool_names(mcp) -> set:
    """Nomes das tools pela API pública.

    `list_tools()` existe nas duas árvores (`fastmcp` e SDK `mcp`) e devolve
    uma lista de objetos com `.name`. O fastmcp 3 removeu o `_tool_manager`.
    """
    return {tool.name for tool in asyncio.run(mcp.list_tools())}


def _registered_tool(mcp, name: str):
    """Objeto da tool: `get_tool` no `fastmcp` 3; `_tool_manager` no SDK `mcp`."""
    getter = getattr(mcp, "get_tool", None)
    if getter is not None:
        tool = asyncio.run(getter(name))
    else:
        tool = mcp._tool_manager.get_tool(name)
    assert tool is not None, f"tool {name!r} não registrada"
    return tool


def _served_route_paths(mcp) -> set:
    """Rotas que o app ASGI realmente serve.

    `http_app` é o nome no pacote `fastmcp`; `streamable_http_app`, no SDK
    `mcp`. Ver o docstring do módulo sobre por que as duas implementações
    coexistem.
    """
    builder = getattr(mcp, "http_app", None) or getattr(
        mcp, "streamable_http_app", None
    )
    assert builder is not None, (
        f"{type(mcp).__module__}.{type(mcp).__name__} não expõe nem `http_app` "
        "nem `streamable_http_app`"
    )
    return {route.path for route in builder().routes if hasattr(route, "path")}


def _expected_tools() -> set:
    return TOOL_CATALOG - set(EXCLUDED_TOOLS)


def test_excluded_tools_belong_to_the_catalog():
    """`EXCLUDED_TOOLS` com um nome que não existe é engano silencioso.

    Excluir `google_serach` por typo não dá erro nenhum: a tool continua
    registrada e quem configurou acha que desligou.
    """
    assert set(EXCLUDED_TOOLS) <= TOOL_CATALOG, (
        f"nomes fora do catálogo: {sorted(set(EXCLUDED_TOOLS) - TOOL_CATALOG)}"
    )


def test_create_app_registers_expected_tools(app_module):
    assert _registered_tool_names(app_module.create_app()) == _expected_tools()


def test_module_level_instance_matches_factory(app_module):
    """`mcp = create_app()` no topo do módulo é o que `src/main.py` serve."""
    assert _registered_tool_names(app_module.mcp) == _expected_tools()


def test_excluded_tools_are_not_registered(app_module):
    """`EXCLUDED_TOOLS` precisa realmente barrar o registro."""
    registradas = _registered_tool_names(app_module.create_app())
    for excluida in EXCLUDED_TOOLS:
        assert excluida not in registradas


def test_divida_ativa_http_routes_are_served(app_module):
    """v1 (deprecated) e v2 precisam coexistir enquanto os clientes migram."""
    paths = _served_route_paths(app_module.create_app())

    assert "/consulta_debitos" in paths
    assert "/emitir_guia" in paths
    assert "/emitir_guia_regularizacao" in paths
    assert "/v2/emitir_guia" in paths
    assert "/v2/emitir_guia_regularizacao" in paths


def test_health_routes_are_served(app_module):
    """`/health/ready` é o que o Kubernetes consulta; sumir dele derruba o deploy."""
    paths = _served_route_paths(app_module.create_app())

    assert "/health" in paths
    assert "/health/ready" in paths
    assert "/health/detail" in paths


def test_mcp_endpoint_is_served(app_module):
    """`/mcp` é o endpoint do protocolo — é o serviço inteiro."""
    assert "/mcp" in _served_route_paths(app_module.create_app())


@pytest.fixture
def importar_app_com_ambiente(monkeypatch):
    """Reimporta `src.app` depois de o teste ajustar o ambiente.

    `IS_LOCAL` e `EXCLUDED_TOOLS` são lidas no import de `src.config.env`: com o
    módulo já carregado, trocá-las não tem efeito. Mesma higiene do
    `app_module` — purga `src.*` antes do import e devolve o snapshot no fim.
    """
    ready_antes = health_state.is_ready()
    snapshot = {
        name: mod for name, mod in sys.modules.items() if name.startswith("src")
    }

    def _importar(**variaveis):
        for nome, valor in variaveis.items():
            monkeypatch.setenv(nome, valor)
        for name in list(sys.modules):
            if name.startswith("src"):
                del sys.modules[name]
        return importlib.import_module("src.app")

    try:
        yield _importar
    finally:
        for name in list(sys.modules):
            if name.startswith("src"):
                del sys.modules[name]
        sys.modules.update(snapshot)
        health_state.set_ready(ready_antes)


def _nomes_dos_middlewares(mcp) -> list:
    """Classes dos middlewares MCP do servidor, do mais externo ao mais interno.

    O `fastmcp` acrescenta os próprios (ex.: `DereferenceRefsMiddleware`) depois
    dos que o `create_app()` passa; o teste olha só os nossos.
    """
    return [
        type(middleware).__name__
        for middleware in mcp.middleware
        if type(middleware).__module__.startswith("src.")
    ]


def test_contexto_de_request_e_anexado_mesmo_sem_tracing(importar_app_com_ambiente):
    """CHATR-148: o `RequestContextMiddleware` não depende do OTel estar de pé.

    No CI o endpoint OTLP não está configurado, então `setup_tracing()` devolve
    False — e o middleware tem de estar lá do mesmo jeito. `IS_LOCAL=false`
    explícito: um `src/config/.env` local com `IS_LOCAL=true` trocaria o
    `FastMCP` por um que não tem middleware.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")

    mcp = app_module.create_app()

    assert _nomes_dos_middlewares(mcp) == ["RequestContextMiddleware"]


def test_contexto_de_request_vem_antes_do_tracing(
    importar_app_com_ambiente, monkeypatch
):
    """O primeiro da lista é o mais externo: o span já nasce vendo o contexto."""
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    monkeypatch.setattr(app_module, "setup_tracing", lambda: True)

    mcp = app_module.create_app()

    assert _nomes_dos_middlewares(mcp) == [
        "RequestContextMiddleware",
        "ToolCallTracingMiddleware",
    ]


def test_execucao_local_sobe_com_o_sdk_que_nao_tem_middleware(
    importar_app_com_ambiente,
):
    """`mcp.server.fastmcp.FastMCP` não aceita `middleware=`: passá-lo derrubaria
    o import. Localmente o contexto de request vem de um wrapper por tool
    (CHATR-498), coberto nos testes abaixo."""
    app_module = importar_app_com_ambiente(IS_LOCAL="true", EXCLUDED_TOOLS="")

    mcp = app_module.create_app()

    assert type(mcp).__module__.startswith("mcp.server.fastmcp")
    assert not hasattr(mcp, "middleware")


# ---------------------------------------------------------------------------
# Contexto de request em IS_LOCAL (CHATR-498)
#
# O `FastMCP` do SDK local não tem middleware; `conditional_mcp_tool` embrulha
# cada tool em `com_contexto_de_request` só quando `IS_LOCAL`. O CI roda com
# `IS_LOCAL=false`, então estes testes forçam `IS_LOCAL=true` com o SDK local.
#
# O `request_context` é pedido ao `importlib` DEPOIS de `importar_app_com_ambiente`:
# a fixture purga `src.*` e reimporta, e só o módulo recarregado junto com o
# `src.app` tem os mesmos `ContextVar`s que o wrapper publica.
# ---------------------------------------------------------------------------


def _request_context():
    return importlib.import_module("src.middleware.request_context")


@pytest.mark.asyncio
async def test_execucao_local_tool_sincrona_enxerga_o_contexto_e_o_devolve(
    importar_app_com_ambiente, monkeypatch
):
    """`time_current` é síncrona e não tem `user_id`: vê `unknown` e um `request_id`."""
    app_module = importar_app_com_ambiente(IS_LOCAL="true", EXCLUDED_TOOLS="")
    contexto = _request_context()
    visto = {}

    def _hora_observando_o_contexto():
        visto["user_id"] = contexto.get_user_id()
        visto["request_id"] = contexto.get_request_id()
        return "12:00:00"

    monkeypatch.setattr(app_module, "get_current_time", _hora_observando_o_contexto)
    mcp = app_module.create_app()

    await mcp.call_tool("time_current", {})

    assert visto["user_id"] == "unknown"
    assert len(visto["request_id"]) == 32
    # A chamada rodou nesta mesma task: se o wrapper não resetasse, sobraria aqui.
    assert contexto.get_user_id() == "unknown"
    assert contexto.get_request_id() is None


@pytest.mark.asyncio
async def test_execucao_local_tool_assincrona_enxerga_o_user_id_e_o_devolve(
    importar_app_com_ambiente, monkeypatch
):
    app_module = importar_app_com_ambiente(IS_LOCAL="true", EXCLUDED_TOOLS="")
    contexto = _request_context()
    visto = {}

    async def _memorias_observando_o_contexto(user_id, memory_name=None):
        visto["argumento"] = user_id
        visto["user_id"] = contexto.get_user_id()
        visto["request_id"] = contexto.get_request_id()
        return {"memory_name": memory_name}

    monkeypatch.setattr(app_module, "get_memories", _memorias_observando_o_contexto)
    mcp = app_module.create_app()

    await mcp.call_tool("get_user_memory", {"user_id": "usuario-sintetico-001"})

    assert visto["user_id"] == "usuario-sintetico-001" == visto["argumento"]
    assert len(visto["request_id"]) == 32
    assert contexto.get_user_id() == "unknown"
    assert contexto.get_request_id() is None


@pytest.mark.asyncio
async def test_execucao_local_chamadas_concorrentes_nao_misturam_o_contexto(
    importar_app_com_ambiente, monkeypatch
):
    app_module = importar_app_com_ambiente(IS_LOCAL="true", EXCLUDED_TOOLS="")
    contexto = _request_context()
    ambas_dentro = asyncio.Event()
    vistos = {}

    async def _memorias(user_id, memory_name=None):
        vistos[user_id] = None
        if len(vistos) == 2:
            ambas_dentro.set()
        # Só segue com as duas em voo: contexto compartilhado seria sobrescrito.
        await asyncio.wait_for(ambas_dentro.wait(), timeout=5)
        await asyncio.sleep(0)
        vistos[user_id] = (contexto.get_user_id(), contexto.get_request_id())
        return {}

    monkeypatch.setattr(app_module, "get_memories", _memorias)
    mcp = app_module.create_app()

    await asyncio.gather(
        mcp.call_tool("get_user_memory", {"user_id": "usuario-a"}),
        mcp.call_tool("get_user_memory", {"user_id": "usuario-b"}),
    )

    assert vistos["usuario-a"][0] == "usuario-a"
    assert vistos["usuario-b"][0] == "usuario-b"
    assert vistos["usuario-a"][1] != vistos["usuario-b"][1]
    assert contexto.get_user_id() == "unknown"


def test_execucao_local_embrulha_so_as_tools_registradas(
    importar_app_com_ambiente, monkeypatch
):
    """Todas as tools registradas passam pelo wrapper; a excluída não é nem tocada."""
    app_module = importar_app_com_ambiente(
        IS_LOCAL="true", EXCLUDED_TOOLS="rock_in_rio_lineup"
    )
    embrulhadas = []
    original = app_module.com_contexto_de_request

    def _espiao(func):
        embrulhadas.append(func.__name__)
        return original(func)

    monkeypatch.setattr(app_module, "com_contexto_de_request", _espiao)
    app_module.create_app()

    assert set(embrulhadas) == TOOL_CATALOG - {"rock_in_rio_lineup"}
    assert len(embrulhadas) == len(set(embrulhadas))


def test_producao_nao_embrulha_nenhuma_tool(importar_app_com_ambiente, monkeypatch):
    """Com o `fastmcp` do pacote o middleware faz o trabalho: o wrapper não entra."""
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    chamadas = []
    monkeypatch.setattr(
        app_module, "com_contexto_de_request", lambda func: chamadas.append(func)
    )

    mcp = app_module.create_app()

    assert chamadas == []
    assert _nomes_dos_middlewares(mcp) == ["RequestContextMiddleware"]
    for nome in _expected_tools():
        assert not hasattr(_registered_tool(mcp, nome).fn, "__wrapped__"), nome


def test_execucao_local_nao_muda_o_tools_list_com_o_wrapper(
    importar_app_com_ambiente, monkeypatch
):
    """O schema que o cliente (e o Agentforce) lê tem de ser o mesmo, com ou sem wrapper.

    Compara o `tools/list` inteiro (nome, description, inputSchema, outputSchema
    e o resto) de `create_app()` em `IS_LOCAL=true` com o wrapper e com ele
    trocado pela identidade.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="true", EXCLUDED_TOOLS="")

    def _tools_list(mcp):
        listadas = asyncio.run(mcp.list_tools())
        return {t.name: t.model_dump(mode="json") for t in listadas}

    com_wrapper_mcp = app_module.create_app()
    com_wrapper = _tools_list(com_wrapper_mcp)
    monkeypatch.setattr(app_module, "com_contexto_de_request", lambda func: func)
    sem_wrapper_mcp = app_module.create_app()
    sem_wrapper = _tools_list(sem_wrapper_mcp)

    assert set(com_wrapper) == _expected_tools()
    # Guarda contra o teste vazio: de fato um lado tem wrapper e o outro não.
    for nome in com_wrapper:
        assert hasattr(_registered_tool(com_wrapper_mcp, nome).fn, "__wrapped__")
        assert not hasattr(_registered_tool(sem_wrapper_mcp, nome).fn, "__wrapped__")
    assert com_wrapper == sem_wrapper
    # E o description segue sendo a docstring inteira da função original.
    assert "Args:" in com_wrapper["get_user_memory"]["description"]


async def _laco_parado():
    """Substitui um laço de background: fica vivo até ser cancelado."""
    await asyncio.Event().wait()


def _lifespan_isolado(app_module, monkeypatch):
    """Devolve `(lifespan, chamadas)` com o trabalho de fundo neutralizado.

    O lifespan é uma closure de `create_app()`. Para alcançá-lo sem depender de
    atributo privado do FastMCP — cujos nomes diferem entre as duas
    implementações, ver o docstring do módulo — a própria classe é trocada por
    um duplo que guarda os kwargs de construção.

    Tudo o que sai para rede ou disco no startup é substituído: o que este teste
    observa é a decisão de ligar ou não o line-up, e nada mais.
    """
    construcao = {}

    class FastMCPDuplo(MagicMock):
        def __init__(self, **kwargs):
            super().__init__()
            construcao.update(kwargs)

    monkeypatch.setattr(app_module, "FastMCP", FastMCPDuplo)

    async def _sem_dependencias(**_):
        return []

    monkeypatch.setattr(
        app_module, "health_registry", MagicMock(run_all=_sem_dependencias)
    )
    # A sonda de tabelas externas é a da instância do `AppContext` (CHATR-150):
    # o laço é neutralizado no método, na classe carregada junto com `src.app`.
    external_tables = importlib.import_module("src.health.external_tables")

    async def _laco_da_sonda(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(external_tables.ExternalTablesProbe, "run_loop", _laco_da_sonda)

    bigquery = sys.modules["src.utils.bigquery"]

    async def _nada(*_args, **_kwargs):
        return None

    monkeypatch.setattr(bigquery, "expirar_arquivos_dlq_async", _nada)
    monkeypatch.setattr(bigquery, "drain_bigquery_dlq_loop", _laco_parado)

    chamadas = []

    async def _aquecer():
        chamadas.append("aquecer_lineup")
        return True

    async def _refresh():
        chamadas.append("run_refresh_loop")
        await asyncio.Event().wait()

    monkeypatch.setattr(app_module, "aquecer_lineup", _aquecer)
    monkeypatch.setattr(app_module, "run_refresh_loop", _refresh)

    app_module.create_app()
    return construcao["lifespan"], chamadas


@pytest.mark.asyncio
async def test_lifespan_liga_o_line_up_quando_a_tool_esta_registrada(
    monkeypatch, importar_app_com_ambiente
):
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, chamadas = _lifespan_isolado(app_module, monkeypatch)

    async with lifespan(None):
        await asyncio.sleep(0)

    assert chamadas == ["aquecer_lineup", "run_refresh_loop"]


@pytest.mark.asyncio
async def test_lifespan_nao_bate_no_site_com_a_tool_excluida(
    monkeypatch, importar_app_com_ambiente
):
    """`EXCLUDED_TOOLS` precisa desligar também o trabalho de fundo.

    `conditional_mcp_tool` só controla o registro. Sem a guarda no lifespan, a
    tool sumia do catálogo e o laço seguia baixando as sete páginas do site de
    15 em 15 minutos, por réplica, para sempre — por ninguém.
    """
    app_module = importar_app_com_ambiente(
        IS_LOCAL="false", EXCLUDED_TOOLS="rock_in_rio_lineup"
    )
    lifespan, chamadas = _lifespan_isolado(app_module, monkeypatch)

    async with lifespan(None):
        await asyncio.sleep(0)

    assert chamadas == []


@pytest.mark.asyncio
async def test_lifespan_preenche_o_holder_antes_da_primeira_sondagem(
    monkeypatch, importar_app_com_ambiente
):
    """CHATR-147: o contexto tem de existir quando a sondagem inicial roda.

    `run_all(force=True)` chama `check_redis`, que pede o backend Redis ao
    contexto. Preencher o holder depois disso criaria o backend no contexto
    "de processo" e o deixaria de fora do shutdown.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    contexto = sys.modules["src.context"]
    vistos = {}

    async def _sondagem(**_):
        vistos["na_sondagem"] = contexto.get_app_context()
        return []

    monkeypatch.setattr(app_module, "health_registry", MagicMock(run_all=_sondagem))

    async with lifespan(None) as estado:
        assert isinstance(estado["app"], contexto.AppContext)
        assert contexto.get_app_context() is estado["app"]
        assert vistos["na_sondagem"] is estado["app"]


@pytest.mark.asyncio
async def test_lifespan_dispara_a_sonda_do_proprio_contexto(
    monkeypatch, importar_app_com_ambiente
):
    """CHATR-150: o laço que alimenta o veredito é o da instância do contexto.

    O check de `/health/detail` lê a sonda do contexto vigente; se o lifespan
    disparasse outra instância, o veredito nunca chegaria a ele.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    external_tables = importlib.import_module("src.health.external_tables")
    disparadas = []

    async def _registra(self):
        disparadas.append(self)
        await asyncio.Event().wait()

    monkeypatch.setattr(external_tables.ExternalTablesProbe, "run_loop", _registra)

    async with lifespan(None) as estado:
        await asyncio.sleep(0)
        sonda = estado["app"].get_external_tables_probe()
        assert disparadas == [sonda]


@pytest.mark.asyncio
async def test_lifespan_aquece_o_line_up_no_estado_do_proprio_contexto(
    monkeypatch, importar_app_com_ambiente
):
    """CHATR-498 (147c): o line-up aquecido mora no contexto do lifespan.

    O `create_app()` roda no import, sob o contexto "de processo"; o lifespan
    instala outro. O aquecimento (e, depois, o laço de atualização) tem de
    gravar cache e veredito no estado do contexto vigente — é dele que a tool e
    o check de `/health/detail` leem. Aqui o `aquecer_lineup` é o real, com a
    fonte e o Redis substituídos.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    contexto = sys.modules["src.context"]
    cache = sys.modules["src.tools.rock_in_rio.cache"]
    estado_rock = sys.modules["src.tools.rock_in_rio.estado"]
    show = sys.modules["src.tools.rock_in_rio.scraper"].Show(
        data="2026-09-04",
        dia_slug="04-set",
        palco="Palco Mundo",
        artista="FOO FIGHTERS",
        slug="foo-fighters",
        url="https://rockinrio.com/rio/pt-br/line-up/foo-fighters/",
    )

    async def _fonte():
        return [show]

    async def _sem_redis(*_args):
        return None

    monkeypatch.setattr(cache, "buscar_lineup", _fonte)
    monkeypatch.setattr(cache, "_ler_redis", _sem_redis)
    monkeypatch.setattr(cache, "_gravar_redis", _sem_redis)
    monkeypatch.setattr(app_module, "aquecer_lineup", cache.aquecer_lineup)
    do_processo = contexto.get_app_context()

    async with lifespan(None) as estado:
        ctx = estado["app"]
        state = ctx.get_rock_in_rio()
        assert [s["artista"] for s in state.memoria["shows"]] == ["FOO FIGHTERS"]
        assert state.ultimo.sucesso is True
        assert estado_rock.ultimo_resultado() is state.ultimo

    assert ctx is not do_processo
    assert do_processo.rock_in_rio is None


@pytest.mark.asyncio
async def test_lifespan_nao_dispara_a_sonda_em_execucao_local(
    monkeypatch, importar_app_com_ambiente
):
    app_module = importar_app_com_ambiente(IS_LOCAL="true", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    external_tables = importlib.import_module("src.health.external_tables")
    disparadas = []

    async def _registra(self):
        disparadas.append(self)

    monkeypatch.setattr(external_tables.ExternalTablesProbe, "run_loop", _registra)

    async with lifespan(None):
        await asyncio.sleep(0)

    assert disparadas == []


@pytest.mark.asyncio
async def test_lifespan_marca_pronto_na_entrada_e_nao_pronto_na_saida(
    monkeypatch, importar_app_com_ambiente
):
    """A prontidão é a do contexto do lifespan (CHATR-150).

    `set_ready(True)` do `create_app()` cai no contexto de processo, que o
    lifespan substitui; quem vale em serviço é o `set_ready(True)` do próprio
    lifespan, e o `set_ready(False)` do `finally` fecha a janela.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    estado_de_saude = sys.modules["src.health.state"]

    async with lifespan(None) as estado:
        assert estado_de_saude.is_ready() is True
        assert estado["app"].get_readiness().is_ready() is True

    assert estado_de_saude.is_ready() is False


@pytest.mark.asyncio
async def test_uptime_conta_a_partir_do_start_do_lifespan_e_nao_do_import(
    monkeypatch, importar_app_com_ambiente
):
    """CHATR-150: `uptime_seconds()` não mede desde o import do módulo.

    O app é importado (e `create_app()` roda) antes do marco `antes_do_start`;
    o contexto do lifespan nasce depois dele, e é dele que o uptime sai. Com
    `started_at` recuado em 90 s, o uptime acompanha — prova de que a leitura
    é do contexto vigente.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    estado_de_saude = sys.modules["src.health.state"]

    antes_do_start = time.monotonic()
    async with lifespan(None) as estado:
        assert estado["app"].started_at >= antes_do_start
        assert estado_de_saude.uptime_seconds() < 5

        estado["app"].started_at -= 90

        assert 90 <= estado_de_saude.uptime_seconds() < 95


@pytest.mark.asyncio
async def test_lifespan_fecha_os_recursos_de_leitura_no_shutdown(
    monkeypatch, importar_app_com_ambiente
):
    """O pool de leituras e os clientes Redis morrem com o lifespan.

    Antes, `_shutdown_read_executor()` só era chamado por `atexit` e os
    clientes Redis nunca eram fechados explicitamente.
    """
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    fechamentos = []

    class _RedisAsync:
        async def aclose(self):
            fechamentos.append("redis_async")

    class _Backend:
        async def close(self):
            fechamentos.append("redis_backend")

    executor = ThreadPoolExecutor(max_workers=1)

    async with lifespan(None) as estado:
        ctx = estado["app"]
        ctx.read_executor = executor
        ctx.redis_async = _RedisAsync()
        ctx.redis_backend = _Backend()
        assert fechamentos == []  # nada é fechado enquanto o servidor está de pé

    assert fechamentos == ["redis_async", "redis_backend"]
    assert ctx.read_executor is None
    assert ctx.redis_async is None
    assert ctx.redis_backend is None
    with pytest.raises(RuntimeError):
        executor.submit(lambda: None)  # o pool foi encerrado


@pytest.mark.asyncio
async def test_lifespan_fecha_o_contexto_mesmo_com_excecao_no_corpo(
    monkeypatch, importar_app_com_ambiente
):
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    executor = ThreadPoolExecutor(max_workers=1)

    with pytest.raises(RuntimeError, match="queda"):
        async with lifespan(None) as estado:
            estado["app"].read_executor = executor
            raise RuntimeError("queda")

    assert estado["app"].read_executor is None
    with pytest.raises(RuntimeError):
        executor.submit(lambda: None)


@pytest.mark.asyncio
async def test_lifespan_nao_fecha_o_redis_sincrono_da_dlq(
    monkeypatch, importar_app_com_ambiente
):
    """O caminho de escrita do BigQuery sobrevive ao lifespan (e a SIGTERM)."""
    app_module = importar_app_com_ambiente(IS_LOCAL="false", EXCLUDED_TOOLS="")
    lifespan, _chamadas = _lifespan_isolado(app_module, monkeypatch)
    redis_sync = MagicMock()

    async with lifespan(None) as estado:
        estado["app"].redis_sync = redis_sync

    redis_sync.close.assert_not_called()


def test_google_search_publica_contexto_opcional(app_module):
    """CHATR-314: `contexto` é opcional. Sem ele, o Salesforce chama a tool como
    antes; se virasse obrigatório, toda chamada atual falharia na validação."""
    if "google_search" in EXCLUDED_TOOLS:
        pytest.skip("google_search excluída neste ambiente")

    tool = _registered_tool(app_module.create_app(), "google_search")
    schema = tool.parameters

    assert schema.get("required") == ["query"]
    assert set(schema["properties"]) == {"query", "contexto"}
    assert schema["properties"]["contexto"]["description"]
    assert "contexto" in tool.description
