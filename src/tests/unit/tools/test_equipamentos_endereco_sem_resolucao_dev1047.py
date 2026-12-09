"""
Testes da DEV-1047: endereço vazio ou que o geocodificador não reconhece não
devolve os equipamentos do Centro como os "mais próximos".

O texto vai ao Google Maps com ` - Rio de Janeiro, RJ` acrescentado, e o Google
responde `status == "OK"` com o resultado da própria cidade para o que não
reconhece. A busca tratava esse ponto (Centro) como o endereço do cidadão.

Invariantes cobertos aqui, com o HTTP do Google em memória e o BigQuery trocado
por um espião:
- texto vazio ou só de espaços não chega ao Google nem ao BigQuery;
- resultado do Google só da cidade, do estado ou do país não vira coordenada;
- endereço sem resultado (`ZERO_RESULTS`) tem o mesmo desfecho: o erro de
  endereço não encontrado, e não uma exceção que estoura o tool call;
- bairro, rua e resultado sem `types` continuam virando coordenada e devolvem
  equipamentos.

Só dados sintéticos.
"""

import httpx
import pytest

from src.tools import equipments_tools
from src.tools.equipments import pluscode_service
from src.tools.equipments import utils as equipments_utils

GOOGLE_HOST = "maps.googleapis.com"
CIDADE_LAT, CIDADE_LNG = -22.9068, -43.1729
BAIRRO_LAT, BAIRRO_LNG = -23.0005, -43.3659

EQUIPAMENTOS_SINTETICOS = [
    {
        "categoria": "CRAS",
        "nome_oficial": "CRAS Sintético",
        "distancia_metros": 120,
    }
]


class _GoogleTransport(httpx.BaseTransport):
    """Transporte síncrono do geocode: guarda as consultas e responde, na
    ordem, o que estiver em `respostas`."""

    def __init__(self):
        self.consultas = []
        self.respostas = []

    def handle_request(self, request):
        assert request.url.host == GOOGLE_HOST
        self.consultas.append(request)
        return httpx.Response(200, json=self.respostas.pop(0))


@pytest.fixture
def google(monkeypatch):
    """Consultas síncronas ao Google Maps capturadas em memória."""
    transport = _GoogleTransport()

    class _ClientCapturado(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _ClientCapturado)
    return transport


@pytest.fixture
def bigquery(monkeypatch):
    """Espião da leitura do BigQuery: devolve as linhas sintéticas e conta."""
    chamadas = []

    async def get_bigquery_result(**kwargs):
        chamadas.append(kwargs)
        return list(EQUIPAMENTOS_SINTETICOS)

    monkeypatch.setattr(pluscode_service, "get_bigquery_result", get_bigquery_result)
    return chamadas


@pytest.fixture
def logs_no_bq(monkeypatch):
    """Troca o disparo da escrita do log no BigQuery e conta quantas houve."""
    disparos = []

    def disparar(coro, nome=None):
        disparos.append(nome)
        coro.close()

    monkeypatch.setattr(equipments_tools, "disparar_em_background", disparar)
    return disparos


def _resultado(tipos, endereco, lat, lng, componentes=()):
    resultado = {
        "formatted_address": endereco,
        "geometry": {"location": {"lat": lat, "lng": lng}},
        "address_components": list(componentes),
    }
    if tipos is not None:
        resultado["types"] = tipos
    return {"status": "OK", "results": [resultado]}


def _resposta_da_cidade():
    return _resultado(
        ["locality", "political"],
        "Rio de Janeiro, State of Rio de Janeiro, Brazil",
        CIDADE_LAT,
        CIDADE_LNG,
    )


def _resposta_de_bairro():
    return _resultado(
        ["political", "sublocality", "sublocality_level_1"],
        "Bairro Sintético, Rio de Janeiro - State of Rio de Janeiro, Brazil",
        BAIRRO_LAT,
        BAIRRO_LNG,
        componentes=[
            {
                "long_name": "Bairro Sintético",
                "short_name": "Bairro Sintético",
                "types": ["sublocality_level_1", "sublocality", "political"],
            }
        ],
    )


def _assert_endereco_nao_encontrado(resultado):
    """O erro que a tool já tinha para endereço sem equipamento: o texto manda o
    agente confirmar o endereço com o usuário."""
    assert set(resultado) == {"error"}
    (erro,) = resultado["error"]
    assert erro["error"] == "Nenhum equipamento encontrado"
    assert "confirme com o usuário" in erro["message"]


# ---------------------------------------------------------------------------
# Geocodificação: o que vira coordenada
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endereco", ["", " ", "   ", "\t\n "])
def test_texto_em_branco_nao_consulta_o_google(google, endereco):
    assert equipments_utils.get_coords_from_google_maps_api(endereco) == {}

    assert google.consultas == []


@pytest.mark.parametrize(
    "tipos",
    [
        ["locality", "political"],
        ["administrative_area_level_2", "political"],
        ["administrative_area_level_1", "political"],
        ["country", "political"],
        ["colloquial_area", "political"],
        ["political"],
    ],
    ids=lambda tipos: "+".join(tipos),
)
def test_resultado_so_da_cidade_ou_acima_nao_vira_coordenada(google, tipos):
    google.respostas = [_resultado(tipos, "Rio de Janeiro", CIDADE_LAT, CIDADE_LNG)]

    assert equipments_utils.get_coords_from_google_maps_api("zzzz qqqq 00000") == {}
    assert len(google.consultas) == 1


@pytest.mark.parametrize(
    "tipos",
    [
        ["political", "sublocality", "sublocality_level_1"],
        ["neighborhood", "political"],
        ["route"],
        ["street_address"],
        ["establishment", "point_of_interest"],
        ["premise"],
        ["postal_code"],
        ["locality", "political", "sublocality"],
        None,
        [],
    ],
    ids=lambda tipos: (
        "sem-types" if tipos is None else "+".join(tipos) or "types-vazio"
    ),
)
def test_bairro_rua_e_resultado_sem_tipo_continuam_virando_coordenada(google, tipos):
    google.respostas = [_resultado(tipos, "Local Sintético", BAIRRO_LAT, BAIRRO_LNG)]

    coords = equipments_utils.get_coords_from_google_maps_api("Local Sintético")

    assert coords["lat"] == BAIRRO_LAT
    assert coords["lng"] == BAIRRO_LNG
    assert coords["provider"] == "Google Maps"


def test_sem_resultado_do_google_continua_sem_coordenada(google):
    google.respostas = [{"status": "ZERO_RESULTS", "results": []}]

    assert equipments_utils.get_coords_from_google_maps_api("zzzz") == {}


def test_plus8_da_cidade_nao_existe_e_o_do_bairro_sim(google):
    google.respostas = [_resposta_da_cidade(), _resposta_de_bairro()]

    assert equipments_utils.get_plus8_coords_from_address("zzzz qqqq") == (None, None)

    plus8, coords = equipments_utils.get_plus8_coords_from_address("Bairro Sintético")
    assert plus8
    assert coords["bairro_raw"] == "Bairro Sintético"


# ---------------------------------------------------------------------------
# A tool: o que o agente recebe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("categorias", [["CRAS"], None], ids=["com_cat", "sem_cat"])
@pytest.mark.parametrize("endereco", ["", "   "], ids=["vazio", "espacos"])
async def test_endereco_em_branco_devolve_erro_sem_google_nem_bigquery(
    google, bigquery, logs_no_bq, endereco, categorias
):
    resultado = await equipments_tools.get_equipments_with_instructions(
        address=endereco, categories=categorias
    )

    _assert_endereco_nao_encontrado(resultado)
    assert google.consultas == []
    assert bigquery == []
    assert logs_no_bq == []


@pytest.mark.asyncio
@pytest.mark.parametrize("categorias", [["CRAS"], None], ids=["com_cat", "sem_cat"])
async def test_texto_que_o_google_resolve_so_na_cidade_devolve_erro(
    google, bigquery, logs_no_bq, categorias
):
    google.respostas = [_resposta_da_cidade()]

    resultado = await equipments_tools.get_equipments_with_instructions(
        address="zzzzqqqq xxyyzz 00000", categories=categorias
    )

    _assert_endereco_nao_encontrado(resultado)
    assert len(google.consultas) == 1
    assert bigquery == []
    assert logs_no_bq == []


@pytest.mark.asyncio
async def test_endereco_nao_encontrado_devolve_o_mesmo_erro_e_nao_excecao(
    google, bigquery, logs_no_bq
):
    google.respostas = [{"status": "ZERO_RESULTS", "results": []}]

    resultado = await equipments_tools.get_equipments_with_instructions(
        address="zzzzqqqq", categories=["CRAS"]
    )

    _assert_endereco_nao_encontrado(resultado)
    assert bigquery == []
    assert logs_no_bq == []


@pytest.mark.asyncio
async def test_bairro_continua_devolvendo_equipamentos(google, bigquery, logs_no_bq):
    google.respostas = [_resposta_de_bairro()]

    resultado = await equipments_tools.get_equipments_with_instructions(
        address="estou no bairro sintético", categories=["CRAS"]
    )

    assert "error" not in resultado
    assert resultado["equipamentos"] == EQUIPAMENTOS_SINTETICOS
    assert "agendamento prévio" in resultado["instructions"]
    (consulta,) = bigquery
    assert consulta["cache_key_parts"]["cats"] == ["CRAS"]
    assert logs_no_bq == ["bq:equipments"]


@pytest.mark.asyncio
async def test_consulta_sem_linhas_continua_devolvendo_o_mesmo_erro(
    google, bigquery, logs_no_bq, monkeypatch
):
    async def sem_linhas(**kwargs):
        return []

    monkeypatch.setattr(pluscode_service, "get_bigquery_result", sem_linhas)
    google.respostas = [_resposta_de_bairro()]

    resultado = await equipments_tools.get_equipments_with_instructions(
        address="Bairro Sintético", categories=["CRAS"]
    )

    _assert_endereco_nao_encontrado(resultado)
    assert logs_no_bq == ["bq:equipments"]


@pytest.mark.asyncio
async def test_o_erro_devolvido_nao_e_compartilhado_entre_chamadas(
    google, bigquery, logs_no_bq
):
    primeiro = await equipments_tools.get_equipments(address="")
    primeiro[0]["error"] = "mutilado"

    segundo = await equipments_tools.get_equipments(address="")

    assert segundo[0]["error"] == "Nenhum equipamento encontrado"
