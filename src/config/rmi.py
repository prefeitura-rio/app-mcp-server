"""API do RMI e o OAuth2 dela."""

from src.config.base import BaseConfig


class RmiConfig(BaseConfig, contexto="rmi"):
    RMI_API_URL: str | None = None
    RMI_OAUTH_ISSUER: str | None = None
    RMI_OAUTH_CLIENT_ID: str | None = None
    RMI_OAUTH_CLIENT_SECRET: str | None = None
    RMI_OAUTH_SCOPES: str = "profile email"
