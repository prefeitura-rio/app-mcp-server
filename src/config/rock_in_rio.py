"""Cache do line-up do Rock in Rio.

Valor inválido, zero ou negativo vira o default em vez de derrubar o boot.

Ainda sem consumidor: `src/tools/rock_in_rio/cache.py` lê as mesmas variáveis por
conta própria até o CHATR-160, e mudar um default exige mexer nos dois lugares.
"""

from pydantic import ValidationInfo, field_validator

from src.config.base import BaseConfig, numero_invalido_vale_o_padrao


class RockInRioConfig(BaseConfig, contexto="rock_in_rio"):
    # Teto de idade do dado servido.
    ROCK_IN_RIO_MAX_IDADE_S: float = 3600.0
    # Intervalo da atualização em background.
    ROCK_IN_RIO_REFRESH_INTERVAL_S: float = 900.0

    _tolerante = field_validator("*", mode="before")(numero_invalido_vale_o_padrao)

    @field_validator("*")
    @classmethod
    def _positivo(cls, valor: float, info: ValidationInfo) -> float:
        return valor if valor > 0 else cls.model_fields[info.field_name].default
