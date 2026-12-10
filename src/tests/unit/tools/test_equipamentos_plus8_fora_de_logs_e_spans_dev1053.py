"""
Testes da DEV-1053: o `plus8` do cidadão (célula de ~275 m, que também localiza
a pessoa) não aparece em log, em atributo de span nem em mensagem de exceção da
aplicação.

Antes, a chave de cache do BigQuery (`bq_cache:equipments:cats=<categorias>:
plus8=<plus8>:sql=<hash>`) ia inteira ao atributo de span `cache.key`, ao log de
"cache hit", aos warnings de cache e à mensagem do `BigQueryTimeoutError` da
espera do single-flight (que ainda voltava ao agente em `message`). E
`get_pluscode_coords_equipments` interpolava o `plus8` nas mensagens de timeout
e de erro inesperado. A redação global de logs (`src/utils/pii.py`) não
reconhece o `plus8`: sem tirá-lo na origem, ele ia em claro para o SigNoz.

Invariantes cobertos aqui:
- nenhum log, atributo, evento, status de span nem texto de exceção carrega o
  `plus8`, no acerto, no erro, na espera do single-flight e com o Redis
  degradado, e a mesma chamada repetida (miss e depois hit) continua limpa;
- o report ao error interceptor (`@interceptor` de `get_bigquery_result`), que
  copia os argumentos de tipo `dict` e `list` com o valor, também sai sem o
  `plus8`: o `cache_key_parts` vai só com o que `cache_key_log_parts` permite;
- a chave que chega ao Redis não muda: continua legível e varrível por região
  (`SCAN MATCH bq_cache:equipments:*plus8=<plus8>*`);
- o rótulo de log é lista de permissão: sem `cache_key_log_parts`, nenhuma parte
  da chave vai ao log, e uma parte nova não chega lá sem alguém decidir;
- o que sobra no log segue útil: namespace, categorias e hash do SQL.

Tudo com dados sintéticos; o ambiente é o do CI (`.github/ci.env`).
"""

import asyncio
import fnmatch
import json

import pytest
from google.api_core.exceptions import ServiceUnavailable
from loguru import logger
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from src.tools.equipments import pluscode_service
from src.utils import bigquery, error_interceptor
from src.utils.bigquery import BigQueryQueryError, BigQueryTimeoutError

# Dados sintéticos. O fragmento sem o `+` pega também um vazamento parcial.
ENDERECO = "Rua Quimera Inventada 9182 casa dos fundos"
PLUS8 = "589R2PXQ+"
FRAGMENTO_DO_PLUS8 = "589R2PXQ"
# Um valor que tenta se passar por outras partes da chave.
PLUS8_HOSTIL = "589R2PXQ+:cats=EVIL,sql=00000000"
COORDS = {
    "lat": -22.9471358,
    "lng": -43.3684219,
    "address": "R. Quimera Inventada, 9182 - Bairro Ficticio, Rio de Janeiro - RJ",
    "provider": "Google Maps",
    "bairro_raw": "Bairro Ficticio",
    "bairro_normalizado": "bairro ficticio",
}
LINHAS = [
    {
        "plus8_grid": PLUS8,
        "plus8": "589R2PXR+",
        "id_equipamento": "EQ-SINT-001",
        "categoria": "CRAS",
    }
]


class _RedisFalso:
    """Redis em memória que registra as chaves que o servidor recebe."""

    def __init__(self, atraso_da_escrita: float = 0.0):
        self.store: dict[str, str] = {}
        self.chaves_lidas: list[str] = []
        self._atraso_da_escrita = atraso_da_escrita

    async def get(self, chave):
        self.chaves_lidas.append(chave)
        return self.store.get(chave)

    async def setex(self, chave, _ttl, valor):
        if self._atraso_da_escrita:
            await asyncio.sleep(self._atraso_da_escrita)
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

        # `diagnose=False` como o sink da aplicação (`src/utils/log.py`): o
        # padrão do loguru imprimiria o valor das variáveis locais no traceback.
        ident = logger.add(
            lambda mensagem: self.logs.append(str(mensagem)),
            level="DEBUG",
            format="{message}",
            diagnose=False,
            backtrace=False,
        )
        self._ident = ident

        monkeypatch.setattr(
            bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 5.0, raising=False
        )
        monkeypatch.setattr(
            bigquery.env, "BIGQUERY_CACHE_TTL_SECONDS", 3600, raising=False
        )

        self.geocodificar(PLUS8)
        self.redis_atual(self.redis)
        self.query(linhas=LINHAS)

    def encerrar(self) -> None:
        logger.remove(self._ident)

    def geocodificar(self, plus8: str) -> None:
        async def geocodificar(_address):
            return plus8, dict(COORDS)

        self._monkeypatch.setattr(pluscode_service, "_geocodificar", geocodificar)

    def redis_atual(self, redis) -> None:
        async def cliente():
            return redis

        self._monkeypatch.setattr(bigquery, "get_async_redis_client", cliente)

    def query(self, *, linhas=None, erro=None, atraso: float = 0.0) -> None:
        """O que a execução da query faz: devolve `linhas` ou levanta `erro`,
        depois de `atraso` segundos."""

        async def executar(*_args, **_kwargs):
            self.consultas += 1
            if atraso:
                await asyncio.sleep(atraso)
            if erro is not None:
                raise erro
            return bigquery._QueryOutcome(list(linhas or []), True)

        self._monkeypatch.setattr(bigquery, "_run_query_com_timeout", executar)

    async def buscar(self, categories=("CRAS",)) -> dict:
        return await pluscode_service.get_pluscode_coords_equipments(
            address=ENDERECO, categories=list(categories)
        )

    # ---- o que saiu da aplicação -------------------------------------------

    def texto_dos_logs(self) -> str:
        return "\n".join(self.logs)

    def spans(self):
        return self.exporter.get_finished_spans()

    def texto_dos_spans(self) -> str:
        """Atributos, eventos (inclusive o texto da exceção, que o exportador de
        produção tira, mas o span em memória ainda tem) e status de cada span."""
        saida = []
        for span in self.spans():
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
        return [s for s in self.spans() if s.name == "bigquery.read"][indice]

    def sem_plus8(self, *, extra: str = "") -> None:
        for origem, texto in (
            ("log", self.texto_dos_logs()),
            ("span", self.texto_dos_spans()),
            ("resposta", extra),
        ):
            assert FRAGMENTO_DO_PLUS8 not in texto, f"plus8 no {origem}: {texto!r}"


@pytest.fixture
def amb(monkeypatch):
    ambiente = _Ambiente(monkeypatch)
    yield ambiente
    ambiente.encerrar()


def _rotulo_esperado(categorias: str = "CRAS") -> str:
    return f"bq_cache:equipments:cats={categorias}:sql="


# ---------------------------------------------------------------------------
# Caminho feliz: miss e depois hit, com a mesma chamada repetida
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("plus8", [PLUS8, PLUS8_HOSTIL], ids=["comum", "hostil"])
async def test_miss_e_hit_nao_levam_o_plus8_ao_log_nem_ao_span(amb, plus8):
    amb.geocodificar(plus8)

    primeira = await amb.buscar()
    segunda = await amb.buscar()

    assert primeira["data"] == segunda["data"] == LINHAS
    assert amb.consultas == 1  # a segunda saiu do cache
    amb.sem_plus8(extra=json.dumps([primeira.get("message"), segunda.get("message")]))

    miss, hit = amb.span_de_leitura(0), amb.span_de_leitura(1)
    assert miss.attributes["cache.hit"] is False
    assert hit.attributes["cache.hit"] is True
    # O que sobra no atributo continua dizendo de que cache se trata.
    for span in (miss, hit):
        assert span.attributes["cache.key"].startswith(_rotulo_esperado())
        assert "plus8" not in span.attributes["cache.key"]
    assert (
        f"BigQuery cache hit para chave: {hit.attributes['cache.key']}"
        in amb.texto_dos_logs()
    )


@pytest.mark.asyncio
async def test_chave_do_redis_continua_legivel_e_varrivel_por_regiao(amb):
    """O rótulo é só para log e span: a chave gravada no Redis é a mesma de
    antes, com o `plus8`, para a invalidação por região continuar valendo."""
    await amb.buscar()
    await amb.buscar()

    (chave,) = amb.redis.store
    assert chave.startswith("bq_cache:equipments:cats=CRAS:plus8=589R2PXQ+:sql=")
    assert fnmatch.fnmatchcase(chave, f"bq_cache:equipments:*plus8={PLUS8}*")
    assert not fnmatch.fnmatchcase(chave, "bq_cache:equipments:*plus8=589R2PXR+*")
    assert set(amb.redis.chaves_lidas) == {chave}


@pytest.mark.asyncio
async def test_regioes_diferentes_seguem_em_entradas_diferentes_do_cache(amb):
    """Tirar o `plus8` do rótulo não pode juntar regiões no cache."""
    amb.geocodificar("589R2PXQ+")
    await amb.buscar()
    amb.geocodificar("589R2PXR+")
    await amb.buscar()

    assert len(amb.redis.store) == 2
    assert amb.consultas == 2


# ---------------------------------------------------------------------------
# Erros: mensagem devolvida ao agente, log da tool e texto da exceção
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_espera_do_single_flight_nao_leva_o_plus8_a_mensagem_nem_ao_span(amb):
    """Duas buscas da mesma região ao mesmo tempo: a segunda espera a primeira
    e, se o prazo acaba, o `BigQueryTimeoutError` leva a chave no texto. Ele
    volta ao agente em `message`, vai ao log e ao evento de exceção do span."""
    amb._monkeypatch.setattr(
        bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 0.1, raising=False
    )
    amb.query(linhas=LINHAS, atraso=0.4)

    primeira = asyncio.create_task(amb.buscar())
    await asyncio.sleep(0.02)  # a primeira já segura a chave
    espera = await amb.buscar()
    await primeira

    assert espera["error"] == "Consulta ao BigQuery excedeu o tempo limite"
    # A espera estourou de verdade e a mensagem ainda diz de que se trata.
    assert "single-flight wait timed out" in espera["message"]
    assert _rotulo_esperado() in espera["message"]
    amb.sem_plus8(extra=json.dumps(espera))
    assert "Timeout na consulta de equipamentos" in amb.texto_dos_logs()


@pytest.mark.asyncio
async def test_timeout_da_query_nao_leva_o_plus8_ao_log(amb):
    amb.query(
        erro=BigQueryTimeoutError("BigQuery query execution timed out after 5.0s")
    )

    resposta = await amb.buscar()

    assert resposta["error"] == "Consulta ao BigQuery excedeu o tempo limite"
    logs = amb.texto_dos_logs()
    assert "Timeout na consulta de equipamentos" in logs
    assert "timed out after 5.0s" in logs
    amb.sem_plus8(extra=json.dumps(resposta))


@pytest.mark.asyncio
async def test_erro_inesperado_da_query_nao_leva_o_plus8_ao_log(amb):
    amb.query(erro=BigQueryQueryError("Failed to execute BigQuery query: boom"))

    resposta = await amb.buscar()

    assert resposta["error"] == "Erro inesperado na consulta ao BigQuery"
    logs = amb.texto_dos_logs()
    assert "Erro INESPERADO na consulta de equipamentos" in logs
    assert "Traceback" in logs  # `logger.exception`: o detalhe da falha segue no log
    amb.sem_plus8(extra=json.dumps(resposta))


@pytest.mark.asyncio
async def test_erro_generico_nao_leva_o_plus8_ao_log(amb):
    amb.query(erro=RuntimeError("falha fora do BigQuery"))

    resposta = await amb.buscar()

    assert resposta["error"] == "Erro inesperado ao buscar equipamentos"
    logs = amb.texto_dos_logs()
    assert "Erro INESPERADO ao buscar equipamentos" in logs
    assert "falha fora do BigQuery" in logs
    amb.sem_plus8(extra=json.dumps(resposta))


@pytest.mark.asyncio
async def test_falha_conhecida_do_bigquery_nao_leva_o_plus8_ao_log(amb):
    amb.query(erro=ServiceUnavailable("backend indisponivel"))

    resposta = await amb.buscar()

    assert resposta["error"] == "Erro no request do bigquery"
    assert "Erro no request do bigquery" in amb.texto_dos_logs()
    amb.sem_plus8(extra=json.dumps(resposta))


# ---------------------------------------------------------------------------
# Error interceptor: o `input_body` do report de `get_bigquery_result`
# ---------------------------------------------------------------------------


def _reports_ao_interceptor(mock) -> list[dict]:
    """O que cada `send_error_to_interceptor` recebeu, com o `input_body`
    serializado como o envio real o serializa (parâmetro de query do BigQuery
    vira nome e tipo, sem valor)."""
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


@pytest.mark.asyncio
async def test_report_ao_interceptor_nao_leva_o_plus8_no_input_body(
    amb, block_real_error_interceptor
):
    """O timeout propaga por `get_bigquery_result`, e o `@interceptor` dele
    reporta o erro com os argumentos da chamada: `cache_key_parts` é `dict`, tipo
    que o interceptor copia com o valor, e levava o `plus8` em claro."""
    amb.query(
        erro=BigQueryTimeoutError("BigQuery query execution timed out after 5.0s")
    )

    resposta = await amb.buscar()

    assert resposta["error"] == "Consulta ao BigQuery excedeu o tempo limite"
    reports = [
        r
        for r in _reports_ao_interceptor(block_real_error_interceptor)
        if r["source"]["function"] == "get_bigquery_result"
    ]
    assert len(reports) == 1
    (report,) = reports
    assert report["error_message"] == "BigQuery query execution timed out after 5.0s"
    corpo = report["input_body"]
    # O que ajuda a achar a consulta continua lá...
    assert corpo["cache_namespace"] == "equipments"
    assert corpo["cache_key_parts"] == {"cats": ["CRAS"]}
    assert corpo["query_parameters"] == [
        {"name": "plus8", "type": "STRING"},
        {"name": "longitude", "type": "FLOAT64"},
        {"name": "latitude", "type": "FLOAT64"},
        {"name": "categories", "type": "ARRAY"},
    ]
    # ...e nada do que localiza o cidadão sai, em nenhum report.
    for r in _reports_ao_interceptor(block_real_error_interceptor):
        assert FRAGMENTO_DO_PLUS8 not in json.dumps(r, ensure_ascii=False, default=str)


@pytest.mark.asyncio
async def test_report_da_espera_do_single_flight_nao_leva_o_plus8(
    amb, block_real_error_interceptor
):
    """O texto da exceção e o `input_body` do report, juntos, sem a célula."""
    amb._monkeypatch.setattr(
        bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 0.1, raising=False
    )
    amb.query(linhas=LINHAS, atraso=0.4)

    primeira = asyncio.create_task(amb.buscar())
    await asyncio.sleep(0.02)
    await amb.buscar()
    await primeira

    reports = _reports_ao_interceptor(block_real_error_interceptor)
    assert any("single-flight wait timed out" in r["error_message"] for r in reports)
    for r in reports:
        assert FRAGMENTO_DO_PLUS8 not in json.dumps(r, ensure_ascii=False, default=str)


def test_input_body_do_bigquery_sem_cache_key_log_parts_nao_leva_parte_nenhuma():
    """Lista de permissão também aqui: quem não declara não leva parte da chave,
    e o que não é `dict` não é copiado."""
    corpo = bigquery._input_body_da_leitura(
        ("select 1",), {"cache_key_parts": {"plus8": PLUS8, "cats": ["CRAS"]}}
    )
    assert corpo == {"query": "select 1", "cache_key_parts": {}}

    corpo = bigquery._input_body_da_leitura(
        (),
        {
            "query": "select 1",
            "cache_key_parts": [PLUS8],
            "cache_key_log_parts": ("cats",),
        },
    )
    assert corpo["cache_key_parts"] == "list"
    assert PLUS8 not in json.dumps(corpo)


def test_input_body_do_bigquery_aceita_chamada_posicional_e_tipos_desconhecidos():
    corpo = bigquery._input_body_da_leitura(
        (
            "select 1",
            [],
            50,
            0,
            3.5,
            "equipments",
            {"plus8": PLUS8, "cats": ["A"]},
            "cats",
        ),
        {},
    )

    assert corpo["cache_key_parts"] == {"cats": ["A"]}
    assert corpo["page_size"] == 50
    assert corpo["timeout_seconds"] == 3.5
    assert corpo["cache_namespace"] == "equipments"
    assert PLUS8 not in json.dumps(corpo)
    # Objeto que não é de tipo simples vai só com o nome da classe.
    assert bigquery._input_body_da_leitura((object(),), {})["query"] == "object"


# ---------------------------------------------------------------------------
# Cache degradado: os warnings que citavam a chave
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_valor_corrompido_no_cache_nao_leva_o_plus8_ao_warning(amb):
    await amb.buscar()
    (chave,) = amb.redis.store
    amb.redis.store[chave] = "isto nao e json"

    resposta = await amb.buscar()

    assert resposta["data"] == LINHAS  # tratado como miss e sobrescrito
    logs = amb.texto_dos_logs()
    assert "Valor inválido no cache do BigQuery" in logs
    assert _rotulo_esperado() in logs
    amb.sem_plus8()


@pytest.mark.asyncio
async def test_escrita_sem_orcamento_nao_leva_o_plus8_ao_warning(amb, monkeypatch):
    """O Redis demora mais que o orçamento da chamada: o resultado volta sem
    cachear e o warning não traz a chave."""
    monkeypatch.setattr(bigquery.env, "BIGQUERY_TIMEOUT_SECONDS", 0.2, raising=False)
    amb.redis = _RedisFalso(atraso_da_escrita=1.0)
    amb.redis_atual(amb.redis)

    resposta = await amb.buscar()

    assert resposta["data"] == LINHAS
    logs = amb.texto_dos_logs()
    assert "Orçamento esgotado antes de gravar o cache do BigQuery" in logs
    assert _rotulo_esperado() in logs
    amb.sem_plus8()


@pytest.mark.asyncio
async def test_redis_fora_do_ar_nao_leva_o_plus8_ao_log_e_a_busca_responde(amb):
    amb.redis_atual(_RedisFora())

    resposta = await amb.buscar()

    assert resposta["data"] == LINHAS
    assert "Erro ao ler cache do Redis para BigQuery" in amb.texto_dos_logs()
    amb.sem_plus8(extra=json.dumps(resposta.get("message")))
    assert amb.span_de_leitura().attributes["cache.read_error"] == "ConnectionError"


# ---------------------------------------------------------------------------
# O rótulo de log em si
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sem_cache_key_log_parts_nenhuma_parte_da_chave_vai_ao_span(amb):
    """Lista de permissão: quem não declara o que pode ir ao log não leva parte
    nenhuma, nem a que hoje seria inofensiva."""
    await bigquery.get_bigquery_result(
        "select 1",
        cache_namespace="equipments",
        cache_key_parts={"plus8": PLUS8, "cats": ["CRAS"]},
    )

    chave = amb.span_de_leitura().attributes["cache.key"]
    fingerprint = bigquery._sql_fingerprint("select 1")
    assert chave == f"bq_cache:equipments:sql={fingerprint}"
    amb.sem_plus8()


@pytest.mark.asyncio
async def test_parte_declarada_aparece_e_a_nao_declarada_fica_de_fora(amb):
    await bigquery.get_bigquery_result(
        "select 1",
        cache_namespace="equipments",
        cache_key_parts={"plus8": PLUS8, "cats": ["SAUDE", "CRAS"], "zona": "norte"},
        cache_key_log_parts=("cats", "inexistente"),
    )

    chave = amb.span_de_leitura().attributes["cache.key"]
    fingerprint = bigquery._sql_fingerprint("select 1")
    assert chave == f"bq_cache:equipments:cats=CRAS,SAUDE:sql={fingerprint}"
    amb.sem_plus8()
    # A chave do Redis tem tudo, para continuar identificando a consulta.
    (chave_do_redis,) = amb.redis.store
    assert f"plus8={PLUS8}" in chave_do_redis
    assert "zona=norte" in chave_do_redis


@pytest.mark.asyncio
async def test_sem_namespace_a_chave_segue_sendo_o_hash_opaco(amb):
    await bigquery.get_bigquery_result("select 1")

    chave = amb.span_de_leitura().attributes["cache.key"]
    assert chave.startswith("bq_cache:")
    assert chave == next(iter(amb.redis.store))


def test_rotulo_nao_depende_dos_valores_que_ficaram_de_fora():
    """Duas regiões distintas têm o mesmo rótulo: ele não identifica a célula,
    embora as chaves do Redis delas sejam diferentes."""

    def rotulo(plus8: str) -> tuple[str, str]:
        partes = {"plus8": plus8, "cats": ["CRAS"]}
        chave = bigquery._generate_cache_key("select 1", None, "equipments", partes)
        return chave, bigquery._rotulo_da_chave_para_log(
            chave, "select 1", "equipments", partes, ("cats",)
        )

    chave_a, rotulo_a = rotulo("589R2PXQ+")
    chave_b, rotulo_b = rotulo("589R2PXR+")

    assert chave_a != chave_b
    assert rotulo_a == rotulo_b


# ---------------------------------------------------------------------------
# O que `pluscode_service` declara
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consulta_de_equipamentos_so_deixa_as_categorias_no_rotulo(
    amb, monkeypatch
):
    chamadas = []

    async def ler(**kwargs):
        chamadas.append(kwargs)
        return LINHAS

    monkeypatch.setattr(pluscode_service, "get_bigquery_result", ler)

    await amb.buscar(("CRAS",))

    (kwargs,) = chamadas
    assert kwargs["cache_key_parts"] == {"plus8": PLUS8, "cats": ["CRAS"]}
    assert tuple(kwargs["cache_key_log_parts"]) == ("cats",)


@pytest.mark.asyncio
async def test_instrucoes_tematicas_deixam_o_tema_no_rotulo(amb, monkeypatch):
    chamadas = []

    async def ler(**kwargs):
        chamadas.append(kwargs)
        return []

    monkeypatch.setattr(pluscode_service, "get_bigquery_result", ler)

    await pluscode_service.get_tematic_instructions_for_equipments(tema="educacao")

    (kwargs,) = chamadas
    assert kwargs["cache_key_parts"] == {"tema": "educacao"}
    assert tuple(kwargs["cache_key_log_parts"]) == ("tema",)
