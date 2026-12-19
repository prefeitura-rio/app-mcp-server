"""Workflow de poda de árvore."""

from src.config.base import BaseConfig


class PodaConfig(BaseConfig, contexto="poda"):
    PODA_SERVICE_ID: str | None = None
