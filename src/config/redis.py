"""Redis do estado dos workflows e do cache."""

from src.config.base import BaseConfig


class RedisConfig(BaseConfig, contexto="redis"):
    REDIS_URL: str
    REDIS_TTL_SECONDS: int
