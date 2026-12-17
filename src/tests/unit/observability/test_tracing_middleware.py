"""Testes de `ToolCallTracingMiddleware` (src/observability/tracing.py).

Cobre a combinação de tracing e métricas: os dois são opt-in
independentemente um do outro, e nenhum atributo de métrica pode carregar o
`user_id` que o span (canal separado, consumido só em ferramenta de trace) tem
permissão de carregar. Texto de exceção não vai a nenhum dos dois (DEV-640).
"""

import types

import pytest
from mcp.types import CallToolRequestParams
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from src.middleware.request_context import RequestContextMiddleware
from src.observability import metrics, tracing


def _context(tool_name: str, arguments: dict | None = None):
    message = CallToolRequestParams(name=tool_name, arguments=arguments)
    return types.SimpleNamespace(message=message)


async def _com_contexto_de_request(middleware, context, call_next):
    """Roda `middleware` por dentro do `RequestContextMiddleware`, como no app.

    O `user_id` do span vem do `ContextVar` que aquele middleware publica
    (CHATR-148), não mais dos argumentos da tool.
    """

    async def _proximo(ctx):
        return await middleware.on_call_tool(ctx, call_next)

    return await RequestContextMiddleware().on_call_tool(context, _proximo)


@pytest.fixture
def desabilitada():
    """`Metrics` sem provider: nada habilitado, como num processo sem OTel."""
    return metrics.Metrics()


@pytest.fixture
def span_exporter(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "get_tracer", lambda: provider.get_tracer("test"))
    return exporter


@pytest.fixture
def metrics_reader():
    return InMemoryMetricReader()


@pytest.fixture
def ativa(metrics_reader):
    """`Metrics` habilitado, gravando no `metrics_reader` (sem rede)."""
    return metrics.Metrics(provider=MeterProvider(metric_readers=[metrics_reader]))


def _points(reader: InMemoryMetricReader, metric_name: str) -> list:
    points = []
    for resource_metrics in reader.get_metrics_data().resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name == metric_name:
                    points.extend(metric.data.data_points)
    return points


@pytest.mark.asyncio
async def test_passthrough_quando_nada_esta_habilitado(desabilitada):
    middleware = tracing.ToolCallTracingMiddleware(tracing.Tracing(), desabilitada)
    chamado = []

    async def call_next(ctx):
        chamado.append(ctx)
        return "resultado"

    result = await middleware.on_call_tool(_context("calculator_add"), call_next)

    assert result == "resultado"
    assert len(chamado) == 1


@pytest.mark.asyncio
async def test_apenas_metricas_habilitadas_nao_cria_span(
    monkeypatch, metrics_reader, ativa
):
    middleware = tracing.ToolCallTracingMiddleware(tracing.Tracing(), ativa)

    def _explode():
        raise AssertionError("não deveria criar tracer sem tracing habilitado")

    monkeypatch.setattr(tracing, "get_tracer", _explode)

    async def call_next(ctx):
        return {"ok": True}

    await middleware.on_call_tool(_context("calculator_add"), call_next)

    calls = _points(metrics_reader, "mcp.tool.calls")
    assert calls[0].attributes == {
        "mcp.tool.name": "calculator_add",
        "status": "success",
    }


@pytest.mark.asyncio
async def test_tracing_habilitado_cria_span_com_atributos_esperados(
    span_exporter, desabilitada
):
    middleware = tracing.ToolCallTracingMiddleware(
        tracing.Tracing(enabled=True), desabilitada
    )

    async def call_next(ctx):
        return {"ok": True}

    await _com_contexto_de_request(
        middleware,
        _context("get_user_memory", {"user_id": "usuario-sintetico-001"}),
        call_next,
    )

    (span,) = span_exporter.get_finished_spans()
    assert span.attributes["mcp.tool.name"] == "get_user_memory"
    assert span.attributes["mcp.tool.user_id"] == "usuario-sintetico-001"
    assert span.attributes["mcp.tool.success"] is True


@pytest.mark.asyncio
async def test_falha_na_tool_marca_span_e_metrica_como_erro(
    span_exporter, metrics_reader, ativa
):
    middleware = tracing.ToolCallTracingMiddleware(tracing.Tracing(enabled=True), ativa)

    async def call_next(ctx):
        raise ValueError("boom")

    with pytest.raises(ValueError):
        await middleware.on_call_tool(_context("multi_step_service"), call_next)

    (span,) = span_exporter.get_finished_spans()
    assert span.attributes["mcp.tool.success"] is False
    assert span.attributes["error.type"] == "ValueError"
    assert span.status.description is None
    assert "boom" not in repr([dict(e.attributes) for e in span.events])

    calls = _points(metrics_reader, "mcp.tool.calls")
    assert calls[0].attributes["status"] == "error"


@pytest.mark.asyncio
async def test_trabalho_ativo_e_contabilizado_durante_a_execucao(metrics_reader, ativa):
    middleware = tracing.ToolCallTracingMiddleware(tracing.Tracing(), ativa)
    observado_durante_execucao = {}

    async def call_next(ctx):
        active = _points(metrics_reader, "mcp.tool.calls.active")
        observado_durante_execucao["value"] = active[0].value
        return "ok"

    await middleware.on_call_tool(_context("google_search"), call_next)

    assert observado_durante_execucao["value"] == 1

    active_apos = _points(metrics_reader, "mcp.tool.calls.active")
    assert active_apos[0].value == 0


@pytest.mark.asyncio
async def test_metrica_de_tool_call_nunca_carrega_user_id(
    span_exporter, metrics_reader, ativa
):
    """O span pode ter `mcp.tool.user_id` (consumido em ferramenta de trace,
    fora do escopo desta task); a métrica agregada NUNCA pode."""
    middleware = tracing.ToolCallTracingMiddleware(tracing.Tracing(enabled=True), ativa)

    async def call_next(ctx):
        return {"ok": True}

    await _com_contexto_de_request(
        middleware,
        _context("get_user_memory", {"user_id": "usuario-sintetico-001"}),
        call_next,
    )

    calls = _points(metrics_reader, "mcp.tool.calls")
    for point in calls:
        assert set(point.attributes.keys()) == {"mcp.tool.name", "status"}
        assert "usuario-sintetico-001" not in str(point.attributes)


@pytest.mark.asyncio
async def test_middleware_le_o_enabled_da_instancia_que_recebeu(
    span_exporter, desabilitada
):
    """O que liga o span é a instância do construtor, não estado de módulo.

    O mesmo `call_next`, duas instâncias: só a habilitada gera span.
    """
    desligada = tracing.Tracing()
    ligada = tracing.Tracing(enabled=True)

    async def call_next(ctx):
        return {"ok": True}

    await tracing.ToolCallTracingMiddleware(desligada, desabilitada).on_call_tool(
        _context("calculator_add"), call_next
    )
    assert span_exporter.get_finished_spans() == ()

    await tracing.ToolCallTracingMiddleware(ligada, desabilitada).on_call_tool(
        _context("calculator_add"), call_next
    )
    assert len(span_exporter.get_finished_spans()) == 1


@pytest.mark.asyncio
async def test_middleware_grava_no_metrics_que_recebeu_e_nao_no_do_processo(
    monkeypatch, desabilitada
):
    """O mesmo vale para as métricas: a instância do construtor manda.

    A do processo (`get_metrics()`) está habilitada e com leitor próprio; o
    middleware recebeu uma desabilitada e uma habilitada em seguida. Só a
    habilitada recebida grava, e o leitor da instância do processo fica vazio.
    """
    leitor_do_processo = InMemoryMetricReader()
    do_processo = metrics.Metrics(
        provider=MeterProvider(metric_readers=[leitor_do_processo])
    )
    monkeypatch.setattr(metrics, "get_metrics", lambda: do_processo)

    leitor_recebido = InMemoryMetricReader()
    recebida = metrics.Metrics(provider=MeterProvider(metric_readers=[leitor_recebido]))

    async def call_next(ctx):
        return {"ok": True}

    await tracing.ToolCallTracingMiddleware(
        tracing.Tracing(), desabilitada
    ).on_call_tool(_context("calculator_add"), call_next)
    assert leitor_recebido.get_metrics_data() is None

    await tracing.ToolCallTracingMiddleware(tracing.Tracing(), recebida).on_call_tool(
        _context("calculator_add"), call_next
    )

    assert len(_points(leitor_recebido, "mcp.tool.calls")) == 1
    assert leitor_do_processo.get_metrics_data() is None
