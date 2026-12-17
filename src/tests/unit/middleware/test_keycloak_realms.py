"""Pareamento de `KEYCLOAK_ISSUER`/`KEYCLOAK_JWKS_URI` e leitura do `iss`
sem validação, usados para aceitar mais de um realm (CHATR-497)."""

import base64
import json

import pytest

from src.middleware.keycloak_verifier import (
    KeycloakRealm,
    parse_keycloak_realms,
    unverified_issuer,
)

V1 = "https://auth.example.org/auth/realms/v1"
V1_JWKS = V1 + "/protocol/openid-connect/certs"
V2 = "https://id.example.org/realms/v2"
V2_JWKS = V2 + "/protocol/openid-connect/certs"


@pytest.mark.parametrize(
    ("issuers", "jwks"),
    [(None, None), ("", ""), ("  ", None)],
)
def test_sem_configuracao_devolve_vazio(issuers, jwks):
    assert parse_keycloak_realms(issuers, jwks) == ()


def test_um_valor_so_continua_valendo_como_antes():
    assert parse_keycloak_realms(V1, V1_JWKS) == (KeycloakRealm(V1, V1_JWKS),)


def test_listas_sao_pareadas_por_posicao_e_aparadas():
    realms = parse_keycloak_realms(f"{V1} , {V2}", f"{V1_JWKS},{V2_JWKS} ")

    assert realms == (KeycloakRealm(V1, V1_JWKS), KeycloakRealm(V2, V2_JWKS))


@pytest.mark.parametrize(
    ("issuers", "jwks"),
    [
        (V1, None),  # só o issuer
        (None, V1_JWKS),  # só o JWKS
        (f"{V1},{V2}", V1_JWKS),  # quantidades diferentes
        (f"{V1},", f"{V1_JWKS},{V2_JWKS}"),  # entrada vazia no fim
        (f"{V1},,{V2}", f"{V1_JWKS},{V2_JWKS}"),  # vírgulas consecutivas
        (f"{V1},{V1}", f"{V1_JWKS},{V2_JWKS}"),  # issuer repetido
    ],
)
def test_configuracao_inconsistente_e_recusada(issuers, jwks):
    with pytest.raises(ValueError):
        parse_keycloak_realms(issuers, jwks)


def test_mensagem_de_erro_nao_cita_valores():
    with pytest.raises(ValueError) as exc:
        parse_keycloak_realms(f"{V1},{V2}", V1_JWKS)

    assert "example.org" not in str(exc.value)


def _jwt_com_payload(payload) -> str:
    def b64(dados: bytes) -> str:
        return base64.urlsafe_b64encode(dados).rstrip(b"=").decode()

    corpo = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return f"{b64(b'{}')}.{b64(corpo)}.assinatura"


def test_le_o_iss_do_payload():
    assert unverified_issuer(_jwt_com_payload({"iss": V2, "azp": "x"})) == V2


@pytest.mark.parametrize(
    "token",
    [
        "token-estatico-sem-pontos",
        "a.b",
        "a.b.c.d",
        "cabecalho.a.assinatura",  # base64 com tamanho impossível
        "cabecalho.%%%.assinatura",  # sobra vazio depois do decode leniente
        _jwt_com_payload(b"\xff\xfe"),  # bytes que não são UTF-8
        _jwt_com_payload(b"nao-e-json"),
        _jwt_com_payload([1, 2]),  # JSON que não é objeto
        _jwt_com_payload({"azp": "x"}),  # sem iss
        _jwt_com_payload({"iss": 123}),  # iss que não é texto
    ],
)
def test_qualquer_coisa_que_nao_seja_jwt_legivel_devolve_none(token):
    assert unverified_issuer(token) is None


def test_json_aninhado_demais_nao_estoura_a_recursao():
    """Sem tratar, um header `Authorization` forjado viraria 500 em vez de 401."""
    assert unverified_issuer(_jwt_com_payload(b"[" * 5000)) is None
