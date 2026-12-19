"""Workflow e tools de equipamentos."""

from src.config.base import BaseConfig


class EquipmentsConfig(BaseConfig, contexto="equipments"):
    # Temas aceitos, separados por vírgula.
    EQUIPMENTS_VALID_THEMES: str = (
        "cultura,saude,educacao,geral,assistencia_social,incidentes_hidricos"
    )
