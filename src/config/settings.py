"""
Configurações centralizadas para o servidor FastMCP.

Este módulo também é a fachada das configurações por contexto (CHATR-154):
`settings.redis.REDIS_URL` resolve o contexto `redis` no primeiro acesso. A
`class Settings` e as constantes abaixo não leem esses contextos e saem daqui no
CHATR-161.
"""

import os
from typing import Dict, Any


class Settings:
    """Configurações do servidor MCP"""

    # Configurações do servidor
    SERVER_NAME: str = "Rio de Janeiro MCP Server"
    VERSION: str = "1.0.0"
    DEBUG: bool = os.getenv("DEBUG", "false").lower() == "true"

    # Prefixos para recursos
    RESOURCE_PREFIX: str = "rio://resources/"

    # Configurações de timezone
    TIMEZONE: str = "America/Sao_Paulo"

    # Configurações de logging
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    @classmethod
    def get_server_info(cls) -> Dict[str, Any]:
        """Retorna informações do servidor"""
        return {
            "name": cls.SERVER_NAME,
            "version": cls.VERSION,
            "debug": cls.DEBUG,
            "timezone": cls.TIMEZONE,
        }


# Constantes para os recursos
DISTRICTS_DATA = [
    "Copacabana",
    "Ipanema",
    "Botafogo",
    "Flamengo",
    "Lagoa",
    "Leblon",
    "Urca",
    "Leme",
    "Catete",
    "Glória",
    "Santa Teresa",
    "Centro",
    "Lapa",
    "Tijuca",
    "Vila Isabel",
    "Grajaú",
    "Andaraí",
    "Maracanã",
    "Barra da Tijuca",
    "Recreio dos Bandeirantes",
    "Jacarepaguá",
    "Freguesia",
    "Taquara",
    "Tanque",
]

# Configuração de exemplo para features extras
FEATURES_CONFIG = {
    "calculator": {"enabled": True, "precision": 2},
    "datetime": {"enabled": True, "formats": ["ISO", "BR", "US"]},
    "rio_info": {
        "enabled": True,
        "include_weather": False,  # Para futuras expansões
    },
}


def __getattr__(name: str) -> Any:
    """Resolve `settings.<contexto>` sob demanda (PEP 562)."""
    if not name.startswith("_"):
        # Import tardio: `src/__init__.py` importa este módulo, e nem todo
        # processo que importa `src` precisa do pydantic-settings.
        from src.config.base import ContextoDesconhecidoError, get_config

        try:
            return get_config(name)
        except ContextoDesconhecidoError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
