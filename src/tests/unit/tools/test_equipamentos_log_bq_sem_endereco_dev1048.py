"""
Testes da DEV-1048: o log de `/tools/equipments` no BigQuery não grava o
endereço digitado pelo cidadão, o endereço formatado pelo Google, a coordenada
nem o `plus8`.

Antes, `get_equipments` mandava o `response` inteiro de
`get_pluscode_coords_equipments` para a tabela `mcp`: `inputs.address` (o texto
digitado), `coords` (endereço formatado, latitude e longitude exatas, provedor e
bairro bruto), `plus8` (célula de ~275 m) e as linhas de equipamento, que
repetem a célula do cidadão em `plus8_grid` e levam a `distancia_metros` até o
ponto exato dele. A resposta ao agente não tinha o endereço; só o log o gravava.

Invariantes cobertos aqui:
- a linha que chega ao buffer do BigQuery (o limite real, `enqueue_bigquery_row`)
  tem só categorias, bairro normalizado, quantidade e ids dos equipamentos;
- nada do endereço, da coordenada, do `plus8`, nem da distância ou da célula
  repetidas nas linhas aparece no `data` gravado, mesmo com CPF e e-mail no
  endereço e com texto do cidadão numa categoria;
- falha do BigQuery e busca sem resultado continuam gravadas, sem o endereço;
- a lista de permissão vale para chave nova: o que o `response` ganhar no futuro
  não vai ao log sem alguém decidir;
- a resposta ao agente não muda: ele continua recebendo as linhas completas.

Tudo com dados sintéticos.
"""

import asyncio
import json

import pytest

from src.tools import equipments_tools
from src.tools.equipments import pluscode_service
from src.tools.equipments.registro_log import montar_registro_de_log
from src.utils import bigquery
from src.utils.bigquery import BigQueryTimeoutError

# Dados sintéticos.
ENDERECO = "Rua Quimera Inventada 9182 casa dos fundos"
ENDERECO_FORMATADO = "R. Quimera Inventada, 9182 - Bairro Ficticio, Rio de Janeiro - RJ"
LATITUDE = -22.9471358
LONGITUDE = -43.3684219
PLUS8 = "589R2PXQ+"
CPF_SINTETICO = "529.982.247-25"
EMAIL_SINTETICO = "cidadao.sintetico@exemplo.invalid"
BAIRRO_NORMALIZADO = "bairro ficticio"
DISTANCIA_A = 48271
DISTANCIA_B = 91357

# Nada disto pode aparecer no `data` gravado.
TRECHOS_PROIBIDOS = (
    "Quimera",
    "Inventada",
    "9182",
    "fundos",
    "Ficticio, Rio",
    "22.9471358",
    "43.3684219",
    "9471358",
    "3684219",
    "589R2PXQ",
    CPF_SINTETICO,
    "529.982.247",
    "cidadao.sintetico",
    "exemplo.invalid",
    str(DISTANCIA_A),
    str(DISTANCIA_B),
    "plus8",
    "plus8_grid",
    "distancia_metros",
    "coords",
    "address",
    "Google Maps",
)

_PADRAO = object()


def _coords() -> dict:
    return {
        "lat": LATITUDE,
        "lng": LONGITUDE,
        "address": ENDERECO_FORMATADO,
        "provider": "Google Maps",
        "bairro_raw": "Bairro Ficticio",
        "bairro_normalizado": BAIRRO_NORMALIZADO,
    }


def _linhas_de_equipamento() -> list[dict]:
    """O que a query devolve: dados públicos do equipamento, mais a célula do
    cidadão (`plus8_grid`) e a distância até o ponto exato dele."""
    return [
        {
            "plus8_grid": PLUS8,
            "plus8": "589R2PXR+",
            "plus10": "589R2PXR+22",
            "distancia_metros": DISTANCIA_A,
            "secretaria_responsavel": "SMAS",
            "categoria": "CRAS",
            "id_equipamento": "EQ-SINT-001",
            "nome_oficial": "CRAS Sintetico Um",
            "logradouro": "Rua Publica Sintetica",
            "numero": "10",
            "bairro": "Bairro Ficticio",
        },
        {
            "plus8_grid": PLUS8,
            "plus8": "589R2PXS+",
            "plus10": "589R2PXS+33",
            "distancia_metros": DISTANCIA_B,
            "secretaria_responsavel": "SMAS",
            "categoria": "CRAS",
            "id_equipamento": "EQ-SINT-002",
            "nome_oficial": "CRAS Sintetico Dois",
            "logradouro": "Avenida Publica Sintetica",
            "numero": "20",
            "bairro": "Bairro Ficticio",
        },
    ]


def _response_de_sucesso(categories=("CRAS",)) -> dict:
    return {
        "inputs": {"address": ENDERECO, "categories": list(categories)},
        "coords": _coords(),
        "plus8": PLUS8,
        "data": _linhas_de_equipamento(),
    }


def _sem_dado_do_cidadao(texto: str) -> None:
    for trecho in TRECHOS_PROIBIDOS:
        assert trecho not in texto, f"dado do cidadão no log: {trecho!r}"


# ---------------------------------------------------------------------------
# montar_registro_de_log
# ---------------------------------------------------------------------------


def test_registro_de_sucesso_tem_so_categorias_bairro_quantidade_e_ids():
    registro = montar_registro_de_log(_response_de_sucesso(), ["CRAS"])

    assert registro == {
        "inputs": {"categories": ["CRAS"]},
        "bairro": BAIRRO_NORMALIZADO,
        "quantidade": 2,
        "ids_equipamentos": ["EQ-SINT-001", "EQ-SINT-002"],
    }
    _sem_dado_do_cidadao(json.dumps(registro, ensure_ascii=False))


def test_registro_de_falha_leva_o_error_e_nunca_o_message():
    """`message` é o texto da exceção, e o da espera do single-flight carrega a
    chave de cache inteira, com o `plus8` do cidadão."""
    response = {
        "error": "Consulta ao BigQuery excedeu o tempo limite",
        "message": (
            "BigQuery single-flight wait timed out for key "
            f"bq_cache:equipments:cats=CRAS:plus8={PLUS8}:sql=0a1b2c3d"
        ),
    }

    registro = montar_registro_de_log(response, ["CRAS"])

    assert registro == {
        "inputs": {"categories": ["CRAS"]},
        "bairro": None,
        "error": "Consulta ao BigQuery excedeu o tempo limite",
    }
    _sem_dado_do_cidadao(json.dumps(registro, ensure_ascii=False))


def test_registro_sem_equipamentos_diz_zero_e_lista_vazia():
    response = _response_de_sucesso()
    response["data"] = []

    registro = montar_registro_de_log(response, [])

    assert registro["quantidade"] == 0
    assert registro["ids_equipamentos"] == []
    assert registro["inputs"] == {"categories": []}


def test_registro_sem_bairro_normalizado_grava_none():
    response = _response_de_sucesso()
    response["coords"]["bairro_normalizado"] = None

    assert montar_registro_de_log(response, ["CRAS"])["bairro"] is None


def test_registro_sem_categorias_aceita_none():
    assert montar_registro_de_log(_response_de_sucesso(), None)["inputs"] == {
        "categories": []
    }


def test_registro_so_leva_o_id_de_cada_equipamento():
    """Campo novo na linha do equipamento (ou lixo no lugar dela) não vai ao
    log: só `id_equipamento`, e só de linha que é dict e tem id."""
    response = _response_de_sucesso()
    response["data"] = [
        {"id_equipamento": "EQ-SINT-001", "endereco_do_cidadao": ENDERECO},
        {"id_equipamento": None, "endereco_do_cidadao": ENDERECO},
        {"endereco_do_cidadao": ENDERECO},
        "linha-que-nao-e-dict",
        {"id_equipamento": 77},
    ]

    registro = montar_registro_de_log(response, ["CRAS"])

    assert registro["ids_equipamentos"] == ["EQ-SINT-001", 77]
    assert registro["quantidade"] == 5
    _sem_dado_do_cidadao(json.dumps(registro, ensure_ascii=False))


def test_data_que_nao_e_lista_nao_vira_quantidade():
    response = _response_de_sucesso()
    response["data"] = {"endereco": ENDERECO}

    registro = montar_registro_de_log(response, ["CRAS"])

    assert "quantidade" not in registro
    assert "ids_equipamentos" not in registro
    _sem_dado_do_cidadao(json.dumps(registro, ensure_ascii=False))


def test_chave_nova_no_response_nao_vai_ao_log():
    """É a razão da lista de permissão: a de bloqueio deixaria passar o campo
    que alguém acrescentar ao `response` amanhã."""
    response = _response_de_sucesso()
    response["geocode_bruto"] = {"formatted_address": ENDERECO_FORMATADO}
    response["coords"]["place_id"] = "place-sintetico"

    registro = montar_registro_de_log(response, ["CRAS"])

    assert set(registro) == {"inputs", "bairro", "quantidade", "ids_equipamentos"}
    assert set(registro["inputs"]) == {"categories"}
    corpo = json.dumps(registro, ensure_ascii=False)
    assert "place-sintetico" not in corpo
    assert "formatted_address" not in corpo


def test_categoria_com_texto_do_cidadao_sai_redigida():
    """`categories` vem do agente, que pode ter copiado a fala do cidadão. As
    categorias de verdade (`CRAS`, `CF`, `PONTOS_DE_APOIO`) passam intactas."""
    hostil = f"{ENDERECO} {EMAIL_SINTETICO}"

    registro = montar_registro_de_log(
        _response_de_sucesso(), ["PONTOS_DE_APOIO", hostil, "CRAS"]
    )

    categorias = registro["inputs"]["categories"]
    assert "CRAS" in categorias
    assert "PONTOS_DE_APOIO" in categorias
    assert len(categorias) == 3
    corpo = json.dumps(categorias, ensure_ascii=False)
    for trecho in ("Quimera", "Inventada", "9182", "cidadao.sintetico", "invalid"):
        assert trecho not in corpo


def test_categoria_comprida_sai_cortada():
    """Texto que o agente copiou da conversa não vai inteiro ao log."""
    narrativa = "minha vizinha idosa mora sozinha " * 20

    registro = montar_registro_de_log(_response_de_sucesso(), ["CRAS", narrativa])

    comprida = max(registro["inputs"]["categories"], key=len)
    assert comprida.startswith(narrativa[:64])
    assert len(comprida) < 100
    assert narrativa[:200] not in comprida
    assert "CRAS" in registro["inputs"]["categories"]


def test_categorias_saem_ordenadas_e_sem_depender_da_ordem_do_set():
    registro = montar_registro_de_log(_response_de_sucesso(), ["CMS", "CF", "CRAS"])

    assert registro["inputs"]["categories"] == ["CF", "CMS", "CRAS"]


# ---------------------------------------------------------------------------
# get_equipments: a linha que chega ao buffer do BigQuery
# ---------------------------------------------------------------------------


class _BigQueryFalso:
    """Troca só as bordas (geocoder, leitura e buffer de escrita) e deixa o
    resto do caminho real: `get_equipments`, `get_pluscode_coords_equipments`,
    `save_response_in_bq_background` e `save_response_in_bq`."""

    def __init__(self, monkeypatch):
        # `(tabela, linha)` de tudo o que chegou ao buffer de escrita.
        self.linhas: list[tuple[str, dict]] = []
        self._tarefas: list[asyncio.Task] = []
        self._monkeypatch = monkeypatch

        monkeypatch.setattr(
            bigquery,
            "enqueue_bigquery_row",
            lambda tabela, linha: self.linhas.append((tabela, linha)),
        )

        def disparar(coro, *, nome=None):
            tarefa = asyncio.get_running_loop().create_task(coro, name=nome)
            self._tarefas.append(tarefa)
            return tarefa

        monkeypatch.setattr(equipments_tools, "disparar_em_background", disparar)
        self.configurar()

    def configurar(self, *, geocodificacao=_PADRAO, leitura=_PADRAO):
        """`geocodificacao` é o par `(plus8, coords)` do geocoder; `leitura` é a
        lista que o BigQuery devolve ou a exceção que levanta."""
        if geocodificacao is _PADRAO:
            geocodificacao = (PLUS8, _coords())

        async def geocodificar(address):
            return geocodificacao

        async def ler_bigquery(**_kwargs):
            if isinstance(leitura, Exception):
                raise leitura
            return _linhas_de_equipamento() if leitura is _PADRAO else leitura

        self._monkeypatch.setattr(pluscode_service, "_geocodificar", geocodificar)
        self._monkeypatch.setattr(pluscode_service, "get_bigquery_result", ler_bigquery)

    async def esperar_gravacao(self) -> None:
        await asyncio.gather(*self._tarefas)

    def de_equipments(self) -> list[tuple[str, dict]]:
        return [(t, r) for t, r in self.linhas if r["endpoint"] == "/tools/equipments"]


@pytest.fixture
def bq(monkeypatch) -> _BigQueryFalso:
    return _BigQueryFalso(monkeypatch)


@pytest.mark.asyncio
async def test_linha_gravada_no_bigquery_nao_leva_endereco_coordenada_nem_plus8(bq):
    resposta = await equipments_tools.get_equipments_with_instructions(
        address=ENDERECO, categories=["CRAS"]
    )
    await bq.esperar_gravacao()

    gravadas = bq.de_equipments()
    assert len(gravadas) == 1
    tabela, linha = gravadas[0]
    assert tabela.endswith(".mcp")
    assert set(linha) == {
        "datetime",
        "endpoint",
        "data",
        "environment",
        "data_particao",
    }
    _sem_dado_do_cidadao(linha["data"])
    assert json.loads(linha["data"]) == {
        "inputs": {"categories": ["CRAS"]},
        "bairro": BAIRRO_NORMALIZADO,
        "quantidade": 2,
        "ids_equipamentos": ["EQ-SINT-001", "EQ-SINT-002"],
    }

    # A resposta ao agente não muda: ele continua recebendo as linhas completas.
    assert resposta["equipamentos"] == _linhas_de_equipamento()
    assert "instructions" in resposta


@pytest.mark.asyncio
async def test_endereco_com_cpf_e_email_nao_chega_a_linha(bq):
    endereco_hostil = f"{ENDERECO}, cpf {CPF_SINTETICO}, {EMAIL_SINTETICO}"

    await equipments_tools.get_equipments_with_instructions(
        address=endereco_hostil, categories=["CRAS"]
    )
    await bq.esperar_gravacao()

    ((_, linha),) = bq.de_equipments()
    _sem_dado_do_cidadao(json.dumps(linha, ensure_ascii=False))


@pytest.mark.asyncio
async def test_categoria_com_endereco_chega_redigida_a_linha(bq):
    await equipments_tools.get_equipments_with_instructions(
        address=ENDERECO, categories=["CRAS", f"{ENDERECO} {EMAIL_SINTETICO}"]
    )
    await bq.esperar_gravacao()

    ((_, linha),) = bq.de_equipments()
    data = json.loads(linha["data"])
    assert "CRAS" in data["inputs"]["categories"]
    corpo = json.dumps(data, ensure_ascii=False)
    for trecho in ("Quimera", "Inventada", "9182", "cidadao.sintetico", "invalid"):
        assert trecho not in corpo


@pytest.mark.asyncio
async def test_falha_do_bigquery_continua_gravada_sem_o_endereco(bq):
    bq.configurar(leitura=BigQueryTimeoutError("BigQuery query execution timed out"))

    resposta = await equipments_tools.get_equipments_with_instructions(
        address=ENDERECO, categories=["CRAS"]
    )
    await bq.esperar_gravacao()

    assert "error" in resposta
    ((_, linha),) = bq.de_equipments()
    data = json.loads(linha["data"])
    assert data == {
        "inputs": {"categories": ["CRAS"]},
        "bairro": None,
        "error": "Consulta ao BigQuery excedeu o tempo limite",
    }
    _sem_dado_do_cidadao(linha["data"])


@pytest.mark.asyncio
async def test_espera_do_single_flight_nao_grava_o_plus8_da_chave_de_cache(
    bq, monkeypatch
):
    """Duas buscas da mesma região e das mesmas categorias ao mesmo tempo: a
    segunda espera a primeira e, se o prazo acaba, o `BigQueryTimeoutError` leva
    a chave de cache no texto. O caminho de leitura é o real; só o cache e a
    execução da query ficam trocados.

    Até o DEV-1053 essa chave levava o `plus8` (`...:plus8=<plus8>:...`) e este
    teste afirmava isso, para provar que o vetor existia; agora o texto leva só
    o rótulo da chave, sem a célula. A linha gravada continua sem o `message`
    de qualquer jeito: a lista de permissão não depende do que o texto traz."""
    monkeypatch.setattr(
        pluscode_service, "get_bigquery_result", bigquery.get_bigquery_result
    )
    monkeypatch.setattr(bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 0.1, raising=False)
    monkeypatch.setattr(bigquery.env, "BIGQUERY_CACHE_TTL_SECONDS", 3600, raising=False)

    async def sem_cache(*_args, **_kwargs):
        return bigquery._CACHE_MISS

    async def nao_grava_cache(*_args, **_kwargs):
        return None

    async def query_lenta(*_args, **_kwargs):
        await asyncio.sleep(0.4)
        return bigquery._QueryOutcome(_linhas_de_equipamento(), True)

    monkeypatch.setattr(bigquery, "_cache_read", sem_cache)
    monkeypatch.setattr(bigquery, "_cache_write", nao_grava_cache)
    monkeypatch.setattr(bigquery, "_run_query_com_timeout", query_lenta)

    # Espiona o `response` que chega ao log, para provar que o vetor existiu.
    responses = []

    def espiar(response, categories=None):
        responses.append(response)
        return montar_registro_de_log(response, categories)

    monkeypatch.setattr(equipments_tools, "montar_registro_de_log", espiar)

    primeira = asyncio.create_task(
        equipments_tools.get_equipments_with_instructions(
            address=ENDERECO, categories=["CRAS"]
        )
    )
    await asyncio.sleep(0.02)  # a primeira já segura a chave
    await equipments_tools.get_equipments_with_instructions(
        address=ENDERECO, categories=["CRAS"]
    )
    await primeira
    await bq.esperar_gravacao()

    # A espera estourou de verdade, e o texto da exceção já não leva o plus8 (DEV-1053)...
    mensagens = [r["message"] for r in responses if "message" in r]
    assert len(mensagens) == 1
    assert "single-flight wait timed out" in mensagens[0]
    assert "plus8" not in mensagens[0]
    assert "589R2PXQ" not in mensagens[0]
    # ...e as duas linhas gravadas, a da espera e a da busca, estão limpas.
    linhas = bq.de_equipments()
    assert len(linhas) == 2
    erros = []
    for _, linha in linhas:
        _sem_dado_do_cidadao(linha["data"])
        data = json.loads(linha["data"])
        assert "message" not in data
        if "error" in data:
            erros.append(data["error"])
    assert erros == ["Consulta ao BigQuery excedeu o tempo limite"]


@pytest.mark.asyncio
async def test_busca_sem_resultado_grava_quantidade_zero(bq):
    bq.configurar(leitura=[])

    resposta = await equipments_tools.get_equipments_with_instructions(
        address=ENDERECO, categories=["CRAS"]
    )
    await bq.esperar_gravacao()

    assert "error" in resposta
    ((_, linha),) = bq.de_equipments()
    data = json.loads(linha["data"])
    assert data["quantidade"] == 0
    assert data["ids_equipamentos"] == []
    assert data["bairro"] == BAIRRO_NORMALIZADO
    _sem_dado_do_cidadao(linha["data"])


@pytest.mark.asyncio
async def test_endereco_nao_geocodificado_nao_grava_linha(bq):
    """Sem coordenadas não há busca nem log: a tool devolve o erro de endereço
    não encontrado (DEV-1047) e nada chega ao buffer do BigQuery."""
    bq.configurar(geocodificacao=(None, None))

    resposta = await equipments_tools.get_equipments_with_instructions(
        address=ENDERECO, categories=["CRAS"]
    )
    await bq.esperar_gravacao()

    assert resposta["error"][0]["error"] == "Nenhum equipamento encontrado"
    assert bq.de_equipments() == []
