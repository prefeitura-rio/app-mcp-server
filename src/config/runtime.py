"""Processo do servidor: ambiente, transporte e encerramento."""

from pathlib import Path
from typing import Annotated, Any

from pydantic import BeforeValidator, Field

from src.config.base import BaseConfig, Booleano, ConjuntoCsv


def _so_true_minusculo(valor: Any) -> Any:
    return valor == "true" if isinstance(valor, str) else valor


class RuntimeConfig(BaseConfig, contexto="runtime"):
    ENVIRONMENT: str = "staging"
    # Só o texto exato `true` liga: o modo local afrouxa a autenticação, então `True`
    # ou `1` continuam desligados, como sempre foi.
    IS_LOCAL: Annotated[bool, BeforeValidator(_so_true_minusculo)] = False
    # Sem valor, acompanha o ambiente: desligado no local, ligado fora dele.
    MCP_STATELESS_HTTP: Booleano = Field(
        default_factory=lambda dados: not dados["IS_LOCAL"]
    )
    # Ferramentas fora do servidor, separadas por vírgula
    # (ex: "calculator_add,google_search").
    EXCLUDED_TOOLS: ConjuntoCsv = frozenset()
    # `Path` e não `str`: os consumidores fazem `env.DATA_DIR / "arquivo.json"`
    # (ver workflows/poda_de_arvore/api/api_service.py).
    DATA_DIR: Path
    # Quanto a uvicorn espera as requisições em andamento depois do SIGTERM antes de
    # cancelá-las ("Cancel N running task(s), timeout graceful shutdown exceeded").
    # O default é o mesmo que o fastmcp 3.4.11 já usava (2s): sem a variável, nada
    # muda. Uma `google_search` leva de 10 a 25s, então só um valor maior evita
    # cortá-la na troca de pod (CHATR-493).
    #
    # Esta espera roda ANTES do `BigQueryWriter.stop()`, que só começa quando a
    # uvicorn sai de `serve()`. Subir o valor exige subir junto, no manifesto,
    # `terminationGracePeriodSeconds` e o `terminationDrainDuration` do Istio,
    # senão o SIGKILL ou a saída do sidecar pegam o flush no meio. A conta está
    # em `k8s/prod/resources.yaml`.
    SHUTDOWN_GRACE_SECONDS: float = 2.0
    # `DEBUG` e `LOG_LEVEL` ainda são lidas por `class Settings` (settings.py), que sai no
    # CHATR-161.
    DEBUG: Booleano = False
    LOG_LEVEL: str = "INFO"
