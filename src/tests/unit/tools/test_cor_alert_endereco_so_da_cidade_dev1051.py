"""
Testes da DEV-1051: endereço que o Google só resolve no nível da cidade não vira
a localização do alerta do COR.

O texto do cidadão vai ao Google Maps com `, Rio de Janeiro, RJ` acrescentado, e
o Google responde `status == "OK"` com o resultado da própria cidade para o que
não reconhece. `get_coordinates_google` aceitava esse ponto (Centro), e
`create_cor_alert` o gravava como `latitude`/`longitude` do alerta, com o
`resolved_address` do Google no lugar do texto do cidadão. Como o ponto da
cidade não traz bairro, `geocode_address` ainda fazia reverse geocode dele e o
alerta saía com bairro "centro".

Decisão registrada na issue: resultado só da cidade tem o mesmo desfecho que o
Google fora do ar. O alerta é gravado sem coordenada nem bairro e com o texto
do cidadão preservado no `address`.

Invariantes cobertos aqui, com o HTTP do Google em memória e a escrita no
BigQuery trocada por um espião:
- texto em branco não chega ao Google;
- resultado só da cidade, do estado ou do país (a mesma regra da DEV-1047) não
  vira coordenada, e `geocode_address` não faz reverse geocode dele;
- bairro, rua e resultado sem `types` continuam virando coordenada e bairro;
- `create_cor_alert` grava (e enfileira, em alta/crítica) o alerta sem
  coordenada nem bairro e com o texto do cidadão; com bairro reconhecido, o
  alerta continua com coordenada, bairro e endereço formatado;
- a busca de pontos de apoio de `get_equipments_with_instructions` trata o
  endereço só da cidade como endereço não encontrado, e não como o bairro
  "centro" fora da lista.

Só dados sintéticos.
"""

import httpx
import pytest

from src.tools import cor_alert_tools, equipments_tools
from src.tools.equipments import pluscode_service

GOOGLE_HOST = "maps.googleapis.com"
CIDADE_LAT, CIDADE_LNG = -22.9068, -43.1729
BAIRRO_LAT, BAIRRO_LNG = -23.0005, -43.3659

# Texto sintético, sem rua nem bairro reconhecível.
ENDERECO_SEM_SENTIDO = "zzzzqqqq xxyyzz 00000"
ENDERECO_DO_BAIRRO = "Rua Sintética 10, Bairro Sintético"
ENDERECO_FORMATADO = "R. Sintética, 10 - Bairro Sintético, Rio de Janeiro - RJ, Brasil"
RELATO = "Água na altura do joelho, carros parados"
USER_ID = "usuario-sintetico"

TIPOS_SO_DA_CIDADE = [
    ["locality", "political"],
    ["administrative_area_level_2", "political"],
    ["administrative_area_level_1", "political"],
    ["country", "political"],
    ["colloquial_area", "political"],
    ["political"],
]

TIPOS_COM_RUA_OU_BAIRRO = [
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
]


def _id_dos_tipos(tipos):
    return "sem-types" if tipos is None else "+".join(tipos) or "types-vazio"


class _GoogleTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """Transporte do Google Maps, síncrono e assíncrono: guarda as consultas e
    responde, na ordem, o que estiver em `respostas`."""

    def __init__(self):
        self.consultas = []
        self.respostas = []

    def _responder(self, request):
        assert request.url.host == GOOGLE_HOST
        self.consultas.append(request)
        return httpx.Response(200, json=self.respostas.pop(0))

    def handle_request(self, request):
        return self._responder(request)

    async def handle_async_request(self, request):
        return self._responder(request)

    @property
    def consultas_de_endereco(self):
        return [c for c in self.consultas if "address" in c.url.params]

    @property
    def consultas_de_coordenada(self):
        return [c for c in self.consultas if "latlng" in c.url.params]


@pytest.fixture
def google(monkeypatch):
    """Consultas ao Google Maps (cliente síncrono e assíncrono) em memória."""
    transport = _GoogleTransport()

    class _AsyncClientCapturado(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    class _ClientCapturado(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _AsyncClientCapturado)
    monkeypatch.setattr(httpx, "Client", _ClientCapturado)
    return transport


@pytest.fixture(autouse=True)
def chave_do_google(monkeypatch):
    """Com chave, `geocode_address` tenta o reverse geocode quando falta bairro."""
    monkeypatch.setattr(cor_alert_tools, "GOOGLE_MAPS_API_KEY", "chave-sintetica")


@pytest.fixture
def escritas(monkeypatch):
    """Espião das escritas do alerta: a tabela `cor_alerts` e a fila de despacho."""
    registradas = {"alerta": [], "fila": []}

    async def salvar_alerta(**kwargs):
        registradas["alerta"].append(kwargs)

    async def salvar_na_fila(**kwargs):
        registradas["fila"].append(kwargs)

    monkeypatch.setattr(
        cor_alert_tools, "save_cor_alert_in_bq_background", salvar_alerta
    )
    monkeypatch.setattr(
        cor_alert_tools, "save_cor_alert_to_queue_background", salvar_na_fila
    )
    return registradas


def _resultado(tipos, formatado, lat, lng, componentes=()):
    resultado = {
        "formatted_address": formatado,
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
        ["street_address"],
        ENDERECO_FORMATADO,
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


def _resposta_do_reverse_geocode_do_centro():
    """O que o Google devolveria ao reverse geocode do ponto da cidade: um
    bairro, que o alerta herdaria como se fosse o do cidadão."""
    return {
        "status": "OK",
        "results": [
            {
                "address_components": [
                    {"long_name": "Centro", "types": ["sublocality_level_1"]}
                ]
            }
        ],
    }


# ---------------------------------------------------------------------------
# get_coordinates_google: o que vira coordenada
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("endereco", ["", " ", "   ", "\t\n "])
async def test_texto_em_branco_nao_consulta_o_google(google, endereco):
    assert await cor_alert_tools.get_coordinates_google(endereco) == {}

    assert google.consultas == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tipos", TIPOS_SO_DA_CIDADE, ids=_id_dos_tipos)
async def test_resultado_so_da_cidade_ou_acima_nao_vira_coordenada(google, tipos):
    google.respostas = [_resultado(tipos, "Rio de Janeiro", CIDADE_LAT, CIDADE_LNG)]

    assert await cor_alert_tools.get_coordinates_google(ENDERECO_SEM_SENTIDO) == {}
    assert len(google.consultas) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tipos", TIPOS_COM_RUA_OU_BAIRRO, ids=_id_dos_tipos)
async def test_bairro_rua_e_resultado_sem_tipo_continuam_virando_coordenada(
    google, tipos
):
    google.respostas = [_resultado(tipos, "Local Sintético", BAIRRO_LAT, BAIRRO_LNG)]

    coords = await cor_alert_tools.get_coordinates_google(ENDERECO_DO_BAIRRO)

    assert coords["lat"] == BAIRRO_LAT
    assert coords["lng"] == BAIRRO_LNG
    assert coords["address"] == "Local Sintético"
    assert coords["provider"] == "Google Maps"


@pytest.mark.asyncio
async def test_sem_resultado_do_google_continua_sem_coordenada(google):
    google.respostas = [{"status": "ZERO_RESULTS", "results": []}]

    assert await cor_alert_tools.get_coordinates_google("zzzz") == {}


# ---------------------------------------------------------------------------
# geocode_address: sem coordenada não há reverse geocode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_geocode_so_da_cidade_nao_faz_reverse_geocode_do_ponto_da_cidade(
    google,
):
    google.respostas = [
        _resposta_da_cidade(),
        # Se o reverse geocode fosse feito, o ponto da cidade viraria o bairro.
        _resposta_do_reverse_geocode_do_centro(),
    ]

    assert await cor_alert_tools.geocode_address(ENDERECO_SEM_SENTIDO) == {}

    assert len(google.consultas_de_endereco) == 1
    assert google.consultas_de_coordenada == []


@pytest.mark.asyncio
async def test_geocode_de_bairro_continua_devolvendo_coordenada_e_bairro(google):
    google.respostas = [_resposta_de_bairro()]

    coords = await cor_alert_tools.geocode_address(ENDERECO_DO_BAIRRO)

    assert coords["lat"] == BAIRRO_LAT
    assert coords["lng"] == BAIRRO_LNG
    assert coords["address"] == ENDERECO_FORMATADO
    assert coords["bairro_raw"] == "Bairro Sintético"
    assert coords["bairro_normalizado"] == "bairro sintetico"
    assert google.consultas_de_coordenada == []


@pytest.mark.asyncio
async def test_geocode_sem_bairro_no_resultado_continua_no_reverse_geocode(google):
    """Rua reconhecida, mas sem bairro nos componentes: o reverse geocode da
    coordenada da rua segue como antes."""
    google.respostas = [
        _resultado(["route"], ENDERECO_FORMATADO, BAIRRO_LAT, BAIRRO_LNG),
        {
            "status": "OK",
            "results": [
                {
                    "address_components": [
                        {
                            "long_name": "Bairro Sintético",
                            "types": ["sublocality_level_1"],
                        }
                    ]
                }
            ],
        },
    ]

    coords = await cor_alert_tools.geocode_address(ENDERECO_DO_BAIRRO)

    assert coords["lat"] == BAIRRO_LAT
    assert coords["bairro_normalizado"] == "bairro sintetico"
    assert len(google.consultas_de_coordenada) == 1


# ---------------------------------------------------------------------------
# create_cor_alert: o que o alerta grava
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("severidade", ["baixa", "alta", "critica"])
async def test_alerta_com_endereco_so_da_cidade_vai_sem_coordenada_nem_bairro(
    google, escritas, severidade
):
    google.respostas = [
        _resposta_da_cidade(),
        _resposta_do_reverse_geocode_do_centro(),
    ]

    resultado = await cor_alert_tools.create_cor_alert(
        USER_ID, "alagamento", severidade, RELATO, ENDERECO_SEM_SENTIDO
    )

    assert resultado["success"] is True
    assert google.consultas_de_coordenada == []

    (alerta,) = escritas["alerta"]
    assert alerta["latitude"] is None
    assert alerta["longitude"] is None
    assert alerta["bairro_raw"] is None
    assert alerta["bairro_normalizado"] is None
    # O texto do cidadão fica; "Rio de Janeiro" do Google não entra no lugar dele.
    assert alerta["address"] == ENDERECO_SEM_SENTIDO
    assert alerta["description"] == RELATO

    if severidade == "baixa":
        assert escritas["fila"] == []
    else:
        (na_fila,) = escritas["fila"]
        assert na_fila["latitude"] is None
        assert na_fila["longitude"] is None
        assert na_fila["bairro_raw"] is None
        assert na_fila["bairro_normalizado"] is None
        assert na_fila["address"] == ENDERECO_SEM_SENTIDO


@pytest.mark.asyncio
async def test_alerta_com_bairro_reconhecido_continua_com_coordenada_e_bairro(
    google, escritas
):
    google.respostas = [_resposta_de_bairro()]

    resultado = await cor_alert_tools.create_cor_alert(
        USER_ID, "alagamento", "critica", RELATO, ENDERECO_DO_BAIRRO
    )

    assert resultado["success"] is True
    for gravado in (escritas["alerta"][0], escritas["fila"][0]):
        assert gravado["latitude"] == BAIRRO_LAT
        assert gravado["longitude"] == BAIRRO_LNG
        assert gravado["bairro_raw"] == "Bairro Sintético"
        assert gravado["bairro_normalizado"] == "bairro sintetico"
        assert gravado["address"] == ENDERECO_FORMATADO


# ---------------------------------------------------------------------------
# Pontos de apoio: o teste de bairro também não herda o ponto da cidade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pontos_de_apoio_com_endereco_so_da_cidade_devolve_endereco_nao_encontrado(
    google, monkeypatch
):
    """Antes, o ponto da cidade rendia o bairro "centro" pelo reverse geocode e a
    resposta era "não há pontos de apoio na sua região", como se o cidadão
    estivesse no Centro. Agora é o erro de endereço não encontrado, que manda
    confirmar o endereço, e a busca de equipamentos não chega ao BigQuery."""
    consultas_ao_bigquery = []

    async def get_bigquery_result(**kwargs):
        consultas_ao_bigquery.append(kwargs)
        return []

    monkeypatch.setattr(pluscode_service, "get_bigquery_result", get_bigquery_result)
    monkeypatch.setattr(
        equipments_tools,
        "disparar_em_background",
        lambda coro, nome=None: coro.close(),
    )
    # 1ª: o forward geocode do teste de bairro; 2ª: o do `get_plus8_coords_from_address`
    # da busca. As duas só resolvem a cidade. A do reverse geocode sobra de propósito.
    google.respostas = [
        _resposta_da_cidade(),
        _resposta_da_cidade(),
        _resposta_do_reverse_geocode_do_centro(),
    ]

    resultado = await equipments_tools.get_equipments_with_instructions(
        address=ENDERECO_SEM_SENTIDO, categories=["PONTOS_DE_APOIO"]
    )

    assert set(resultado) == {"error"}
    (erro,) = resultado["error"]
    assert erro["error"] == "Nenhum equipamento encontrado"
    assert "confirme com o usuário" in erro["message"]
    assert "instructions" not in resultado
    assert consultas_ao_bigquery == []
    assert google.consultas_de_coordenada == []
