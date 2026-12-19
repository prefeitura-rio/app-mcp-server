"""
Configuração global de testes.

Este arquivo centraliza variáveis de ambiente compartilhadas para evitar
duplicação nos conftests por domínio (tools, interceptor, unit, etc.).
"""

import os

import pytest


TEST_ENV_DEFAULTS = {
    "VALID_TOKENS": "test-token",
    "ERROR_INTERCEPTOR_URL": "https://test.interceptor.local/api",
    "ERROR_INTERCEPTOR_TOKEN": "test-token-123",
    "TYPESENSE_ACTIVE": "false",
    "TYPESENSE_HUB_SEARCH_URL": "https://test.typesense.local/search",
    "TYPESENSE_PARAMETERS": "none",
    "GMAPS_API_TOKEN": "test-gmaps-token",
    "GOOGLE_MAPS_API_KEY": "test-google-key",
    "GOOGLE_MAPS_API_URL": "https://maps.googleapis.com/maps/api/geocode/json",
    "NOMINATIM_API_URL": "https://nominatim.openstreetmap.org/search",
    "GOOGLE_BIGQUERY_PAGE_SIZE": "100",
    "RMI_API_URL": "https://test.rmi.local/api",
    "CHATBOT_INTEGRATIONS_URL": "https://test.integrations.local/api",
    "CHATBOT_INTEGRATIONS_KEY": "test-key",
    "CHATBOT_PGM_API_URL": "https://test.pgm.local/api",
    "CHATBOT_PGM_ACCESS_KEY": "test-access-key",
    "ENVIRONMENT": "test",
    "GCP_SERVICE_ACCOUNT_CREDENTIALS": "e30=",
    "GEMINI_API_KEY": "test-gemini-key",
    "GEMINI_MODEL": "gemini-2.0-flash",
    "DATA_DIR": "/tmp",
    "EQUIPMENTS_VALID_THEMES": '["geral"]',
    "MEMORY_API_URL": "https://test.memory.local/api",
    "MEMORY_API_TOKEN": "test-memory-token",
}


for key, value in TEST_ENV_DEFAULTS.items():
    os.environ.setdefault(key, value)


@pytest.fixture(autouse=True)
def test_env_defaults(monkeypatch):
    for key, value in TEST_ENV_DEFAULTS.items():
        monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def app_context():
    """`AppContext` novo e isolado para cada teste (CHATR-147).

    Os recursos compartilhados do processo — clientes Redis, pool de leituras
    do BigQuery, gerenciador de token, estado do single-flight — moram no
    holder de `src/context.py`. Sem esta fixture o holder viraria um estado
    global entre testes, justamente o que o `AppContext` existe para tirar de
    cena: o primeiro teste que criasse um cliente o deixaria para os demais.

    É autouse porque os testes carregam `src/utils/bigquery.py` várias vezes,
    sob aliases diferentes, e contam com cada carga começando do zero. Pedir a
    fixture pelo nome devolve o contexto em uso, para o teste ler ou
    substituir os recursos (`app_context.redis_async = fake`) em vez de
    atribuir a um atributo privado de módulo.
    """
    from src.context import AppContext, set_app_context

    ctx = AppContext()
    anterior = set_app_context(ctx)
    try:
        yield ctx
    finally:
        # Quem criou o pool de leituras num teste não o deixa para o seguinte.
        ctx.shutdown_read_executor()
        set_app_context(anterior)


@pytest.fixture(autouse=True)
def configs_do_teste():
    """Cada teste lê os contextos de `src/config/` do ambiente dele (CHATR-158).

    As instâncias ficam em cache no processo: sem isto, a criada com as
    variáveis de um teste valeria para os seguintes.
    """
    from src.config import base

    base._reset()
    yield
    base._reset()
