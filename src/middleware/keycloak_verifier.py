"""Verificador de JWT do Keycloak ("Identidade Carioca") restrito por azp.

Estende o `JWTVerifier` nativo do FastMCP — que já valida assinatura via
JWKS, `iss` e `exp` — para também restringir a autenticação por `azp` (o
client_id que emitiu o token), replicando o padrão
`TrustedServiceClients`/`azp` já usado no app-rmi (Go).

Diferença deliberada em relação ao app-rmi: lá a verificação de assinatura é
opcional porque o serviço confia em uma camada Cerbos/Istio a montante. Este
servidor não está atrás dessa camada, então aqui a verificação de assinatura
via JWKS é obrigatória e feita de verdade pelo `JWTVerifier` nativo.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Collection
from typing import NamedTuple

from fastmcp.server.auth import AccessToken, JWTVerifier


class KeycloakRealm(NamedTuple):
    """Um realm aceito: o `iss` exato dos tokens e o JWKS que os assina."""

    issuer: str
    jwks_uri: str


def parse_keycloak_realms(
    issuers: str | None, jwks_uris: str | None
) -> tuple[KeycloakRealm, ...]:
    """Pareia `KEYCLOAK_ISSUER` e `KEYCLOAK_JWKS_URI` por posição (CHATR-497).

    As duas variáveis aceitam uma lista separada por vírgula, para o servidor
    aceitar mais de um realm ao mesmo tempo durante uma migração de issuer
    (Identidade Carioca v1 → v2). Um valor só continua valendo como antes.

    Devolve vazio quando as duas estão vazias (JWT desligado).

    Raises:
        ValueError: só uma das duas preenchida, quantidades diferentes,
            entrada vazia (vírgulas consecutivas ou no final) ou issuer
            repetido. A mensagem cita só contagens, nunca os valores.
    """
    lista_issuers = _split_csv(issuers)
    lista_jwks = _split_csv(jwks_uris)

    if not lista_issuers and not lista_jwks:
        return ()
    if any(not item for item in (*lista_issuers, *lista_jwks)):
        raise ValueError("entrada vazia na lista (vírgulas consecutivas ou no final)")
    if len(lista_issuers) != len(lista_jwks):
        raise ValueError(
            f"{len(lista_issuers)} issuer(s) para {len(lista_jwks)} JWKS: "
            "as listas são pareadas por posição"
        )
    if len(set(lista_issuers)) != len(lista_issuers):
        raise ValueError("issuer repetido")
    return tuple(
        KeycloakRealm(issuer, jwks) for issuer, jwks in zip(lista_issuers, lista_jwks)
    )


def _split_csv(valor: str | None) -> list[str]:
    if not valor or not valor.strip():
        return []
    return [item.strip() for item in valor.split(",")]


def unverified_issuer(token: str) -> str | None:
    """Lê o `iss` do payload de um JWT **sem** validar nada.

    Serve só para escolher o verificador do realm certo; quem decide se o
    token vale é o `JWTVerifier` desse realm, que confere assinatura, `iss`
    e `exp`. Qualquer coisa que não seja um JWT legível devolve `None`.
    """
    partes = token.split(".")
    if len(partes) != 3:
        return None
    payload_b64 = partes[1]
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4))
        )
    except (ValueError, RecursionError):
        # base64 inválido, bytes não UTF-8, JSON inválido, ou JSON aninhado
        # o bastante para estourar a recursão do parser: sem isso, um header
        # `Authorization` forjado viraria 500 em vez de 401.
        return None
    if not isinstance(payload, dict):
        return None
    issuer = payload.get("iss")
    return issuer if isinstance(issuer, str) else None


class AzpConstrainedJWTVerifier(JWTVerifier):
    """`JWTVerifier` que também restringe o token por client_id (`azp`).

    Se `allowed_azp` estiver vazia, qualquer client autenticado com sucesso
    contra o realm é aceito (comportamento permissivo explícito, sinalizado
    via log de warning no startup do servidor — ver `src/app.py`).
    """

    def __init__(self, *, allowed_azp: Collection[str] | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.allowed_azp: Collection[str] = allowed_azp or ()

    async def load_access_token(self, token: str) -> AccessToken | None:
        access_token = await super().load_access_token(token)
        if access_token is None or not self.allowed_azp:
            # Token inválido (já rejeitado pelo JWTVerifier nativo) ou sem
            # allowlist configurada: aceita qualquer client válido do realm.
            return access_token
        if access_token.claims.get("azp") not in self.allowed_azp:
            return None
        return access_token
