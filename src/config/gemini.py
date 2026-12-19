"""Gemini e os modelos da busca web."""

from __future__ import annotations

import os
from typing import Annotated, Any

from loguru import logger
from pydantic import BeforeValidator, model_validator

from src.config.base import BaseConfig
from src.config.gemini_search import (
    DEFAULT_CONFIG,
    ENV_NAME,
    GeminiSearchConfig,
    parse_search_config,
)

# Substituídas por `GEMINI_SEARCH_MODELS` no CHATR-298. Se ainda estiverem no
# Infisical, são ignoradas; o aviso evita que alguém mude uma delas achando que
# vale.
_APOSENTADAS: tuple[str, ...] = (
    "GEMINI_MODEL",
    "GEMINI_SEARCH_DEADLINE_SECONDS",
    "GEMINI_SEARCH_MODEL_DEADLINE_SECONDS",
    "GEMINI_SEARCH_ATTEMPTS_PER_MODEL",
    "GEMINI_SEARCH_RETRY_ATTEMPTS",
    "GEMINI_SEARCH_THINKING_LEVEL",
    "GEMINI_SEARCH_REASONING_BUDGET_TOKENS",
    "GEMINI_SEARCH_MAX_OUTPUT_TOKENS",
)


def _le_modelos(valor: Any) -> Any:
    return parse_search_config(valor)[0] if isinstance(valor, str) else valor


class GeminiConfig(BaseConfig, contexto="gemini"):
    GEMINI_API_KEY: str | None = None
    # Modelos da busca, em ordem de prioridade, com os parâmetros de cada um
    # (CHATR-298). Quando o 503 "high demand" derruba um modelo, ele derruba o modelo
    # inteiro: insistir nele não adianta, e o próximo da lista tem outra capacidade.
    # Ausente ou vazia, vale a configuração de produção do código; preenchida e
    # inválida, derruba o boot com a lista de erros (o preflight já reprova antes).
    # Formato, defaults e regras em `src/config/gemini_search.py`.
    GEMINI_SEARCH_MODELS: Annotated[
        GeminiSearchConfig, BeforeValidator(_le_modelos)
    ] = DEFAULT_CONFIG
    # Backoff entre as tentativas no mesmo modelo (CHATR-122). É política da busca,
    # igual para todos os modelos: fica fora da lista.
    GEMINI_SEARCH_RETRY_BASE_SECONDS: float = 2.0
    GEMINI_SEARCH_RETRY_MAX_BACKOFF_SECONDS: float = 16.0

    @model_validator(mode="after")
    def _registra_no_log(self) -> GeminiConfig:
        origem = "env" if ENV_NAME in self.model_fields_set else "default"
        logger.info(
            f"Modelos da busca web (origem: {origem}): "
            f"{self.GEMINI_SEARCH_MODELS.resumo()}"
        )
        for aposentada in _APOSENTADAS:
            if aposentada in os.environ:
                logger.warning(
                    f"{aposentada} não é mais lida e pode ser apagada: os parâmetros "
                    f"da busca vêm de {ENV_NAME}."
                )
        return self
