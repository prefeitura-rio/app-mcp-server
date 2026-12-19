"""Prazos dos health checks.

Valor inválido vira o default, com aviso, em vez de derrubar o boot.

Ainda sem consumidor: `src/health/` lê as mesmas variáveis por conta própria até
o CHATR-160, e mudar um default exige mexer nos dois lugares.
"""

from pydantic import field_validator

from src.config.base import BaseConfig, numero_invalido_vale_o_padrao


class HealthConfig(BaseConfig, contexto="health"):
    # Timeout por check. Precisa ser menor que o `timeoutSeconds` do probe.
    HEALTH_CHECK_TIMEOUT_S: float = 2.0
    # Teto para a rodada inteira.
    HEALTH_GLOBAL_TIMEOUT_S: float = 3.0
    # Janela em que o resultado é reaproveitado entre requisições.
    HEALTH_CACHE_TTL_S: float = 10.0
    # Teto da checagem de Redis em `/health/ready`.
    READINESS_REDIS_TIMEOUT_S: float = 2.0
    # Intervalo entre sondagens das tabelas externas do BigQuery.
    EXTERNAL_TABLES_PROBE_INTERVAL_S: float = 300.0

    _tolerante = field_validator("*", mode="before")(numero_invalido_vale_o_padrao)

    @field_validator("EXTERNAL_TABLES_PROBE_INTERVAL_S")
    @classmethod
    def _piso_da_sondagem(cls, valor: float) -> float:
        # Cada ciclo lê a planilha inteira: curto demais, vira carga contínua.
        return max(10.0, valor)
