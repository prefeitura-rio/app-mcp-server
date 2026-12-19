"""Workflow de IPTU: guias, dívida ativa e página de pagamento."""

from src.config.base import BaseConfig, Booleano


class IptuConfig(BaseConfig, contexto="iptu"):
    IPTU_API_URL: str
    IPTU_API_TOKEN: str
    WA_IPTU_URL: str
    WA_IPTU_TOKEN: str
    WA_IPTU_PUBLIC_KEY: str
    # Dívida ativa consultada de dentro do fluxo de IPTU.
    DIVIDA_ATIVA_API_URL: str
    DIVIDA_ATIVA_ACCESS_KEY: str
    PROXY_URL: str
    # API falsa, para teste. Ainda lida direto em `iptu_workflow.py` até o CHATR-160.
    IPTU_USE_FAKE_API: Booleano = False
