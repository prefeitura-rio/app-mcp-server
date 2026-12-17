"""Avisos de startup sobre os realms do Keycloak (CHATR-497).

O logger é loguru: estes testes leem a mensagem já formatada, para pegar
placeholders `%s`/`%d` que o loguru não interpola.
"""

import pytest
from loguru import logger

from src.app import _resolver_realms_do_keycloak
from src.middleware.keycloak_verifier import KeycloakRealm

V1 = "https://auth.example.org/auth/realms/v1"
V2 = "https://id.example.org/realms/v2"


@pytest.fixture
def mensagens():
    registros = []
    sink_id = logger.add(
        lambda m: registros.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
    )
    try:
        yield registros
    finally:
        logger.remove(sink_id)


def test_loga_os_issuers_aceitos(mensagens):
    realms = _resolver_realms_do_keycloak(
        f"{V1},{V2}", f"{V1}/certs,{V2}/certs", frozenset({"sf"})
    )

    assert realms == (
        KeycloakRealm(V1, f"{V1}/certs"),
        KeycloakRealm(V2, f"{V2}/certs"),
    )
    assert ("INFO", f"Autenticação via JWT ativa para 2 issuer(s): {V1}, {V2}") in (
        mensagens
    )
    assert not any("%" in texto for _, texto in mensagens)


def test_config_invalida_desliga_o_jwt_e_loga_o_motivo_como_erro(mensagens):
    realms = _resolver_realms_do_keycloak(f"{V1},{V2}", f"{V1}/certs", frozenset())

    assert realms == ()
    [(nivel, texto)] = mensagens
    assert nivel == "ERROR"
    assert "2 issuer(s) para 1 JWKS" in texto
    assert "%" not in texto


def test_sem_allowlist_avisa_que_qualquer_client_passa(mensagens):
    _resolver_realms_do_keycloak(V1, f"{V1}/certs", frozenset())

    assert any(
        nivel == "WARNING" and "KEYCLOAK_TRUSTED_CLIENTS" in texto
        for nivel, texto in mensagens
    )


def test_sem_keycloak_nao_loga_nada(mensagens):
    assert _resolver_realms_do_keycloak(None, None, frozenset()) == ()
    assert mensagens == []
