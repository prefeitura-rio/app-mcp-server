"""Tracing, métricas e o error interceptor."""

from src.config.base import BaseConfig


class ObservabilityConfig(BaseConfig, contexto="observability"):
    OTEL_SERVICE_NAME: str = "app-mcp-server"
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: str | None = None
    OTEL_EXPORTER_OTLP_TRACES_HEADERS: str | None = None
    # Preenchido pela downward API do Kubernetes (`fieldRef: metadata.name`) nos
    # manifests de staging e prod. Vira `k8s.pod.name` no Resource do OTel, que é
    # o que permite atribuir um pico de latência ou erro a uma réplica. Fora do
    # cluster fica vazio e o atributo simplesmente não é publicado.
    K8S_POD_NAME: str = ""
    ERROR_INTERCEPTOR_URL: str
    ERROR_INTERCEPTOR_TOKEN: str
