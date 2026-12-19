"""Abertura de chamado no SGRC.

Nenhum código nosso lê estas variáveis: quem lê é o pacote `prefeitura_rio`,
direto de `os.environ`, na hora de abrir o chamado. O contexto existe para que a
falta de uma delas apareça no boot.
"""

from src.config.base import BaseConfig


class SgrcConfig(BaseConfig, contexto="sgrc"):
    SGRC_URL: str
    SGRC_AUTHORIZATION_HEADER: str
    SGRC_BODY_TOKEN: str
