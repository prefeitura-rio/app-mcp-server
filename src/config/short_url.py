"""Encurtador de URL, compartilhado pelos workflows."""

from src.config.base import BaseConfig


class ShortUrlConfig(BaseConfig, contexto="short_url"):
    SHORT_API_URL: str
    SHORT_API_TOKEN: str
