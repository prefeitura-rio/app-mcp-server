"""Relay `chatbot-integrations` e a API da PGM por trás dele."""

from src.config.base import BaseConfig


class PgmConfig(BaseConfig, contexto="pgm"):
    CHATBOT_INTEGRATIONS_URL: str | None = None
    CHATBOT_INTEGRATIONS_KEY: str | None = None
    CHATBOT_PGM_API_URL: str | None = None
    CHATBOT_PGM_ACCESS_KEY: str | None = None
    # Orçamento de tempo de uma chamada à PGM pelo relay (CHATR-505): token +
    # chamada de negócio, em série. Fica abaixo dos ~60s em que o relay e o Apex
    # desistem; acima disso o MCP esperava sozinho (já houve token de 209s), e a
    # falha nunca chegava como resposta tratada. O token tem teto próprio para
    # sobrar tempo à consulta.
    PGM_TOTAL_BUDGET_SECONDS: float = 50.0
    PGM_TOKEN_TIMEOUT_SECONDS: float = 15.0
