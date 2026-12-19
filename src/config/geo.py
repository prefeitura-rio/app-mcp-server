"""Geocodificação: Google Maps e Nominatim."""

from src.config.base import BaseConfig


class GeoConfig(BaseConfig, contexto="geo"):
    GOOGLE_MAPS_API_URL: str
    GOOGLE_MAPS_API_KEY: str
    NOMINATIM_API_URL: str
    # Chave usada só pelo workflow de poda.
    GMAPS_API_TOKEN: str
