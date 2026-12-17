"""Verificador híbrido: JWT do Keycloak ("Identidade Carioca") OU token
estático legado.

Se o token for um JWT cujo `iss` é um dos realms configurados, ele é
validado pelo verificador desse realm. Qualquer falha (não é JWT, issuer
desconhecido, assinatura inválida, `azp` fora da allowlist, ou Keycloak
ainda não configurado) cai para a comparação contra `VALID_TOKENS`,
preservando 100% de compatibilidade com os consumidores existentes.

Mais de um realm ao mesmo tempo (CHATR-497): numa migração de issuer, o
servidor aceita os dois antes de o cliente virar, e o token de um realm
nunca é avaliado contra o outro.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from fastmcp.server.auth import AccessToken, TokenVerifier

from src.middleware.keycloak_verifier import (
    AzpConstrainedJWTVerifier,
    KeycloakRealm,
    unverified_issuer,
)


class HybridTokenVerifier(TokenVerifier):
    """Aceita JWT do Keycloak OU o token estático legado (`VALID_TOKENS`)."""

    def __init__(
        self,
        *,
        static_tokens: list[str],
        realms: Sequence[KeycloakRealm] = (),
        allowed_azp: Collection[str] | None = None,
    ) -> None:
        super().__init__()
        self._static_tokens: set[str] = set(static_tokens)
        # Um verificador por realm, indexado pelo `iss` exato: o mesmo
        # `allowed_azp` vale para todos.
        self._jwt_verifiers: dict[str, AzpConstrainedJWTVerifier] = {
            realm.issuer: AzpConstrainedJWTVerifier(
                jwks_uri=realm.jwks_uri,
                issuer=realm.issuer,
                algorithm="RS256",
                allowed_azp=allowed_azp,
            )
            for realm in realms
        }

    async def verify_token(self, token: str) -> AccessToken | None:
        jwt_verifier = self._jwt_verifier_for(token)
        if jwt_verifier is not None:
            result = await jwt_verifier.load_access_token(token)
            if result is not None:
                # Atribuição direta (não `setdefault`): o servidor é a
                # autoridade sobre qual caminho autenticou o token. Uma claim
                # `auth_method` vinda do próprio JWT não deve conseguir se
                # sobrepor a essa decisão (relevante se essa claim vier a ser
                # usada para autorização por rota — ver AUTHENTICATION.md).
                result.claims["auth_method"] = "oauth"
                return result
        return self._verify_static(token)

    def _jwt_verifier_for(self, token: str) -> AzpConstrainedJWTVerifier | None:
        """O verificador do realm que o próprio token declara no `iss`.

        O `iss` é lido sem validação só para rotear; o verificador escolhido
        confere assinatura e `iss` de verdade.
        """
        if not self._jwt_verifiers:
            return None
        issuer = unverified_issuer(token)
        if issuer is None:
            return None
        return self._jwt_verifiers.get(issuer)

    def _verify_static(self, token: str) -> AccessToken | None:
        if token not in self._static_tokens:
            return None
        return AccessToken(
            token=token,
            client_id="legacy-static-token",
            scopes=[],
            claims={"auth_method": "static"},
        )
