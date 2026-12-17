"""CHATR-498 (148b): o `user_id` do report chega do contexto de request, sem repasse.

Abaixo da fronteira da tool, o `user_id` deixou de descer por parâmetro: o
`InterceptedHTTPClient` o resolve com `get_user_id()` NO MOMENTO do envio do
erro, o `@interceptor` o tem como padrão e `get_short_url` nem o recebe mais.
O que se prova aqui, sempre pelo destino real (o `customer_whatsapp_number` que
`send_error_to_interceptor` receberia):

- o cliente sem `user_id` reporta o usuário da request corrente, e "unknown"
  fora de uma;
- o cliente construído fora de uma request (ou que vive além dela, como o do
  `OAuth2TokenManager`) reporta o usuário de CADA request em que é usado: a
  resolução é no envio, não na construção;
- o `user_id` explícito (um rótulo como "sistema") continua valendo;
- o `@interceptor` sem `extract_user_id` reporta o usuário do contexto, nas
  funções decorados que perderam a lambda equivalente (memory, cor_alert,
  orquestrador, BigQuery);
- nenhum `InterceptedHTTPClient` do código de produção recebe mais `user_id`,
  a não ser um rótulo literal (que não é o usuário da request);
- os `api_service` dos workflows (grupo 4, CHATR-502) não aceitam nem guardam
  `user_id`, e ninguém os constrói com ele: o `@interceptor` lê `self.user_id`
  antes do contexto, então um serviço sem usuário reportaria "unknown".

Todos os ids são sintéticos.
"""

import ast
import asyncio
import inspect
from pathlib import Path

import httpx
import pytest

import src.tools.cor_alert_tools as cor_alert_mod
import src.tools.equipments.utils as equipments_utils_mod
import src.tools.memory as memory_mod
import src.tools.multi_step_service.core.orchestrator as orchestrator_mod
import src.tools.utils as tools_utils_mod
import src.utils.bigquery as bigquery_mod
import src.utils.rmi_oauth2 as rmi_oauth2_mod
from src.middleware.request_context import contexto_de_request
from src.tools.multi_step_service.core import ServiceRequest
from src.utils.error_interceptor import interceptor
from src.utils.executor import run_in_executor_with_context
from src.utils.http_client import DEFAULT_ERROR_STATUS_CODES, InterceptedHTTPClient

USUARIO_A = "u-sintetico-a"
USUARIO_B = "u-sintetico-b"
URL = "https://api.sintetica.local/recurso"
FONTE = {"source": "mcp", "tool": "teste_chatr498"}


@pytest.fixture
def reportados(block_real_error_interceptor):
    """Os `customer_whatsapp_number` que chegariam ao interceptor, em ordem.

    `block_real_error_interceptor` (conftest) troca `send_error_to_interceptor`,
    o último elo antes da rede: `send_api_error` e `send_general_error` rodam de
    verdade, e é o argumento delas que se confere.
    """

    def usuarios() -> list[str]:
        return [
            chamada.kwargs["customer_whatsapp_number"]
            for chamada in block_real_error_interceptor.await_args_list
        ]

    return usuarios


async def _deixar_tarefas_rodarem():
    """O report do cliente sync, dentro de um loop, vai por `create_task`."""
    for _ in range(5):
        await asyncio.sleep(0)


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


# ---------------------------------------------------------------------------
# InterceptedHTTPClient: user_id opcional, resolvido no envio
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cliente_sem_user_id_reporta_o_usuario_da_request(reportados):
    cliente = InterceptedHTTPClient(
        source=FONTE, transport=_transport_que_responde(503)
    )

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        async with cliente as c:
            await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert reportados() == [USUARIO_A]


@pytest.mark.asyncio
async def test_cliente_sem_user_id_fora_de_uma_request_reporta_unknown(reportados):
    cliente = InterceptedHTTPClient(
        source=FONTE, transport=_transport_que_responde(503)
    )

    async with cliente as c:
        await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert reportados() == ["unknown"]


@pytest.mark.asyncio
async def test_user_id_explicito_vence_o_contexto(reportados):
    """Um rótulo ("sistema") não é o usuário da request e não pode ser trocado."""
    cliente = InterceptedHTTPClient(
        user_id="sistema", source=FONTE, transport=_transport_que_responde(503)
    )

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        async with cliente as c:
            await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert reportados() == ["sistema"]


@pytest.mark.asyncio
async def test_cliente_construido_fora_da_request_reporta_o_usuario_de_cada_uma(
    reportados,
):
    """Resolução no envio: o cliente nasce sem request e serve a duas."""
    cliente = InterceptedHTTPClient(
        source=FONTE, transport=_transport_que_responde(503)
    )
    assert cliente.user_id is None

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        async with cliente as c:
            await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
    with contexto_de_request({"user_id": USUARIO_B}, "r2"):
        async with cliente as c:
            await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert reportados() == [USUARIO_A, USUARIO_B]


@pytest.mark.asyncio
async def test_cliente_vivo_entre_requests_reporta_o_usuario_de_cada_uma(reportados):
    """O caso do `OAuth2TokenManager`: um cliente só, atravessando requests."""
    cliente = InterceptedHTTPClient(
        source=FONTE, transport=_transport_que_responde(503)
    )

    async with cliente as c:
        with contexto_de_request({"user_id": USUARIO_A}, "r1"):
            await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
        with contexto_de_request({"user_id": USUARIO_B}, "r2"):
            await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
        await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert reportados() == [USUARIO_A, USUARIO_B, "unknown"]


@pytest.mark.asyncio
async def test_cliente_construido_numa_request_nao_leva_o_usuario_para_a_outra(
    reportados,
):
    """O contrário: nascer dentro de uma request não congela o usuário dela."""
    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        cliente = InterceptedHTTPClient(
            source=FONTE, transport=_transport_que_responde(503)
        )

    with contexto_de_request({"user_id": USUARIO_B}, "r2"):
        async with cliente as c:
            await c.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert reportados() == [USUARIO_B]


@pytest.mark.asyncio
async def test_requests_concorrentes_no_mesmo_cliente_nao_se_misturam(reportados):
    cliente = InterceptedHTTPClient(
        source=FONTE, transport=_transport_que_responde(503)
    )

    async def uma_request(usuario: str, request_id: str):
        with contexto_de_request({"user_id": usuario}, request_id):
            await asyncio.sleep(0)
            await cliente.get(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
            return usuario

    async with cliente:
        usuarios = await asyncio.gather(
            *(
                uma_request(USUARIO_A if i % 2 == 0 else USUARIO_B, f"r{i}")
                for i in range(6)
            )
        )

    # Cada report saiu com o usuário da task que o provocou, sem mistura: a
    # contagem por usuário bate, e nenhum virou "unknown".
    assert sorted(reportados()) == sorted(usuarios)
    assert "unknown" not in reportados()


@pytest.mark.asyncio
async def test_falha_de_transporte_tambem_reporta_o_usuario_da_request(reportados):
    cliente = InterceptedHTTPClient(source=FONTE, transport=_transport_que_falha())

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        async with cliente as c:
            with pytest.raises(httpx.ConnectError):
                await c.get(URL)

    assert reportados() == [USUARIO_A]


def test_cliente_sync_fora_de_um_loop_reporta_o_usuario_de_cada_request(reportados):
    """Caminho `asyncio.run` do report síncrono."""
    cliente = InterceptedHTTPClient(
        source=FONTE, sync=True, transport=_transport_que_responde(503)
    )

    with cliente as c:
        with contexto_de_request({"user_id": USUARIO_A}, "r1"):
            c.get_sync(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
        with contexto_de_request({"user_id": USUARIO_B}, "r2"):
            c.get_sync(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
        c.get_sync(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert reportados() == [USUARIO_A, USUARIO_B, "unknown"]


@pytest.mark.asyncio
async def test_cliente_sync_dentro_de_um_loop_reporta_o_usuario_da_request(reportados):
    """Caminho `create_task` do report síncrono: o usuário é lido antes dele."""
    cliente = InterceptedHTTPClient(
        source=FONTE, sync=True, transport=_transport_que_responde(503)
    )

    with cliente as c:
        with contexto_de_request({"user_id": USUARIO_A}, "r1"):
            c.get_sync(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
        with contexto_de_request({"user_id": USUARIO_B}, "r2"):
            c.get_sync(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)
        await _deixar_tarefas_rodarem()

    assert reportados() == [USUARIO_A, USUARIO_B]


@pytest.mark.asyncio
async def test_cliente_sync_numa_thread_do_executor_reporta_o_usuario(reportados):
    """Como roda o cliente sync de produção: numa thread, com o contexto copiado."""
    cliente = InterceptedHTTPClient(
        source=FONTE, sync=True, transport=_transport_que_responde(503)
    )

    def na_thread():
        with cliente as c:
            c.get_sync(URL, error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        await run_in_executor_with_context(asyncio.get_running_loop(), None, na_thread)

    assert reportados() == [USUARIO_A]


def test_source_do_cliente_e_so_por_nome():
    """`user_id` segue sendo o primeiro posicional, mas `source` é só por nome.

    Quem ainda chamasse `InterceptedHTTPClient(user_id, source)` trocaria os
    dois em silêncio ao tornar o `user_id` opcional; assim levanta `TypeError`.
    """
    parametros = inspect.signature(InterceptedHTTPClient).parameters
    assert parametros["user_id"].default is None
    assert parametros["source"].kind is inspect.Parameter.KEYWORD_ONLY

    with pytest.raises(TypeError):
        InterceptedHTTPClient(USUARIO_A, FONTE)


# ---------------------------------------------------------------------------
# Todos os sites de produção: nenhum repassa o usuário da request
# ---------------------------------------------------------------------------

# Rótulos que NÃO são o usuário da request e por isso ficam: o refresh do token
# OAuth2 é do processo ("system") e o line-up do Rock in Rio é do sistema
# ("sistema"). Qualquer outro `user_id=` num `InterceptedHTTPClient` volta a
# repassar à mão o que o contexto já tem.
ROTULOS_PERMITIDOS = {
    "src/utils/rmi_oauth2.py": "system",
    "src/tools/rock_in_rio/scraper.py": "sistema",
}
RAIZ_DO_SRC = Path(__file__).resolve().parents[3]


def _construtores_com_user_id():
    """(arquivo relativo, linha, valor do `user_id=`) de cada `InterceptedHTTPClient(...)`."""
    achados = []
    for caminho in sorted(RAIZ_DO_SRC.rglob("*.py")):
        relativo = caminho.relative_to(RAIZ_DO_SRC.parent).as_posix()
        if relativo.startswith("src/tests/"):
            continue
        for no in ast.walk(ast.parse(caminho.read_text(encoding="utf-8"))):
            if not (
                isinstance(no, ast.Call)
                and _nome_da_chamada(no) == "InterceptedHTTPClient"
            ):
                continue
            for palavra in no.keywords:
                if palavra.arg == "user_id":
                    valor = (
                        palavra.value.value
                        if isinstance(palavra.value, ast.Constant)
                        else ast.unparse(palavra.value)
                    )
                    achados.append((relativo, no.lineno, valor))
    return achados


def _nome_da_chamada(no: ast.Call) -> str | None:
    if isinstance(no.func, ast.Name):
        return no.func.id
    if isinstance(no.func, ast.Attribute):
        return no.func.attr
    return None


def test_so_os_rotulos_literais_ainda_passam_user_id_ao_cliente():
    inesperados = [
        f"{arquivo}:{linha} user_id={valor!r}"
        for arquivo, linha, valor in _construtores_com_user_id()
        if ROTULOS_PERMITIDOS.get(arquivo) != valor
    ]

    assert inesperados == []


def test_os_rotulos_permitidos_continuam_existindo():
    """Se um rótulo sair, a lista acima precisa sair junto (e não fica obsoleta)."""
    achados = {
        (arquivo, valor) for arquivo, _linha, valor in _construtores_com_user_id()
    }

    assert achados == set(ROTULOS_PERMITIDOS.items())


# ---------------------------------------------------------------------------
# api_service dos workflows (grupo 4, CHATR-502): sem user_id, nem atributo
# ---------------------------------------------------------------------------

_WORKFLOWS = "src/tools/multi_step_service/workflows"
# Arquivo -> classe. O `@interceptor` lê `args[0].user_id` antes do contexto de
# request: uma classe daqui que voltasse a guardar `user_id` (padrão "unknown")
# reportaria "unknown" dentro de uma tool call que tem usuário.
SERVICOS_SEM_USER_ID = {
    f"{_WORKFLOWS}/divida_ativa/api_service.py": "DividaAtivaAPIService",
    f"{_WORKFLOWS}/iptu_pagamento/api/api_service.py": "IPTUAPIService",
    f"{_WORKFLOWS}/iptu_pagamento/api/api_service_fake.py": "IPTUAPIServiceFake",
    f"{_WORKFLOWS}/iptu_pagamento/pix_page_service.py": "IPTUPixPageService",
}


def _classe(relativo: str, nome: str) -> ast.ClassDef:
    arvore = ast.parse((RAIZ_DO_SRC.parent / relativo).read_text(encoding="utf-8"))
    achadas = [
        no
        for no in ast.walk(arvore)
        if isinstance(no, ast.ClassDef) and no.name == nome
    ]
    # Se a classe mudar de nome ou de arquivo, o guard precisa mudar junto, e
    # não passar em vazio
    assert len(achadas) == 1, f"{nome} não está em {relativo}"
    return achadas[0]


def _usos_de_user_id_na_classe(classe: ast.ClassDef) -> list[str]:
    """Parâmetros `user_id` de qualquer método e atributos `user_id` da classe."""
    usos = []
    for no in ast.walk(classe):
        if isinstance(no, ast.arg) and no.arg == "user_id":
            usos.append(f"parâmetro user_id (linha {no.lineno})")
        elif isinstance(no, ast.Attribute) and no.attr == "user_id":
            usos.append(f"atributo .user_id (linha {no.lineno})")
        elif isinstance(no, ast.Name) and no.id == "user_id":
            usos.append(f"nome user_id (linha {no.lineno})")
    return usos


@pytest.mark.parametrize(
    ("relativo", "nome"), sorted(SERVICOS_SEM_USER_ID.items()), ids=lambda v: v[-30:]
)
def test_api_service_de_workflow_nao_aceita_nem_guarda_user_id(relativo, nome):
    classe = _classe(relativo, nome)

    assert _usos_de_user_id_na_classe(classe) == []


def test_ninguem_constroi_api_service_de_workflow_com_user_id():
    """Os workflows constroem os serviços sem argumento algum."""
    nomes = set(SERVICOS_SEM_USER_ID.values())
    construcoes = []
    for caminho in sorted(RAIZ_DO_SRC.rglob("*.py")):
        relativo = caminho.relative_to(RAIZ_DO_SRC.parent).as_posix()
        if relativo.startswith("src/tests/"):
            continue
        for no in ast.walk(ast.parse(caminho.read_text(encoding="utf-8"))):
            if isinstance(no, ast.Call) and _nome_da_chamada(no) in nomes:
                construcoes.append((relativo, no))

    # O guard não pode passar em vazio: os workflows constroem os três reais
    # (o `IPTUPixPageService` pelo `IPTUAPIService`)
    assert {_nome_da_chamada(no) for _, no in construcoes} == nomes

    com_argumento = [
        f"{relativo}:{no.lineno} {ast.unparse(no)}"
        for relativo, no in construcoes
        if no.args or no.keywords
    ]
    assert com_argumento == []


# ---------------------------------------------------------------------------
# Sites que mandavam "unknown" fixo (grupo 2): agora o usuário da request
# ---------------------------------------------------------------------------


def test_equipments_nominatim_reporta_o_usuario_da_request(monkeypatch, reportados):
    monkeypatch.setattr(
        equipments_utils_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_falha()),
    )

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(httpx.ConnectError):
            equipments_utils_mod.get_coords_from_nominatim_api("Rua Sintetica, 1")

    assert reportados() == [USUARIO_A]


def test_equipments_google_maps_reporta_o_usuario_da_request(monkeypatch, reportados):
    monkeypatch.setattr(
        equipments_utils_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_falha()),
    )

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(httpx.ConnectError):
            equipments_utils_mod.get_coords_from_google_maps_api("Rua Sintetica, 1")

    assert reportados() == [USUARIO_A]


def test_equipments_fora_de_uma_request_segue_unknown(monkeypatch, reportados):
    monkeypatch.setattr(
        equipments_utils_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_falha()),
    )

    with pytest.raises(httpx.ConnectError):
        equipments_utils_mod.get_coords_from_nominatim_api("Rua Sintetica, 1")

    assert reportados() == ["unknown"]


@pytest.mark.asyncio
async def test_internal_request_reporta_o_usuario_da_request(monkeypatch, reportados):
    monkeypatch.setattr(
        tools_utils_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_falha()),
    )

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(httpx.ConnectError):
            await tools_utils_mod.internal_request(URL)

    # O do cliente e o do @interceptor de `internal_request`
    assert reportados() == [USUARIO_A, USUARIO_A]


@pytest.mark.asyncio
async def test_geocodificacao_do_cor_alert_reporta_o_usuario_da_request(
    monkeypatch, reportados
):
    monkeypatch.setattr(
        cor_alert_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_falha()),
    )
    monkeypatch.setattr(cor_alert_mod, "GOOGLE_MAPS_API_KEY", "chave-sintetica")

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        await cor_alert_mod.get_coordinates_google("Rua Sintetica, 1")
        await cor_alert_mod._get_neighborhood_from_reverse_geocode(-22.9, -43.2)

    # As duas funções engolem o erro; o report do cliente já saiu com o usuário
    assert reportados() == [USUARIO_A, USUARIO_A]


# ---------------------------------------------------------------------------
# Cliente do OAuth2TokenManager: o rótulo "system" fica
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cliente_do_oauth2_mantem_o_rotulo_system(monkeypatch, reportados):
    """O refresh do token é do processo, não da request que o provocou."""
    monkeypatch.setattr(
        rmi_oauth2_mod, "RMI_OAUTH_ISSUER", "https://sso.sintetico.local"
    )
    monkeypatch.setattr(rmi_oauth2_mod, "RMI_OAUTH_CLIENT_ID", "id-sintetico")
    monkeypatch.setattr(rmi_oauth2_mod, "RMI_OAUTH_CLIENT_SECRET", "segredo-sintetico")
    monkeypatch.setattr(
        rmi_oauth2_mod,
        "InterceptedHTTPClient",
        _factory_com_transport(_transport_que_falha()),
    )

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(Exception):
            await rmi_oauth2_mod.OAuth2TokenManager()._request_token()

    # [0] é o report do cliente (rótulo explícito); o do @interceptor de
    # `_request_token`, que não tem `extract_user_id`, leva o usuário da request.
    assert reportados()[0] == "system"


# ---------------------------------------------------------------------------
# @interceptor: get_user_id() é o padrão, sem lambda
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interceptor_async_sem_extract_user_id_usa_o_contexto(reportados):
    @interceptor(source=FONTE)
    async def falha():
        raise RuntimeError("falha sintetica")

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await falha()

    assert reportados() == [USUARIO_A]


@pytest.mark.asyncio
async def test_interceptor_fora_de_uma_tool_call_reporta_unknown(reportados):
    @interceptor(source=FONTE)
    async def falha():
        raise RuntimeError("falha sintetica")

    with pytest.raises(RuntimeError):
        await falha()

    assert reportados() == ["unknown"]


@pytest.mark.asyncio
async def test_interceptor_sincrono_numa_thread_do_executor_usa_o_contexto(reportados):
    """Como roda `save_cor_alert_in_bq`: função sync, em thread, sem loop."""

    @interceptor(source=FONTE)
    def falha_sincrona():
        raise RuntimeError("falha sintetica")

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await run_in_executor_with_context(
                asyncio.get_running_loop(), None, falha_sincrona
            )

    assert reportados() == [USUARIO_A]


@pytest.mark.asyncio
async def test_interceptor_le_o_contexto_no_report_e_nao_na_decoracao(reportados):
    @interceptor(source=FONTE)
    async def falha():
        raise RuntimeError("falha sintetica")

    for usuario in (USUARIO_A, USUARIO_B):
        with contexto_de_request({"user_id": usuario}, "r"):
            with pytest.raises(RuntimeError):
                await falha()

    assert reportados() == [USUARIO_A, USUARIO_B]


@pytest.mark.asyncio
async def test_interceptor_mantem_o_user_id_nomeado_e_o_extract_explicito(reportados):
    """O que já valia continua valendo: a lambda só some onde o contexto basta."""

    @interceptor(source=FONTE)
    async def com_argumento(user_id: str):
        raise RuntimeError("falha sintetica")

    @interceptor(source=FONTE, extract_user_id=lambda args, kwargs: "extraido")
    async def com_extrator():
        raise RuntimeError("falha sintetica")

    with contexto_de_request({"user_id": USUARIO_B}, "r1"):
        with pytest.raises(RuntimeError):
            await com_argumento(user_id=USUARIO_A)
        with pytest.raises(RuntimeError):
            await com_extrator()

    assert reportados() == [USUARIO_A, "extraido"]


@pytest.mark.asyncio
async def test_interceptor_com_extract_que_levanta_mantem_o_do_contexto(reportados):
    def extrator_quebrado(args, kwargs):
        raise KeyError("sem user_id")

    @interceptor(source=FONTE, extract_user_id=extrator_quebrado)
    async def falha():
        raise RuntimeError("falha sintetica")

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await falha()

    assert reportados() == [USUARIO_A]


# ---------------------------------------------------------------------------
# As funções que perderam a lambda `extract_user_id`
# ---------------------------------------------------------------------------


def _falha_assincrona(*_args, **_kwargs):
    async def _falha(*_a, **_k):
        raise RuntimeError("falha sintetica")

    return _falha(*_args, **_kwargs)


@pytest.fixture
def memoria_indisponivel(monkeypatch):
    """OAuth2 "configurado", mas o header falha: derruba a função na entrada."""
    monkeypatch.setattr(memory_mod, "is_oauth2_configured", lambda: True)
    monkeypatch.setattr(memory_mod, "get_authorization_header", _falha_assincrona)


@pytest.mark.asyncio
async def test_get_memories_reporta_o_usuario_da_request(
    memoria_indisponivel, reportados
):
    # Como o app.py chama: `user_id` por posição, sem passar pelo kwargs
    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await memory_mod.get_memories(USUARIO_A, "nome_sintetico")
    with pytest.raises(RuntimeError):
        await memory_mod.get_memories(USUARIO_A, "nome_sintetico")

    assert reportados() == [USUARIO_A, "unknown"]


@pytest.mark.asyncio
async def test_upsert_memory_reporta_o_usuario_da_request(
    memoria_indisponivel, reportados
):
    banco = {
        "memory_name": "nome_sintetico",
        "description": "descricao sintetica",
        "memory_type": "base",
        "relevance": "high",
        "value": "valor sintetico",
    }

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await memory_mod.upsert_memory(USUARIO_A, banco)
    with pytest.raises(RuntimeError):
        await memory_mod.upsert_memory(USUARIO_A, banco)

    assert reportados() == [USUARIO_A, "unknown"]


@pytest.mark.asyncio
async def test_create_cor_alert_reporta_o_usuario_da_request(monkeypatch, reportados):
    monkeypatch.setattr(cor_alert_mod, "geocode_address", _falha_assincrona)

    def criar():
        # Por posição, como as demais: o usuário só pode vir do contexto
        return cor_alert_mod.create_cor_alert(
            USUARIO_A, "alagamento", "alta", "descricao sintetica", "Rua Sintetica, 1"
        )

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await criar()
    with pytest.raises(RuntimeError):
        await criar()

    assert reportados() == [USUARIO_A, "unknown"]


@pytest.mark.asyncio
async def test_execute_workflow_reporta_o_usuario_da_request(monkeypatch, reportados):
    def state_manager_que_falha(**_kwargs):
        raise RuntimeError("falha sintetica")

    monkeypatch.setattr(orchestrator_mod, "StateManager", state_manager_que_falha)
    orquestrador = orchestrator_mod.Orchestrator()
    servico = next(iter(orquestrador.workflows))
    requisicao = ServiceRequest(service_name=servico, user_id=USUARIO_A, payload={})

    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await orquestrador.execute_workflow(requisicao)
    with pytest.raises(RuntimeError):
        await orquestrador.execute_workflow(requisicao)

    assert reportados() == [USUARIO_A, "unknown"]


@pytest.mark.asyncio
async def test_save_cor_alert_in_bq_reporta_o_usuario_da_request(
    monkeypatch, reportados
):
    """Pela thread do executor de escrita, com o contexto copiado, como em produção."""

    def gravar_que_falha(*_args, **_kwargs):
        raise RuntimeError("falha sintetica")

    monkeypatch.setattr(bigquery_mod, "_gravar_linha", gravar_que_falha)

    def salvar():
        return bigquery_mod.save_cor_alert_in_bq(
            "alerta-sintetico",
            USUARIO_A,
            "alagamento",
            "alta",
            "descricao sintetica",
            "Rua Sintetica, 1",
            -22.9,
            -43.2,
            "2026-01-01T00:00:00",
            "teste",
            project_id="projeto-sintetico",
            dataset_id="dataset_sintetico",
        )

    loop = asyncio.get_running_loop()
    with contexto_de_request({"user_id": USUARIO_A}, "r1"):
        with pytest.raises(RuntimeError):
            await run_in_executor_with_context(loop, None, salvar)

    assert reportados() == [USUARIO_A]
