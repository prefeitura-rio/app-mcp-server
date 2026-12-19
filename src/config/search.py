"""Busca no hub via Typesense."""

from src.config.base import BaseConfig


class SearchConfig(BaseConfig, contexto="search"):
    TYPESENSE_ACTIVE: str = "false"
    TYPESENSE_PARAMETERS: str
    TYPESENSE_HUB_SEARCH_URL: str | None = None
