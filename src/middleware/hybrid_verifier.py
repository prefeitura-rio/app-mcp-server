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

Toda recusa sai em WARNING com o motivo, e no contador `mcp.auth.rejected`
quando há métricas (CHATR-497): no incidente de 08/12 o único rastro do 401
era o `invalid_token` da resposta. O token nunca vai para o log.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING

from fastmcp.server.auth import AccessToken, TokenVerifier
from loguru import logger

from src.middleware.keycloak_verifier import (
    MOTIVO_ISSUER_DESCONHECIDO,
    MOTIVO_TOKEN_MALFORMADO,
    MOTIVO_TOKEN_NAO_RECONHECIDO,
    AzpConstrainedJWTVerifier,
    KeycloakRealm,
    Recusa,
    unverified_issuer,
)

if TYPE_CHECKING:
    from src.observability.metrics import Metrics

# Rótulos de cardinalidade fechada para o contador: só issuer configurado e só
# `azp` da allowlist viram valor; o resto vira um destes.
ROTULO_ISSUER_NENHUM = "none"
ROTULO_ISSUER_DESCONHECIDO = "unknown"
ROTULO_AZP_OUTRO = "other"

# O `iss` de um issuer desconhecido vem do cliente, sem validação: vai para o
# log cortado, para um header forjado não encher a linha.
_ISSUER_NO_LOG_MAX = 120


class HybridTokenVerifier(TokenVerifier):
    """Aceita JWT do Keycloak OU o token estático legado (`VALID_TOKENS`)."""

    def __init__(
        self,
        *,
        static_tokens: list[str],
        realms: Sequence[KeycloakRealm] = (),
        allowed_azp: Collection[str] | None = None,
        metrics: Metrics | None = None,
    ) -> None:
        super().__init__()
        self._static_tokens: set[str] = set(static_tokens)
        self._allowed_azp: frozenset[str] = frozenset(allowed_azp or ())
        self._metrics = metrics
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
        # O `iss` é lido sem validação só para rotear; o verificador do realm
        # confere assinatura e `iss` de verdade.
        issuer = unverified_issuer(token)
        jwt_verifier = self._jwt_verifiers.get(issuer) if issuer else None

        recusa: Recusa | None = None
        if jwt_verifier is not None:
            try:
                result = await jwt_verifier.verificar(token)
            except Exception as erro:
                # Rede de segurança: uma exceção que escape da validação vira
                # 401 com motivo, não 500 (CHATR-497). Só o tipo vai ao log.
                logger.warning(
                    f"Falha inesperada na validação do JWT | tipo={type(erro).__name__}"
                )
                result = Recusa(MOTIVO_TOKEN_MALFORMADO)
            if isinstance(result, AccessToken):
                # Atribuição direta (não `setdefault`): o servidor é a
                # autoridade sobre qual caminho autenticou o token. Uma claim
                # `auth_method` vinda do próprio JWT não deve conseguir se
                # sobrepor a essa decisão (relevante se essa claim vier a ser
                # usada para autorização por rota — ver AUTHENTICATION.md).
                result.claims["auth_method"] = "oauth"
                return result
            recusa = result

        estatico = self._verify_static(token)
        if estatico is not None:
            return estatico

        if recusa is None:
            recusa = Recusa(
                MOTIVO_ISSUER_DESCONHECIDO
                if issuer is not None
                else MOTIVO_TOKEN_NAO_RECONHECIDO
            )
        self._registrar_recusa(recusa, issuer)
        return None

    def _registrar_recusa(self, recusa: Recusa, issuer: str | None) -> None:
        """WARNING com o motivo e ponto no contador; nunca o token."""
        if issuer is None:
            rotulo_issuer = ROTULO_ISSUER_NENHUM
            issuer_no_log = "-"
        elif issuer in self._jwt_verifiers:
            rotulo_issuer = issuer
            issuer_no_log = issuer
        else:
            rotulo_issuer = ROTULO_ISSUER_DESCONHECIDO
            issuer_no_log = repr(issuer[:_ISSUER_NO_LOG_MAX])

        logger.warning(
            f"Token recusado (401) | motivo={recusa.motivo} "
            f"issuer={issuer_no_log} azp={recusa.azp or '-'}"
        )

        if self._metrics is None:
            return
        rotulo_azp = None
        if recusa.azp is not None:
            rotulo_azp = (
                recusa.azp if recusa.azp in self._allowed_azp else ROTULO_AZP_OUTRO
            )
        self._metrics.record_auth_rejection(
            recusa.motivo, issuer=rotulo_issuer, azp=rotulo_azp
        )

    def _verify_static(self, token: str) -> AccessToken | None:
        if token not in self._static_tokens:
            return None
        return AccessToken(
            token=token,
            client_id="legacy-static-token",
            scopes=[],
            claims={"auth_method": "static"},
        )
