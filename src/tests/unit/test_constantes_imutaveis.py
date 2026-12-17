"""Trava as constantes de módulo congeladas em CHATR-153 (decisão D7).

Por que este teste existe, e não só o comentário no código:

O congelamento tem um custo silencioso. `frozenset` e `MappingProxyType` não
são serializáveis por `json.dumps`, e `mappingproxy` também não sobrevive a
`deepcopy`/`pickle`. Hoje nada no repositório faz isso com estas constantes —
foi verificado antes de congelar — mas o dia em que alguém puser uma delas
numa resposta de tool ou em state do langgraph, o erro aparece em runtime, e
o conserto mais rápido é reverter para `list`/`dict`.

É exatamente essa reversão que este teste pega. Sem ele, o caminho de menor
resistência desfaz a decisão sem que ninguém perceba — e duas das constantes
são controle de segurança: `SENSITIVE_KEYS` decide o que é redigido antes de
ir ao error interceptor, e `ALLOWED_NEIGHBORHOODS_PONTOS_APOIO` é uma
whitelist. Mutáveis, ambas podiam ser esvaziadas em runtime.

O critério de aceite do CHATR-153 em forma executável.

As sobras do CHATR-153 (constantes que surgiram depois ou ficaram fora da
primeira rodada) seguem o mesmo padrão e estão na mesma tabela. Três delas
cruzam uma fronteira que espera `dict`/`list` e têm teste próprio mais abaixo:
`APP_OFICIAL` (vai na resposta da tool), `SOURCE_V2` (vai ao interceptor) e
`KEYCLOAK_TRUSTED_CLIENTS` (vai ao verificador de JWT). `ERROR_SOURCE` ficou de
fora de propósito; ver
`test_error_source_segue_dict_ate_o_interceptor_aceitar_mapping`.
"""

import ast
import json
import re
from pathlib import Path

import pytest
from fastmcp.server.auth import AccessToken, JWTVerifier

from src.config.env import EXCLUDED_TOOLS, KEYCLOAK_TRUSTED_CLIENTS
from src.config.gemini_search import _MENSAGENS
from src.health.preflight import REQUIRED_ENV_VARS_BY_AUTH_MODE
from src.middleware.keycloak_verifier import AzpConstrainedJWTVerifier
from src.tools import search as search_mod
from src.tools.cor_alert_tools import (
    NEIGHBORHOOD_ALIASES,
    VALID_ALERT_TYPES,
    VALID_SEVERITIES,
)
from src.tools.divida_ativa_v2.service import SOURCE_V2
from src.tools.equipments_tools import ALLOWED_NEIGHBORHOODS_PONTOS_APOIO
from src.tools.multi_step_service.workflows.divida_ativa.core.models import (
    _OPTION_REGISTRY,
)
from src.tools.rock_in_rio import tool as rock_in_rio_tool
from src.tools.rock_in_rio.cache import LineupCarregado, LineupIndisponivel
from src.tools.rock_in_rio.tool import APP_OFICIAL, FRASE_POR_CONTEXTO
from src.utils.http_client import DEFAULT_ERROR_STATUS_CODES, SENSITIVE_KEYS
from src.utils.pii import MARCADORES_QUERY

PROJECT_ROOT = Path(__file__).resolve().parents[3]

# Tipos mutáveis que nenhuma destas constantes pode voltar a ser.
TIPOS_MUTAVEIS = (list, dict, set)

CONSTANTES = {
    "ALLOWED_NEIGHBORHOODS_PONTOS_APOIO": ALLOWED_NEIGHBORHOODS_PONTOS_APOIO,
    "VALID_ALERT_TYPES": VALID_ALERT_TYPES,
    "VALID_SEVERITIES": VALID_SEVERITIES,
    "NEIGHBORHOOD_ALIASES": NEIGHBORHOOD_ALIASES,
    "DEFAULT_ERROR_STATUS_CODES": DEFAULT_ERROR_STATUS_CODES,
    "SENSITIVE_KEYS": SENSITIVE_KEYS,
    "_OPTION_REGISTRY": _OPTION_REGISTRY,
    # Sobras do CHATR-153.
    "_MENSAGENS": _MENSAGENS,
    "APP_OFICIAL": APP_OFICIAL,
    "FRASE_POR_CONTEXTO": FRASE_POR_CONTEXTO,
    "_MENSAGEM_POR_MOTIVO": search_mod._MENSAGEM_POR_MOTIVO,
    "MARCADORES_QUERY": MARCADORES_QUERY,
    "REQUIRED_ENV_VARS_BY_AUTH_MODE": REQUIRED_ENV_VARS_BY_AUTH_MODE,
    "SOURCE_V2": SOURCE_V2,
    "KEYCLOAK_TRUSTED_CLIENTS": KEYCLOAK_TRUSTED_CLIENTS,
    "EXCLUDED_TOOLS": EXCLUDED_TOOLS,
}


@pytest.mark.parametrize("nome", CONSTANTES)
def test_constante_nao_e_tipo_mutavel(nome):
    valor = CONSTANTES[nome]
    assert not isinstance(valor, TIPOS_MUTAVEIS), (
        f"{nome} voltou a ser {type(valor).__name__}. Congelada em CHATR-153: "
        f"use tuple, frozenset ou MappingProxyType. Se o motivo da reversão foi "
        f"um erro de serialização, converta na borda "
        f"(list(...) / dict(...)), não na definição."
    )


@pytest.mark.parametrize("nome", CONSTANTES)
def test_constante_rejeita_mutacao(nome):
    """Não basta o tipo: a tentativa de mutar tem que falhar de fato."""
    valor = CONSTANTES[nome]

    if isinstance(valor, tuple):
        with pytest.raises(AttributeError):
            valor.append("x")
        return

    if isinstance(valor, frozenset):
        with pytest.raises(AttributeError):
            valor.add("x")
        return

    # MappingProxyType
    with pytest.raises(TypeError):
        valor["chave_nova"] = "x"
    with pytest.raises(AttributeError):
        valor.update({"chave_nova": "x"})


def test_allowed_neighborhoods_tem_definicao_unica():
    """A desduplicação é o item do D7 que corrige risco de bug, não só forma.

    Antes de CHATR-153 o mesmo literal existia em `equipments_tools.py` e em
    `equipments_workflow.py`. Editar só um passaria em todos os testes e a
    tool e o workflow aceitariam listas de bairros diferentes — em silêncio,
    numa whitelist.
    """
    padrao = re.compile(r"^ALLOWED_NEIGHBORHOODS_PONTOS_APOIO\s*[:=]", re.MULTILINE)
    definicoes = [
        caminho.relative_to(PROJECT_ROOT)
        for caminho in (PROJECT_ROOT / "src").rglob("*.py")
        if "tests" not in caminho.parts
        and padrao.search(caminho.read_text(encoding="utf-8"))
    ]
    assert len(definicoes) == 1, (
        f"esperava uma única definição, encontrei {len(definicoes)}: {definicoes}"
    )


def test_labels_de_opcao_nao_tem_registro_paralelo():
    """`_OPTION_REGISTRY` é a origem única dos rótulos que viram botão/lista.

    Até CHATR-153 `templates.py` mantinha `OPCAO_MENU_LABELS`, um segundo mapa
    com seis rótulos idênticos aos do registry, usado só pelo branch de
    fallback do menu de pagamento. Os seis eram iguais — verificados um a um —
    mas nada obrigava: mudar o texto de um botão num arquivo e não no outro
    entregaria rótulos diferentes para o mesmo `value`, dependendo de o
    cidadão ter débito parcelado ou não.

    O critério é reproduzir o rótulo, não usar a chave. Mapas indexados pelos
    mesmos slugs para outro fim são legítimos e não entram aqui: roteamento
    (`tipo_consulta_steps`), configuração de API (`CONSULTA_CONFIGS`) e
    `TIPO_CONSULTA_LABELS`, que alimenta prosa e traz de propósito textos mais
    longos ("CDA" no botão, "Certidão de Dívida Ativa" na mensagem).
    """
    rotulos = {
        chave: opcao["label"]
        for chave, opcao in _OPTION_REGISTRY.items()
        if "label" in opcao
    }
    origem = Path("src/tools/multi_step_service/workflows/divida_ativa/core/models.py")

    paralelos = []
    for caminho in (PROJECT_ROOT / "src").rglob("*.py"):
        relativo = caminho.relative_to(PROJECT_ROOT)
        if "tests" in relativo.parts or relativo == origem:
            continue
        try:
            arvore = ast.parse(caminho.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - defensivo
            continue
        for no in ast.walk(arvore):
            if not isinstance(no, ast.Dict):
                continue
            pares = [
                (chave.value, valor.value)
                for chave, valor in zip(no.keys, no.values)
                if isinstance(chave, ast.Constant)
                and isinstance(valor, ast.Constant)
                and chave.value in rotulos
            ]
            # Espelho puro: todo slug do dicionário reproduz o rótulo do
            # registry. Dois textos coincidirem não basta — `TIPO_CONSULTA_LABELS`
            # compartilha dois e diverge em três, de propósito.
            if len(pares) >= 2 and all(rotulos[k] == v for k, v in pares):
                paralelos.append(
                    f"{relativo}:{no.lineno} {sorted(k for k, _ in pares)}"
                )

    assert not paralelos, (
        f"registro paralelo de rótulos encontrado em {paralelos}. "
        f"A origem única é {origem}; importe `build_options` em vez de "
        f"redeclarar os rótulos."
    )


# --- Fronteiras das sobras do CHATR-153 -----------------------------------
#
# Congelar uma constante é seguro enquanto ela não cruza uma fronteira que
# espera `dict`/`list`. Estes testes cobrem as que cruzam.


def _resposta_serializa(resposta):
    """`json.dumps` sem encoder: o mesmo critério que o `MappingProxyType` cru
    não passa (`Object of type mappingproxy is not JSON serializable`)."""
    return json.loads(json.dumps(resposta))


def test_resposta_indisponivel_do_rock_in_rio_serializa():
    resposta = rock_in_rio_tool._resposta_indisponivel("fonte fora do ar", "shows")

    assert type(resposta["app_oficial"]) is dict
    assert _resposta_serializa(resposta)["app_oficial"] == dict(APP_OFICIAL)


@pytest.mark.asyncio
async def test_resposta_do_rock_in_rio_serializa(monkeypatch):
    async def lineup_ok(**_):
        return LineupCarregado(
            [
                {
                    "data": "2026-09-04",
                    "palco": "Palco Mundo",
                    "artista": "ARTISTA SINTETICO",
                    "slug": "artista-sintetico",
                }
            ],
            0.0,
            "memoria",
        )

    monkeypatch.setattr(rock_in_rio_tool, "obter_lineup", lineup_ok)

    resposta = await rock_in_rio_tool.get_rock_in_rio_lineup()

    assert resposta["disponivel"] is True
    assert type(resposta["app_oficial"]) is dict
    assert _resposta_serializa(resposta)["app_oficial"] == dict(APP_OFICIAL)


@pytest.mark.asyncio
async def test_resposta_de_indisponibilidade_do_rock_in_rio_serializa(monkeypatch):
    async def lineup_fora_do_ar(**_):
        raise LineupIndisponivel("fonte fora do ar e cache vencido")

    monkeypatch.setattr(rock_in_rio_tool, "obter_lineup", lineup_fora_do_ar)

    resposta = await rock_in_rio_tool.get_rock_in_rio_lineup()

    assert resposta["disponivel"] is False
    assert _resposta_serializa(resposta)["app_oficial"] == dict(APP_OFICIAL)


def test_source_v2_vira_dict_antes_de_ir_ao_interceptor():
    """O único uso é `{**SOURCE_V2, ...}`, que devolve `dict`. Passar o
    `SOURCE_V2` cru ao interceptor o reportaria como "mappingproxy"."""
    source = {**SOURCE_V2, "function": "emitir_guia_a_vista_v2"}

    assert type(source) is dict
    assert _resposta_serializa(source) == {
        "source": "mcp",
        "tool": "divida_ativa_v2",
        "function": "emitir_guia_a_vista_v2",
    }


def test_error_source_segue_dict_ate_o_interceptor_aceitar_mapping():
    """`ERROR_SOURCE` NÃO foi congelada em CHATR-153, de propósito.

    Ela vai como `source=` para `InterceptedHTTPClient` e `get_short_url`, que a
    entregam a `send_error_to_interceptor`, e este a serializa com
    `json.dumps(..., cls=_InterceptorJSONEncoder)`. Um `MappingProxyType` não é
    dict: o encoder cai no fallback `type(obj).__name__` e o campo `source` do
    report passa a ser a string "mappingproxy", sem erro nem log.

    Congelar exige antes ensinar `error_interceptor` a aceitar `Mapping`. Quando
    isso entrar, este teste sai e `ERROR_SOURCE` entra em `CONSTANTES`.
    """
    from src.tools.multi_step_service.workflows.iptu_pagamento import (
        pix_page_service,
    )
    from src.tools.multi_step_service.workflows.iptu_pagamento.api import api_service

    assert type(api_service.ERROR_SOURCE) is dict
    assert type(pix_page_service.ERROR_SOURCE) is dict


@pytest.mark.asyncio
async def test_allowlist_de_azp_aceita_frozenset(monkeypatch):
    """`KEYCLOAK_TRUSTED_CLIENTS` é frozenset e chega ao verificador como está:
    o `azp` fora dela é rejeitado e a allowlist vazia segue permissiva."""

    async def jwt_valido(self, token):
        return AccessToken(token=token, client_id="x", scopes=[], claims={"azp": token})

    monkeypatch.setattr(JWTVerifier, "load_access_token", jwt_valido)

    def verificador(allowed_azp):
        return AzpConstrainedJWTVerifier(
            jwks_uri="https://keycloak.example.org/certs",
            issuer="https://keycloak.example.org/realms/carioca",
            algorithm="RS256",
            allowed_azp=allowed_azp,
        )

    restrito = verificador(frozenset({"cliente-confiavel"}))
    assert await restrito.load_access_token("cliente-confiavel") is not None
    assert await restrito.load_access_token("cliente-qualquer") is None

    permissivo = verificador(frozenset())
    assert await permissivo.load_access_token("cliente-qualquer") is not None
