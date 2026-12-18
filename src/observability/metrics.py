"""Métricas OpenTelemetry (OTel) de baixa cardinalidade para o servidor FastMCP.

Mesma postura defensiva de `src/observability/tracing.py`: 100% opt-in — se
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` não estiver configurado, ou qualquer
etapa da configuração falhar, métricas ficam desabilitadas e a aplicação
continua funcionando normalmente (nenhuma exceção propaga daqui).

O estado mora na classe `Metrics` (CHATR-501, decisão D4 do CHATR-146): se está
habilitada, se o `setup()` já foi tentado e os instrumentos. A instância
do processo (`get_metrics()`) NÃO fica no `AppContext`, pelo mesmo motivo do
`Tracing`: o `MeterProvider` do OTel é global ao processo e `create_app()` o
configura no import, antes de o lifespan existir e de trocar o contexto — o
estado acompanha o provider, não o lifespan. `setup_metrics()`,
`is_metrics_enabled()`, `record_tool_call()`, `track_active_tool_call()` e
`record_dependency_call()` seguem como API pública e só delegam à instância; o
`ToolCallTracingMiddleware` recebe a dele no construtor, e os testes constroem
`Metrics(provider=...)` próprios.

Cardinalidade dos atributos, por instrumento — todos com um conjunto
FECHADO e pequeno de valores possíveis:

- `mcp.tool.name`: nome da tool chamada (~20 valores, os registrados em
  `src/app.py`; nunca o payload/argumentos da chamada).
- `status`: `"success"` ou `"error"` (2 valores).
- `dependency.name`: hoje só `"redis"`.
- `auth.reason`: motivo da recusa de um token, das constantes `MOTIVO_*` de
  `src/middleware/keycloak_verifier.py` (9 valores).
- `auth.issuer`: um dos issuers configurados em `KEYCLOAK_ISSUER`, `"unknown"`
  (JWT de outro issuer) ou `"none"` (não é JWT).
- `auth.azp`: só quando a assinatura conferiu; um client de
  `KEYCLOAK_TRUSTED_CLIENTS` ou `"other"`.
- `pgm.token.resultado`: o que o cache do token da PGM fez (CHATR-496):
  `hit`, `miss`, `refresh`, `invalidated` ou `redis_error` (5 valores).
- `pgm.consumidor`: o consumidor da PGM, constante do código (3 valores).

Nenhum atributo carrega `user_id`, CPF, ID de sessão, prompt do usuário, URL
ou texto de exceção — para isso já existe `/health/detail`
(`src/health/registry.py::sanitize_error`), que sanitiza antes de responder.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
from typing import Iterator, Optional

from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import Counter, Histogram, UpDownCounter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

import src.config.env as env
from src.utils.log import logger

_METER_NAME = "app-mcp-server"

# Do `hit` no Redis (milissegundos) ao teto do pedido de token (15 s).
_LIMITES_DO_TOKEN_PGM_S = (0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 1.5, 2, 3, 5, 10, 15)


class Metrics:
    """Estado, configuração e gravação das métricas OTel do processo.

    `enabled` diz se as métricas foram configuradas com sucesso; a configuração
    já ter sido tentada é o que torna `setup()` idempotente. Os
    instrumentos são atributos da instância e só existem depois de ativada.

    `Metrics(provider=...)` cria uma instância já ativa a partir de um
    `MeterProvider` informado, sem tocar na configuração global do SDK: é o que
    um teste usa para ler os pontos emitidos por um `InMemoryMetricReader`, sem
    rede nem o intervalo do exportador periódico.
    """

    def __init__(self, *, provider: Optional[MeterProvider] = None) -> None:
        self._enabled = False
        self._setup_attempted = False

        self._tool_calls_total: Optional[Counter] = None
        self._tool_call_duration: Optional[Histogram] = None
        self._tool_calls_active: Optional[UpDownCounter] = None
        self._dependency_duration: Optional[Histogram] = None
        self._dependency_errors_total: Optional[Counter] = None
        self._auth_rejected_total: Optional[Counter] = None
        self._pgm_token_total: Optional[Counter] = None
        self._pgm_token_duration: Optional[Histogram] = None

        if provider is not None:
            self._activate(provider)
            self._setup_attempted = True

    @property
    def enabled(self) -> bool:
        """True se as métricas OTel foram configuradas com sucesso."""
        return self._enabled

    def _activate(self, provider: MeterProvider) -> None:
        """(Re)cria os instrumentos a partir de `provider`. Ponto único usado
        tanto por `setup()` (produção, exportador OTLP/HTTP) quanto pelo
        construtor com `provider` (leitor em memória) — os dois caminhos nunca
        divergem em nome/unidade/atributo de instrumento.

        Obtém o `Meter` diretamente de `provider.get_meter(...)`, e não via
        `opentelemetry.metrics.get_meter()` (API global): a API global só aceita
        UM `set_meter_provider()` por processo (chamadas seguintes viram no-op
        com warning), o que quebraria o isolamento entre testes — cada teste
        injeta seu próprio `MeterProvider`/`InMemoryMetricReader` e precisa que
        os instrumentos apontem exatamente para ele.
        """
        meter = provider.get_meter(_METER_NAME)

        self._tool_calls_total = meter.create_counter(
            "mcp.tool.calls",
            unit="1",
            description="Total de chamadas de tool, por nome e status.",
        )
        self._tool_call_duration = meter.create_histogram(
            "mcp.tool.call.duration",
            unit="s",
            description="Duração das chamadas de tool, por nome e status.",
        )
        self._tool_calls_active = meter.create_up_down_counter(
            "mcp.tool.calls.active",
            unit="1",
            description="Chamadas de tool em andamento, por nome.",
        )
        self._dependency_duration = meter.create_histogram(
            "mcp.dependency.call.duration",
            unit="s",
            description="Duração de chamadas a dependências internas (ex.: Redis).",
        )
        self._dependency_errors_total = meter.create_counter(
            "mcp.dependency.errors",
            unit="1",
            description="Falhas de chamadas a dependências internas, por nome.",
        )
        self._auth_rejected_total = meter.create_counter(
            "mcp.auth.rejected",
            unit="1",
            description="Tokens recusados (401), por motivo, issuer e azp.",
        )
        self._pgm_token_total = meter.create_counter(
            "mcp.pgm.token",
            unit="1",
            description="Obtenções do token da PGM, por resultado do cache.",
        )
        self._pgm_token_duration = meter.create_histogram(
            "mcp.pgm.token.duration",
            unit="s",
            description="Tempo para obter o token da PGM (cache ou pedido).",
            # Os limites padrão (0, 5, 10...) poriam cache e pedido no mesmo balde.
            explicit_bucket_boundaries_advisory=_LIMITES_DO_TOKEN_PGM_S,
        )
        self._enabled = True

    def setup(self) -> bool:
        """Configura o `MeterProvider` global com exportação OTLP/HTTP para o SigNoz.

        Idempotente e nunca levanta exceção, igual a `Tracing.setup()`.
        Reaproveita o mesmo `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` de traces como
        base do endpoint de métricas (só o sufixo do path muda, de `/v1/traces`
        para `/v1/metrics`) — o coletor SigNoz aceita ambos os sinais na mesma
        porta 4318.

        Returns:
            bool: True se as métricas foram habilitadas com sucesso.
        """
        if self._setup_attempted:
            return self._enabled
        self._setup_attempted = True

        endpoint = env.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT
        if not endpoint:
            logger.info(
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT não configurado. "
                "Métricas OpenTelemetry permanecerão DESABILITADAS."
            )
            return False

        try:
            headers_raw = env.OTEL_EXPORTER_OTLP_TRACES_HEADERS
            headers = (
                dict(
                    header.split("=", 1)
                    for header in headers_raw.split(",")
                    if "=" in header
                )
                if headers_raw
                else None
            )

            service_name = env.OTEL_SERVICE_NAME or "app-mcp-server"
            metrics_endpoint = endpoint.rstrip("/") + "/v1/metrics"
            otlp_exporter = OTLPMetricExporter(
                endpoint=metrics_endpoint, headers=headers
            )
            reader = PeriodicExportingMetricReader(
                otlp_exporter, export_interval_millis=15000
            )
            provider = MeterProvider(
                resource=Resource.create({"service.name": service_name}),
                metric_readers=[reader],
            )
            # Registro global best-effort: permite que outra instrumentação do
            # processo (ex.: futura auto-instrumentação ASGI) reaproveite este
            # provider via `opentelemetry.metrics.get_meter_provider()`. Não é
            # necessário para os instrumentos desta classe — `_activate()` os
            # cria diretamente a partir de `provider`, então mesmo se este
            # registro global for no-op (outro provider já ativo no processo),
            # as métricas abaixo continuam funcionando.
            metrics.set_meter_provider(provider)
            self._activate(provider)

            logger.info(
                f"Métricas OpenTelemetry habilitadas. service.name={service_name!r} "
                f"endpoint={metrics_endpoint!r}"
            )
            return True
        except Exception as e:
            logger.warning(
                f"Falha ao configurar métricas OpenTelemetry: {e}. Métricas "
                "permanecerão DESABILITADAS, mas a aplicação continuará "
                "funcionando normalmente."
            )
            self._enabled = False
            return False

    def record_tool_call(
        self, tool_name: str, *, success: bool, duration_s: float
    ) -> None:
        """Registra uma chamada de tool concluída (contagem + duração).

        Lê os instrumentos para variáveis locais antes do `is None` check: são
        atributos `Optional[...]`, e só a checagem sobre a cópia local permite
        ao type checker estreitar (`narrow`) o tipo para não-opcional dentro do
        método — checar o atributo diretamente não tem essa garantia.
        """
        counter, histogram = self._tool_calls_total, self._tool_call_duration
        if counter is None or histogram is None:
            return
        attrs = {
            "mcp.tool.name": tool_name,
            "status": "success" if success else "error",
        }
        counter.add(1, attrs)
        histogram.record(duration_s, attrs)

    @contextmanager
    def track_active_tool_call(self, tool_name: str) -> Iterator[None]:
        """Contabiliza `tool_name` como em andamento durante o bloco `with`."""
        counter = self._tool_calls_active
        if counter is None:
            yield
            return
        attrs = {"mcp.tool.name": tool_name}
        counter.add(1, attrs)
        try:
            yield
        finally:
            counter.add(-1, attrs)

    def record_dependency_call(
        self, dependency: str, *, success: bool, duration_s: float
    ) -> None:
        """Registra a duração/falha de uma chamada a uma dependência interna."""
        duration_histogram = self._dependency_duration
        error_counter = self._dependency_errors_total
        if duration_histogram is None or error_counter is None:
            return
        status = "success" if success else "error"
        duration_histogram.record(
            duration_s, {"dependency.name": dependency, "status": status}
        )
        if not success:
            error_counter.add(1, {"dependency.name": dependency})

    def record_auth_rejection(
        self, reason: str, *, issuer: str, azp: Optional[str] = None
    ) -> None:
        """Conta um token recusado (CHATR-497).

        Quem chama já normaliza os rótulos para um conjunto fechado (ver
        `HybridTokenVerifier._registrar_recusa`): `azp` ausente quando a
        assinatura não conferiu.
        """
        counter = self._auth_rejected_total
        if counter is None:
            return
        attrs = {"auth.reason": reason, "auth.issuer": issuer}
        if azp is not None:
            attrs["auth.azp"] = azp
        counter.add(1, attrs)

    def record_pgm_token(
        self,
        resultado: str,
        *,
        consumidor: str,
        duracao_s: Optional[float] = None,
    ) -> None:
        """Registra o que o cache do token da PGM fez (CHATR-496).

        `duracao_s` só no `hit` e no `refresh`, quando o token foi entregue.
        """
        counter = self._pgm_token_total
        histogram = self._pgm_token_duration
        if counter is None or histogram is None:
            return
        attrs = {"pgm.token.resultado": resultado, "pgm.consumidor": consumidor}
        counter.add(1, attrs)
        if duracao_s is not None:
            histogram.record(duracao_s, attrs)


# Instância do processo: o `MeterProvider` do OTel também é um só por processo.
# Atribuída uma única vez, aqui; quem precisa do estado a obtém por
# `get_metrics()`, e os testes constroem `Metrics(provider=...)` próprios.
_metrics = Metrics()


def get_metrics() -> Metrics:
    """Devolve a instância de `Metrics` do processo."""
    return _metrics


def setup_metrics() -> bool:
    """Configura as métricas do processo (`Metrics.setup()`); idempotente."""
    return get_metrics().setup()


def is_metrics_enabled() -> bool:
    """Retorna True se as métricas OTel foram configuradas com sucesso."""
    return get_metrics().enabled


def record_tool_call(tool_name: str, *, success: bool, duration_s: float) -> None:
    """Registra uma chamada de tool concluída na instância do processo."""
    get_metrics().record_tool_call(tool_name, success=success, duration_s=duration_s)


def track_active_tool_call(tool_name: str) -> AbstractContextManager[None]:
    """Contabiliza `tool_name` como em andamento, na instância do processo."""
    return get_metrics().track_active_tool_call(tool_name)


def record_dependency_call(
    dependency: str, *, success: bool, duration_s: float
) -> None:
    """Registra a duração/falha de uma dependência interna na instância do processo."""
    get_metrics().record_dependency_call(
        dependency, success=success, duration_s=duration_s
    )
