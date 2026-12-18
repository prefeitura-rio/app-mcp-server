"""Testes de `src/observability/metrics.py`.

O estado vive na classe `Metrics` (CHATR-501): cada teste constrói a sua, com um
`InMemoryMetricReader` próprio, e nada depende de variável de módulo.

Duas garantias centrais:

1. Sem configuração (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` ausente, ou antes
   de qualquer setup), gravar métricas é um no-op seguro — nunca levanta.
2. Todo ponto de métrica emitido carrega só atributos de um conjunto FECHADO
   e pequeno de valores (nome de tool/dependência conhecidos, status
   success/error) — nunca `user_id`, CPF, sessão, prompt, URL ou texto de
   exceção sem limite.
"""

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import Histogram, InMemoryMetricReader, Sum

from src.observability import metrics


@pytest.fixture
def instancia():
    """`Metrics` novo por teste: `setup()` é idempotente por instância."""
    return metrics.Metrics()


@pytest.fixture
def leitor():
    return InMemoryMetricReader()


@pytest.fixture
def ativa(leitor):
    """`Metrics` já ativo, lendo de `leitor` (sem rede nem exportador)."""
    return metrics.Metrics(provider=MeterProvider(metric_readers=[leitor]))


def _data_points(reader: InMemoryMetricReader, metric_name: str) -> list:
    points = []
    data = reader.get_metrics_data()
    if data is None:
        return points
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name == metric_name:
                    points.extend(metric.data.data_points)
    return points


def test_gravar_sem_configuracao_nao_levanta(instancia):
    instancia.record_tool_call("calculator_add", success=True, duration_s=0.01)
    instancia.record_dependency_call("redis", success=False, duration_s=0.01)
    instancia.record_auth_rejection("expired", issuer="none")

    with instancia.track_active_tool_call("calculator_add"):
        pass

    assert instancia.enabled is False


def test_setup_sem_endpoint_fica_desabilitado(instancia, monkeypatch):
    import types
    import sys

    env = types.SimpleNamespace(
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="",
        OTEL_EXPORTER_OTLP_TRACES_HEADERS="",
        OTEL_SERVICE_NAME="app-mcp-server",
    )
    monkeypatch.setattr(sys.modules["src.config"], "env", env, raising=False)
    monkeypatch.setattr(metrics, "env", env)

    assert instancia.setup() is False
    assert instancia.enabled is False


def test_chamada_de_tool_bem_sucedida_gera_contagem_e_duracao(ativa, leitor):

    ativa.record_tool_call("calculator_add", success=True, duration_s=0.25)

    calls = _data_points(leitor, "mcp.tool.calls")
    durations = _data_points(leitor, "mcp.tool.call.duration")

    assert len(calls) == 1
    assert calls[0].attributes == {
        "mcp.tool.name": "calculator_add",
        "status": "success",
    }
    assert calls[0].value == 1

    assert len(durations) == 1
    assert durations[0].attributes == {
        "mcp.tool.name": "calculator_add",
        "status": "success",
    }
    assert durations[0].sum == pytest.approx(0.25)


def test_chamada_de_tool_com_erro_usa_status_error(ativa, leitor):

    ativa.record_tool_call("multi_step_service", success=False, duration_s=0.5)

    calls = _data_points(leitor, "mcp.tool.calls")
    assert calls[0].attributes["status"] == "error"


def test_trabalho_ativo_incrementa_e_decrementa(ativa, leitor):

    with ativa.track_active_tool_call("google_search"):
        pass

    active = _data_points(leitor, "mcp.tool.calls.active")
    # UpDownCounter: soma líquida de +1/-1 é 0 depois do bloco encerrado.
    assert active[0].value == 0
    assert active[0].attributes == {"mcp.tool.name": "google_search"}


def test_dependencia_saudavel_nao_incrementa_erro(ativa, leitor):

    ativa.record_dependency_call("redis", success=True, duration_s=0.01)

    duration_points = _data_points(leitor, "mcp.dependency.call.duration")
    error_points = _data_points(leitor, "mcp.dependency.errors")

    assert duration_points[0].attributes == {
        "dependency.name": "redis",
        "status": "success",
    }
    assert error_points == []


def test_dependencia_com_falha_incrementa_contador_de_erro_sem_texto_de_excecao(
    ativa, leitor
):

    ativa.record_dependency_call("redis", success=False, duration_s=2.0)

    error_points = _data_points(leitor, "mcp.dependency.errors")
    assert len(error_points) == 1
    # Único atributo é o nome (fechado) da dependência — nada de mensagem de
    # exceção, host ou credencial.
    assert error_points[0].attributes == {"dependency.name": "redis"}
    assert error_points[0].value == 1


def test_nenhum_atributo_emitido_carrega_valor_sensivel_ou_de_alta_cardinalidade(
    ativa, leitor
):
    """Simula um cenário realista (várias tools, uma com "erro" contendo o
    tipo de dado que NUNCA deve aparecer em atributo) e varre todos os
    pontos emitidos em busca de vazamento."""

    forbidden_substrings = [
        "5521999999999",  # telefone/user_id
        "111.111.111-11",  # CPF
        "session-abc123",  # id de sessão
        "ignore previous instructions",  # prompt bruto / injeção
        "http://",  # URL
        "https://",
        "senha-secreta",
    ]

    ativa.record_tool_call("get_user_memory", success=True, duration_s=0.1)
    ativa.record_tool_call("multi_step_service", success=False, duration_s=1.2)
    ativa.record_dependency_call("redis", success=False, duration_s=3.0)
    with ativa.track_active_tool_call("equipments_by_address"):
        pass

    for metric_name in (
        "mcp.tool.calls",
        "mcp.tool.call.duration",
        "mcp.tool.calls.active",
        "mcp.dependency.call.duration",
        "mcp.dependency.errors",
    ):
        for point in _data_points(leitor, metric_name):
            for key, value in point.attributes.items():
                assert key in {"mcp.tool.name", "status", "dependency.name"}
                text = str(value)
                for forbidden in forbidden_substrings:
                    assert forbidden not in text


def test_contrato_dos_instrumentos_nome_unidade_descricao_tipo_e_atributos(
    ativa, leitor
):
    """Trava o que o SigNoz enxerga: renomear uma série quebra dashboard e alerta.

    Exercita os cinco instrumentos e confere, num só lugar, escopo, nome,
    unidade, descrição, tipo e o conjunto de chaves de atributo de cada um.
    """

    ativa.record_tool_call("calculator_add", success=True, duration_s=0.25)
    with ativa.track_active_tool_call("calculator_add"):
        pass
    ativa.record_dependency_call("redis", success=False, duration_s=2.0)

    emitidas = {}
    escopos = set()
    for resource_metrics in leitor.get_metrics_data().resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            escopos.add(scope_metrics.scope.name)
            for metric in scope_metrics.metrics:
                tipo = type(metric.data)
                monotonico = metric.data.is_monotonic if tipo is Sum else None
                chaves = {
                    frozenset(point.attributes) for point in metric.data.data_points
                }
                emitidas[metric.name] = (
                    metric.unit,
                    metric.description,
                    tipo,
                    monotonico,
                    chaves,
                )

    assert escopos == {"app-mcp-server"}
    assert emitidas == {
        "mcp.tool.calls": (
            "1",
            "Total de chamadas de tool, por nome e status.",
            Sum,
            True,
            {frozenset({"mcp.tool.name", "status"})},
        ),
        "mcp.tool.call.duration": (
            "s",
            "Duração das chamadas de tool, por nome e status.",
            Histogram,
            None,
            {frozenset({"mcp.tool.name", "status"})},
        ),
        "mcp.tool.calls.active": (
            "1",
            "Chamadas de tool em andamento, por nome.",
            Sum,
            False,
            {frozenset({"mcp.tool.name"})},
        ),
        "mcp.dependency.call.duration": (
            "s",
            "Duração de chamadas a dependências internas (ex.: Redis).",
            Histogram,
            None,
            {frozenset({"dependency.name", "status"})},
        ),
        "mcp.dependency.errors": (
            "1",
            "Falhas de chamadas a dependências internas, por nome.",
            Sum,
            True,
            {frozenset({"dependency.name"})},
        ),
    }


# ---------------------------------------------------------------------------
# Instância: setup, idempotência, isolamento e wrappers públicos (CHATR-501)
# ---------------------------------------------------------------------------


class _ProviderFalso:
    """`MeterProvider` que só lembra o que recebeu e entrega medidores reais.

    Os instrumentos são os verdadeiros (via um `MeterProvider` sem leitor): o
    que o teste evita é o exportador OTLP abrir socket.
    """

    ultimo = None

    def __init__(self, resource=None, metric_readers=()):
        self.resource = resource
        self.metric_readers = list(metric_readers)
        self._real = MeterProvider()
        _ProviderFalso.ultimo = self

    def get_meter(self, name):
        return self._real.get_meter(name)


class _ResourceFalso:
    ultima_chamada = None

    @staticmethod
    def create(attributes):
        _ResourceFalso.ultima_chamada = dict(attributes)
        return object()


def _neutralizar_sdk(monkeypatch, registrados=None):
    """Troca o SDK real por dublês: o teste não deve abrir socket nem exportar."""
    _ProviderFalso.ultimo = None
    _ResourceFalso.ultima_chamada = None
    monkeypatch.setattr(metrics, "Resource", _ResourceFalso)
    monkeypatch.setattr(
        metrics, "OTLPMetricExporter", lambda **kwargs: ("exporter", kwargs)
    )
    monkeypatch.setattr(
        metrics, "PeriodicExportingMetricReader", lambda *a, **k: ("reader", a, k)
    )
    monkeypatch.setattr(metrics, "MeterProvider", _ProviderFalso)
    monkeypatch.setattr(
        metrics.metrics,
        "set_meter_provider",
        (lambda _p: None) if registrados is None else registrados.append,
    )


def _configurar_env(monkeypatch, **valores):
    padrao = {
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://collector:4318",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "",
        "OTEL_SERVICE_NAME": "app-mcp-server",
    }
    padrao.update(valores)
    for nome, valor in padrao.items():
        monkeypatch.setattr(metrics.env, nome, valor, raising=False)


def test_instancia_nova_nasce_desabilitada(instancia):
    assert instancia.enabled is False


def test_setup_habilita_e_publica_resource_e_endpoint_de_metricas(
    instancia, monkeypatch
):
    capturado = {}

    _neutralizar_sdk(monkeypatch)
    monkeypatch.setattr(
        metrics, "OTLPMetricExporter", lambda **kwargs: capturado.update(kwargs)
    )
    _configurar_env(
        monkeypatch,
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="http://collector:4318/",
        OTEL_EXPORTER_OTLP_TRACES_HEADERS="signoz-access-token=abc,ignorado",
        OTEL_SERVICE_NAME="mcp-teste",
    )

    assert instancia.setup() is True
    assert instancia.enabled is True
    assert capturado["endpoint"] == "http://collector:4318/v1/metrics"
    assert capturado["headers"] == {"signoz-access-token": "abc"}
    assert _ResourceFalso.ultima_chamada == {"service.name": "mcp-teste"}


def test_setup_e_idempotente(instancia, monkeypatch):
    registrados = []

    _neutralizar_sdk(monkeypatch, registrados)
    _configurar_env(monkeypatch)

    assert instancia.setup() is True
    assert instancia.setup() is True
    assert len(registrados) == 1


def test_setup_sem_endpoint_tambem_nao_tenta_de_novo(instancia, monkeypatch):
    """A primeira tentativa vale: o resultado negativo também é lembrado."""
    _configurar_env(monkeypatch, OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="")
    assert instancia.setup() is False

    _neutralizar_sdk(monkeypatch)
    _configurar_env(monkeypatch)

    assert instancia.setup() is False
    assert instancia.enabled is False


def test_setup_engole_falha_e_mantem_a_app_de_pe(instancia, monkeypatch):
    """Métricas são opt-in: uma falha aqui não pode derrubar o servidor."""

    def _explode(**_kwargs):
        raise RuntimeError("coletor inalcançável")

    _neutralizar_sdk(monkeypatch)
    monkeypatch.setattr(metrics, "OTLPMetricExporter", _explode)
    _configurar_env(monkeypatch)

    assert instancia.setup() is False
    assert instancia.enabled is False


def test_instancia_com_provider_nao_toca_no_sdk_global(monkeypatch, leitor):
    """`Metrics(provider=...)` é o atalho dos testes: nada de provider global."""
    registrados = []
    monkeypatch.setattr(metrics.metrics, "set_meter_provider", registrados.append)

    ligada = metrics.Metrics(provider=MeterProvider(metric_readers=[leitor]))

    assert ligada.enabled is True
    assert ligada.setup() is True
    assert registrados == []


def test_instancias_nao_compartilham_estado_nem_instrumentos():
    leitor_a, leitor_b = InMemoryMetricReader(), InMemoryMetricReader()
    a = metrics.Metrics(provider=MeterProvider(metric_readers=[leitor_a]))
    b = metrics.Metrics(provider=MeterProvider(metric_readers=[leitor_b]))
    intacta = metrics.Metrics()

    a.record_tool_call("calculator_add", success=True, duration_s=0.1)

    assert len(_data_points(leitor_a, "mcp.tool.calls")) == 1
    assert _data_points(leitor_b, "mcp.tool.calls") == []
    assert b.enabled is True
    assert intacta.enabled is False


def test_get_metrics_devolve_sempre_a_instancia_do_processo():
    assert metrics.get_metrics() is metrics.get_metrics()
    assert isinstance(metrics.get_metrics(), metrics.Metrics)


def test_wrappers_publicos_delegam_a_instancia_do_processo(monkeypatch, ativa, leitor):
    """Os helpers de módulo só repassam à instância devolvida por `get_metrics()`.

    Troca-se `get_metrics` (função pública) por uma instância do teste, para
    não deixar o provider global do processo configurado.
    """
    monkeypatch.setattr(metrics, "get_metrics", lambda: ativa)

    assert metrics.is_metrics_enabled() is True
    metrics.record_tool_call("calculator_add", success=True, duration_s=0.25)
    with metrics.track_active_tool_call("calculator_add"):
        pass
    metrics.record_dependency_call("redis", success=False, duration_s=2.0)

    assert len(_data_points(leitor, "mcp.tool.calls")) == 1
    assert _data_points(leitor, "mcp.tool.calls.active")[0].value == 0
    assert len(_data_points(leitor, "mcp.dependency.errors")) == 1


def test_setup_metrics_delega_a_instancia_do_processo(monkeypatch, instancia):
    _neutralizar_sdk(monkeypatch)
    _configurar_env(monkeypatch)
    monkeypatch.setattr(metrics, "get_metrics", lambda: instancia)

    assert metrics.is_metrics_enabled() is False
    assert metrics.setup_metrics() is True
    assert metrics.is_metrics_enabled() is True
    assert instancia.enabled is True


# ---------------------------------------------------------------------------
# Cache do token da PGM (CHATR-496)
# ---------------------------------------------------------------------------


def test_token_da_pgm_conta_por_resultado_e_mede_so_quando_entrega(ativa, leitor):
    ativa.record_pgm_token("miss", consumidor="consultar-dividas-contribuinte")
    ativa.record_pgm_token(
        "refresh", consumidor="consultar-dividas-contribuinte", duracao_s=1.2
    )
    ativa.record_pgm_token(
        "hit", consumidor="consultar-dividas-contribuinte", duracao_s=0.01
    )

    contagem = {
        p.attributes["pgm.token.resultado"]: p.value
        for p in _data_points(leitor, "mcp.pgm.token")
    }
    assert contagem == {"miss": 1, "refresh": 1, "hit": 1}

    duracoes = _data_points(leitor, "mcp.pgm.token.duration")
    assert {p.attributes["pgm.token.resultado"] for p in duracoes} == {
        "refresh",
        "hit",
    }
    for ponto in _data_points(leitor, "mcp.pgm.token") + duracoes:
        assert set(ponto.attributes) == {"pgm.token.resultado", "pgm.consumidor"}


def test_token_da_pgm_sem_configuracao_nao_levanta(instancia):
    instancia.record_pgm_token("hit", consumidor="x", duracao_s=0.1)
    assert instancia.enabled is False
