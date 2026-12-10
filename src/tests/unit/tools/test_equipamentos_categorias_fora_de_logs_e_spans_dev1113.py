"""
Testes da DEV-1113: as categorias que o agente envia a `equipments_by_address`
(`categories`) não vão em claro ao log, ao atributo de span nem ao report do
error interceptor.

`categories` é texto do agente, que pode ter copiado a fala do cidadão numa
categoria, e a redação global de logs (`src/utils/pii.py`) só pega o que tem
formato (CPF, e-mail, telefone), não texto livre. Antes, o valor ia como está,
ordenado, ao rótulo da chave de cache (atributo `cache.key`, log de cache hit,
warnings de cache, mensagem do `BigQueryTimeoutError`), ao `input_body` do report
de `get_bigquery_result` (`cache_key_parts={"cats": ...}`) e ao `input_body` do
report de `get_pluscode_coords_equipments` (o argumento `categories`).

Invariantes cobertos aqui:
- log, span (atributos, eventos e status), texto de exceção, `message` devolvida
  ao agente e os dois reports ao error interceptor saem com as categorias na
  mesma redação e no mesmo teto de tamanho do registro de `/tools/equipments`
  (DEV-1048), no acerto, no erro, na espera do single-flight e com o Redis
  degradado;
- as categorias reais (`CRAS`, `CF`, `PONTOS_DE_APOIO`) seguem legíveis no
  rótulo e nos reports;
- a chave do Redis não muda: segue com as categorias originais, e textos que só
  se distinguem pelo que a redação e o teto tiram continuam em entradas
  diferentes do cache;
- o valor de log é lista de permissão por nome: só a parte permitida em
  `cache_key_log_parts` vai ao log, com o valor que o chamador deu, e o
  `cache_key_log_values` não é copiado ao report como argumento solto.

Tudo com dados sintéticos; o ambiente é o do CI (`.github/ci.env`).
"""

import asyncio
import json

import pytest
from loguru import logger
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from src.tools.equipments import pluscode_service, registro_log
from src.utils import bigquery, error_interceptor
from src.utils.bigquery import BigQueryTimeoutError
from src.utils.pii import resumir_texto_livre

ENDERECO = "Rua Quimera Inventada 9182 casa dos fundos"
PLUS8 = "589R2PXQ+"
COORDS = {
    "lat": -22.9471358,
    "lng": -43.3684219,
    "address": "R. Quimera Inventada, 9182 - Bairro Ficticio, Rio de Janeiro - RJ",
    "provider": "Google Maps",
    "bairro_raw": "Bairro Ficticio",
    "bairro_normalizado": "bairro ficticio",
}
LINHAS = [{"plus8": "589R2PXR+", "id_equipamento": "EQ-SINT-001", "categoria": "CRAS"}]

# Texto sintético que o agente copiou do cidadão numa categoria. O e-mail e o CPF
# têm formato e a redação os pega; o resto da frase não tem, e só o teto de
# tamanho o segura. O teto não é redação: o que cabe nos 64 primeiros caracteres
# e não tem formato passa, o limite que o registro de `/tools/equipments` já tem
# desde a DEV-1048.
EMAIL = "maria.sintetica@exemplo.invalid"
CPF = "529.982.247-25"
CAUDA = "diabetes e nao consegue comprar insulina"
CATEGORIA_HOSTIL = (
    f"meu email e {EMAIL} e meu cpf {CPF} e preciso de ajuda urgente "
    f"porque meu filho tem {CAUDA} todo mes"
)
# O que a redação e o teto deixam dessa categoria.
CATEGORIA_HOSTIL_NO_LOG = (
    "meu email e [e-mail] e meu cpf [cpf] e preciso de ajuda urgente … (+70 chars)"
)
PROIBIDOS = (
    EMAIL,
    "maria.sintetica",
    CPF,
    "529.982",
    "diabetes",
    "insulina",
    "nao consegue",
)


class _RedisFalso:
    """Redis em memória que registra as chaves que o servidor recebe."""

    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, chave):
        return self.store.get(chave)

    async def setex(self, chave, _ttl, valor):
        self.store[chave] = valor


class _RedisFora:
    async def get(self, _chave):
        raise ConnectionError("redis fora do ar")

    async def setex(self, *_args):
        raise ConnectionError("redis fora do ar")


class _Ambiente:
    """As bordas trocadas (geocoder, Redis, execução da query, tracer e
    logger); o caminho de `get_pluscode_coords_equipments` e de
    `get_bigquery_result` é o real."""

    def __init__(self, monkeypatch):
        self.redis = _RedisFalso()
        self.logs: list[str] = []
        self.exporter = InMemorySpanExporter()
        self.consultas = 0
        self._monkeypatch = monkeypatch

        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        monkeypatch.setattr(bigquery, "get_tracer", lambda: provider.get_tracer("t"))

        # `diagnose=False` como o sink da aplicação (`src/utils/log.py`).
        self._ident = logger.add(
            lambda mensagem: self.logs.append(str(mensagem)),
            level="DEBUG",
            format="{message}",
            diagnose=False,
            backtrace=False,
        )
        monkeypatch.setattr(
            bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 5.0, raising=False
        )
        monkeypatch.setattr(
            bigquery.env, "BIGQUERY_CACHE_TTL_SECONDS", 3600, raising=False
        )

        self.geocodificar((PLUS8, dict(COORDS)))
        self.redis_atual(self.redis)
        self.query(linhas=LINHAS)

    def encerrar(self) -> None:
        logger.remove(self._ident)

    def geocodificar(self, resultado) -> None:
        async def geocodificar(_address):
            return resultado

        self._monkeypatch.setattr(pluscode_service, "_geocodificar", geocodificar)

    def redis_atual(self, redis) -> None:
        async def cliente():
            return redis

        self._monkeypatch.setattr(bigquery, "get_async_redis_client", cliente)

    def query(self, *, linhas=None, erro=None, atraso: float = 0.0) -> None:
        async def executar(*_args, **_kwargs):
            self.consultas += 1
            if atraso:
                await asyncio.sleep(atraso)
            if erro is not None:
                raise erro
            return bigquery._QueryOutcome(list(linhas or []), True)

        self._monkeypatch.setattr(bigquery, "_run_query_com_timeout", executar)

    async def buscar(self, categories) -> dict:
        return await pluscode_service.get_pluscode_coords_equipments(
            address=ENDERECO, categories=list(categories)
        )

    # ---- o que saiu da aplicação -------------------------------------------

    def texto_dos_logs(self) -> str:
        return "\n".join(self.logs)

    def texto_dos_spans(self) -> str:
        """Atributos, eventos (inclusive o texto da exceção, que o exportador de
        produção tira, mas o span em memória ainda tem) e status de cada span."""
        saida = []
        for span in self.exporter.get_finished_spans():
            saida.append(
                {
                    "nome": span.name,
                    "atributos": dict(span.attributes or {}),
                    "status": span.status.description,
                    "eventos": [
                        {"nome": e.name, "atributos": dict(e.attributes or {})}
                        for e in span.events
                    ],
                }
            )
        return json.dumps(saida, ensure_ascii=False, default=str)

    def span_de_leitura(self, indice: int = -1):
        return [
            s for s in self.exporter.get_finished_spans() if s.name == "bigquery.read"
        ][indice]

    def sem_o_texto_do_cidadao(self, *, extra: str = "") -> None:
        for origem, texto in (
            ("log", self.texto_dos_logs()),
            ("span", self.texto_dos_spans()),
            ("resposta", extra),
        ):
            for proibido in PROIBIDOS:
                assert proibido not in texto, f"{proibido!r} no {origem}: {texto!r}"


@pytest.fixture
def amb(monkeypatch):
    ambiente = _Ambiente(monkeypatch)
    yield ambiente
    ambiente.encerrar()


def _reports_ao_interceptor(mock) -> list[dict]:
    """O que cada `send_error_to_interceptor` recebeu, com o `input_body`
    serializado como o envio real o serializa."""
    reports = []
    for chamada in mock.await_args_list:
        kwargs = dict(chamada.kwargs)
        kwargs["input_body"] = json.loads(
            json.dumps(
                kwargs["input_body"],
                ensure_ascii=False,
                cls=error_interceptor._InterceptorJSONEncoder,
            )
        )
        reports.append(kwargs)
    return reports


def _sem_o_texto_do_cidadao_nos_reports(reports: list[dict]) -> None:
    for r in reports:
        texto = json.dumps(r, ensure_ascii=False, default=str)
        for proibido in PROIBIDOS:
            assert proibido not in texto, f"{proibido!r} no report: {texto!r}"


# ---------------------------------------------------------------------------
# Caminho feliz: miss e depois hit, com a mesma chamada repetida
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_miss_e_hit_nao_levam_o_texto_da_categoria_ao_log_nem_ao_span(amb):
    categorias = ["CRAS", CATEGORIA_HOSTIL]

    primeira = await amb.buscar(categorias)
    segunda = await amb.buscar(categorias)

    assert primeira["data"] == segunda["data"] == LINHAS
    assert amb.consultas == 1  # a segunda saiu do cache
    # A resposta ao agente não muda: ele recebe de volta o que mandou.
    assert primeira["inputs"]["categories"] == categorias
    amb.sem_o_texto_do_cidadao()

    miss, hit = amb.span_de_leitura(0), amb.span_de_leitura(1)
    assert miss.attributes["cache.hit"] is False
    assert hit.attributes["cache.hit"] is True
    rotulo = hit.attributes["cache.key"]
    assert miss.attributes["cache.key"] == rotulo
    # O que sobra continua dizendo de que cache e de que categorias se trata.
    esperado = registro_log.categorias_para_log(categorias)
    assert esperado == ["CRAS", CATEGORIA_HOSTIL_NO_LOG]
    assert rotulo.startswith("bq_cache:equipments:cats=CRAS,")
    assert "[e-mail]" in rotulo and "[cpf]" in rotulo
    assert "plus8" not in rotulo
    assert f"BigQuery cache hit para chave: {rotulo}" in amb.texto_dos_logs()


@pytest.mark.asyncio
async def test_categorias_reais_seguem_legiveis_no_rotulo(amb):
    await amb.buscar(["PONTOS_DE_APOIO", "CRAS", "CF", "EQUIPE DA FAMILIA"])

    rotulo = amb.span_de_leitura().attributes["cache.key"]
    fingerprint = rotulo.rsplit("sql=", 1)[1]
    assert rotulo == (
        "bq_cache:equipments:cats=CF,CRAS,EQUIPE%20DA%20FAMILIA,PONTOS_DE_APOIO"
        f":sql={fingerprint}"
    )


@pytest.mark.asyncio
async def test_sem_categorias_o_rotulo_segue_o_de_antes(amb):
    await amb.buscar([])

    rotulo = amb.span_de_leitura().attributes["cache.key"]
    fingerprint = rotulo.rsplit("sql=", 1)[1]
    assert rotulo == f"bq_cache:equipments:cats=:sql={fingerprint}"


# ---------------------------------------------------------------------------
# A chave do Redis não muda
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chave_do_redis_segue_com_as_categorias_originais(amb):
    await amb.buscar(["CRAS", CATEGORIA_HOSTIL])

    (chave,) = amb.redis.store
    categoria_na_chave = bigquery._normalize_cache_part(CATEGORIA_HOSTIL)
    assert chave.startswith(f"bq_cache:equipments:cats=CRAS,{categoria_na_chave}:")
    assert ":plus8=589R2PXQ+:sql=" in chave


@pytest.mark.asyncio
async def test_textos_que_so_se_distinguem_pelo_que_o_log_tira_seguem_em_entradas_diferentes(
    amb,
):
    """O rótulo junta o que a redação e o teto igualam, mas o cache não pode
    juntar: a query filtra pelo texto original e as respostas podem diferir."""
    outro_email = CATEGORIA_HOSTIL.replace(EMAIL, "outra.sintetica@exemplo.invalid")
    outra_cauda = CATEGORIA_HOSTIL.replace("todo mes", "todo dia")
    categorias = [CATEGORIA_HOSTIL, outro_email, outra_cauda]
    for categoria in categorias:
        assert registro_log.categorias_para_log([categoria]) == [
            CATEGORIA_HOSTIL_NO_LOG
        ]
        await amb.buscar([categoria])

    assert len(amb.redis.store) == 3
    assert amb.consultas == 3
    rotulos = {
        s.attributes["cache.key"]
        for s in amb.exporter.get_finished_spans()
        if s.name == "bigquery.read"
    }
    assert len(rotulos) == 1  # o log os vê iguais, e é o que se quer


# ---------------------------------------------------------------------------
# Erros: mensagem devolvida ao agente, log da tool e texto da exceção
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_espera_do_single_flight_nao_leva_o_texto_a_mensagem_nem_ao_span(amb):
    """Duas buscas iguais ao mesmo tempo: a segunda espera a primeira e, se o
    prazo acaba, o `BigQueryTimeoutError` leva o rótulo no texto. Ele volta ao
    agente em `message`, vai ao log e ao evento de exceção do span."""
    amb._monkeypatch.setattr(
        bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 0.1, raising=False
    )
    amb.query(linhas=LINHAS, atraso=0.4)
    categorias = ["CRAS", CATEGORIA_HOSTIL]

    primeira = asyncio.create_task(amb.buscar(categorias))
    await asyncio.sleep(0.02)  # a primeira já segura a chave
    espera = await amb.buscar(categorias)
    await primeira

    assert espera["error"] == "Consulta ao BigQuery excedeu o tempo limite"
    assert "single-flight wait timed out" in espera["message"]
    # A mensagem ainda diz de que se trata, com a categoria redigida.
    assert "cats=CRAS," in espera["message"]
    assert "[e-mail]" in espera["message"]
    amb.sem_o_texto_do_cidadao(extra=json.dumps(espera))


@pytest.mark.asyncio
async def test_valor_corrompido_no_cache_nao_leva_o_texto_ao_warning(amb):
    categorias = ["CRAS", CATEGORIA_HOSTIL]
    await amb.buscar(categorias)
    (chave,) = amb.redis.store
    amb.redis.store[chave] = "isto nao e json"

    resposta = await amb.buscar(categorias)

    assert resposta["data"] == LINHAS  # tratado como miss e sobrescrito
    logs = amb.texto_dos_logs()
    assert "Valor inválido no cache do BigQuery" in logs
    assert "cats=CRAS," in logs
    amb.sem_o_texto_do_cidadao()


@pytest.mark.asyncio
async def test_escrita_sem_orcamento_nao_leva_o_texto_ao_warning(amb, monkeypatch):
    class _RedisLento(_RedisFalso):
        async def setex(self, chave, _ttl, valor):
            await asyncio.sleep(1.0)

    monkeypatch.setattr(bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 0.2, raising=False)
    amb.redis_atual(_RedisLento())

    resposta = await amb.buscar(["CRAS", CATEGORIA_HOSTIL])

    assert resposta["data"] == LINHAS
    logs = amb.texto_dos_logs()
    assert "Orçamento esgotado antes de gravar o cache do BigQuery" in logs
    assert "cats=CRAS," in logs
    amb.sem_o_texto_do_cidadao()


@pytest.mark.asyncio
async def test_redis_fora_do_ar_nao_leva_o_texto_ao_log_e_a_busca_responde(amb):
    amb.redis_atual(_RedisFora())

    resposta = await amb.buscar(["CRAS", CATEGORIA_HOSTIL])

    assert resposta["data"] == LINHAS
    assert "Erro ao ler cache do Redis para BigQuery" in amb.texto_dos_logs()
    amb.sem_o_texto_do_cidadao(extra=json.dumps(resposta.get("message")))


# ---------------------------------------------------------------------------
# Error interceptor: o `input_body` dos dois reports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_report_da_leitura_ao_interceptor_leva_as_categorias_redigidas(
    amb, block_real_error_interceptor
):
    """O timeout propaga por `get_bigquery_result`, e o `@interceptor` dele
    reporta o erro com `cache_key_parts`, que levava as categorias em claro."""
    amb.query(
        erro=BigQueryTimeoutError("BigQuery query execution timed out after 5.0s")
    )

    resposta = await amb.buscar(["CRAS", CATEGORIA_HOSTIL])

    assert resposta["error"] == "Consulta ao BigQuery excedeu o tempo limite"
    reports = _reports_ao_interceptor(block_real_error_interceptor)
    (leitura,) = [
        r for r in reports if r["source"]["function"] == "get_bigquery_result"
    ]
    corpo = leitura["input_body"]
    assert corpo["cache_namespace"] == "equipments"
    assert corpo["cache_key_parts"] == {"cats": ["CRAS", CATEGORIA_HOSTIL_NO_LOG]}
    assert "cache_key_log_values" not in corpo
    assert corpo["query_parameters"] == [
        {"name": "plus8", "type": "STRING"},
        {"name": "longitude", "type": "FLOAT64"},
        {"name": "latitude", "type": "FLOAT64"},
        {"name": "categories", "type": "ARRAY"},
    ]
    _sem_o_texto_do_cidadao_nos_reports(reports)
    assert "589R2PXQ" not in json.dumps(reports, ensure_ascii=False, default=str)


@pytest.mark.asyncio
async def test_report_da_espera_do_single_flight_leva_as_categorias_redigidas(
    amb, block_real_error_interceptor
):
    amb._monkeypatch.setattr(
        bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 0.1, raising=False
    )
    amb.query(linhas=LINHAS, atraso=0.4)
    categorias = ["CRAS", CATEGORIA_HOSTIL]

    primeira = asyncio.create_task(amb.buscar(categorias))
    await asyncio.sleep(0.02)
    await amb.buscar(categorias)
    await primeira

    reports = _reports_ao_interceptor(block_real_error_interceptor)
    assert any("single-flight wait timed out" in r["error_message"] for r in reports)
    _sem_o_texto_do_cidadao_nos_reports(reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("posicional", [False, True], ids=["nome", "posicao"])
async def test_report_da_busca_ao_interceptor_leva_as_categorias_redigidas(
    amb, block_real_error_interceptor, posicional
):
    """Endereço que não vira coordenada: `GeocodingError` sobe pelo
    `@interceptor` de `get_pluscode_coords_equipments`, que copiava a lista
    `categories` com o valor."""
    amb.geocodificar((None, None))
    categorias = ["CRAS", CATEGORIA_HOSTIL]

    with pytest.raises(pluscode_service.GeocodingError):
        if posicional:
            await pluscode_service.get_pluscode_coords_equipments(ENDERECO, categorias)
        else:
            await pluscode_service.get_pluscode_coords_equipments(
                address=ENDERECO, categories=categorias
            )

    reports = _reports_ao_interceptor(block_real_error_interceptor)
    (busca,) = reports
    assert busca["source"]["function"] == "get_pluscode_coords_equipments"
    assert busca["input_body"] == {
        "address": resumir_texto_livre(ENDERECO),
        "categories": ["CRAS", CATEGORIA_HOSTIL_NO_LOG],
    }
    _sem_o_texto_do_cidadao_nos_reports(reports)
    assert "Quimera" not in json.dumps(reports, ensure_ascii=False)


@pytest.mark.asyncio
async def test_report_da_busca_sem_categorias_nao_inventa_o_argumento(
    amb, block_real_error_interceptor
):
    amb.geocodificar((None, None))

    with pytest.raises(pluscode_service.GeocodingError):
        await pluscode_service.get_pluscode_coords_equipments(address=ENDERECO)

    (busca,) = _reports_ao_interceptor(block_real_error_interceptor)
    assert busca["input_body"] == {"address": resumir_texto_livre(ENDERECO)}


def test_input_body_da_busca_com_argumento_de_tipo_inesperado_cai_para_o_tipo():
    """`categories` que não é lista não pode levar o valor ao report: a extração
    levanta e o interceptor reduz tudo a nome e tipo."""
    with pytest.raises(TypeError):
        pluscode_service._input_body_da_busca((ENDERECO,), {"categories": 5})

    corpo = error_interceptor._build_input_body(
        pluscode_service.get_pluscode_coords_equipments.__wrapped__,
        (ENDERECO,),
        {"categories": 5},
        pluscode_service._input_body_da_busca,
        (),
    )
    assert corpo == {"address": "str", "categories": "int"}


def test_input_body_da_busca_com_categorias_none_leva_lista_vazia():
    corpo = pluscode_service._input_body_da_busca((ENDERECO, None), {})
    assert corpo == {"address": resumir_texto_livre(ENDERECO), "categories": []}


# ---------------------------------------------------------------------------
# `categorias_para_log`
# ---------------------------------------------------------------------------


def test_categorias_para_log_trata_texto_unico_como_uma_categoria():
    """Uma `str` é iterável: sem tratar, a fala inteira virava caracteres soltos."""
    assert registro_log.categorias_para_log("CRAS") == ["CRAS"]
    assert registro_log.categorias_para_log(f"meu email e {EMAIL}") == [
        "meu email e [e-mail]"
    ]


@pytest.mark.parametrize("vazio", [None, [], ()])
def test_categorias_para_log_sem_categorias(vazio):
    assert registro_log.categorias_para_log(vazio) == []


def test_categorias_para_log_e_estavel_com_a_ordem_que_a_busca_nao_garante():
    assert registro_log.categorias_para_log({"CRAS", "CF", "CMS"}) == [
        "CF",
        "CMS",
        "CRAS",
    ]


# ---------------------------------------------------------------------------
# O valor de log em si (`cache_key_log_values`)
# ---------------------------------------------------------------------------

_PARTES = {"plus8": PLUS8, "cats": ["CRAS", CATEGORIA_HOSTIL], "zona": "norte"}


def test_valor_de_log_so_vale_para_parte_permitida():
    permitidas = bigquery._partes_permitidas_no_log(
        _PARTES,
        ("cats",),
        {"cats": ["CRAS"], "plus8": "x", "zona": "y", "inexistente": "z"},
    )

    # Só a parte permitida, com o valor do chamador; o valor dado a quem não foi
    # permitido não faz a parte entrar.
    assert permitidas == {"cats": ["CRAS"]}


def test_parte_permitida_sem_valor_de_log_leva_o_valor_da_chave():
    """Quem declara a parte decide se ela precisa de redação: sem o valor de log
    o comportamento é o da DEV-1053."""
    assert bigquery._partes_permitidas_no_log(_PARTES, ("zona",), {"cats": []}) == {
        "zona": "norte"
    }
    assert bigquery._partes_permitidas_no_log(_PARTES, ("zona",)) == {"zona": "norte"}


@pytest.mark.parametrize("valores", ["cats", ["cats"], 3, object()])
def test_valor_de_log_que_nao_e_dict_e_ignorado(valores):
    assert bigquery._partes_permitidas_no_log(_PARTES, ("zona",), valores) == {
        "zona": "norte"
    }


def test_rotulo_usa_o_valor_de_log_e_nao_o_da_chave():
    chave = bigquery._generate_cache_key("select 1", None, "equipments", _PARTES)
    rotulo = bigquery._rotulo_da_chave_para_log(
        chave,
        "select 1",
        "equipments",
        _PARTES,
        ("cats",),
        {"cats": registro_log.categorias_para_log(_PARTES["cats"])},
    )

    fingerprint = bigquery._sql_fingerprint("select 1")
    assert rotulo.startswith("bq_cache:equipments:cats=CRAS,")
    assert rotulo.endswith(f":sql={fingerprint}")
    for proibido in (*PROIBIDOS, "plus8", "zona"):
        assert proibido not in rotulo
    # A chave do Redis é a de antes: o valor de log não a toca.
    assert EMAIL.replace(":", "%3A") in chave


def test_input_body_do_bigquery_usa_o_valor_de_log_e_nao_copia_o_argumento():
    corpo = bigquery._input_body_da_leitura(
        ("select 1",),
        {
            "cache_namespace": "equipments",
            "cache_key_parts": _PARTES,
            "cache_key_log_parts": ("cats",),
            "cache_key_log_values": {"cats": ["CRAS"]},
        },
    )

    assert corpo["cache_key_parts"] == {"cats": ["CRAS"]}
    assert "cache_key_log_values" not in corpo
    assert corpo["cache_key_log_parts"] == "tuple"  # o interceptor não a copia
    texto = json.dumps(corpo, ensure_ascii=False, default=str)
    for proibido in (*PROIBIDOS, "plus8", "norte"):
        assert proibido not in texto


def test_input_body_do_bigquery_aceita_o_valor_de_log_por_posicao():
    corpo = bigquery._input_body_da_leitura(
        (
            "select 1",
            [],
            50,
            0,
            3.5,
            "equipments",
            {"plus8": PLUS8, "cats": [CATEGORIA_HOSTIL]},
            ("cats",),
            {"cats": ["[redigida]"]},
        ),
        {},
    )

    assert corpo["cache_key_parts"] == {"cats": ["[redigida]"]}
    assert "cache_key_log_values" not in corpo


# ---------------------------------------------------------------------------
# O que `pluscode_service` declara
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consulta_de_equipamentos_declara_o_valor_redigido_das_categorias(
    amb, monkeypatch
):
    chamadas = []

    async def ler(**kwargs):
        chamadas.append(kwargs)
        return LINHAS

    monkeypatch.setattr(pluscode_service, "get_bigquery_result", ler)

    await amb.buscar(["CRAS", CATEGORIA_HOSTIL])

    (kwargs,) = chamadas
    # A chave do Redis (e a query) seguem com o texto original...
    assert kwargs["cache_key_parts"] == {
        "plus8": PLUS8,
        "cats": ["CRAS", CATEGORIA_HOSTIL],
    }
    # ...e só o log leva o redigido.
    assert tuple(kwargs["cache_key_log_parts"]) == ("cats",)
    assert kwargs["cache_key_log_values"] == {"cats": ["CRAS", CATEGORIA_HOSTIL_NO_LOG]}
    parametro = [p for p in kwargs["query_parameters"] if p.name == "categories"]
    assert parametro[0].values == ["CRAS", CATEGORIA_HOSTIL]
