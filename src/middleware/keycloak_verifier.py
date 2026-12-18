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
import time
from collections.abc import Collection
from typing import NamedTuple

from fastmcp.server.auth import AccessToken, JWTVerifier
from fastmcp.utilities.auth import decode_jwt_header
from joserfc import jwk, jwt
from joserfc.errors import JoseError

# Motivos de recusa de um token (CHATR-497). Conjunto fechado: vira rótulo do
# contador `mcp.auth.rejected` e campo do log do 401.
MOTIVO_TOKEN_NAO_RECONHECIDO = "unrecognized_token"
"""Nem JWT com `iss`, nem um dos tokens estáticos."""
MOTIVO_ISSUER_DESCONHECIDO = "unknown_issuer"
"""JWT cujo `iss` não é nenhum dos realms configurados."""
MOTIVO_JWKS_INDISPONIVEL = "jwks_unavailable"
"""Não foi possível buscar o JWKS do realm (rede, HTTP ou JSON inválido)."""
MOTIVO_KID_DESCONHECIDO = "unknown_kid"
"""O `kid` do token não está no JWKS do realm."""
MOTIVO_TOKEN_MALFORMADO = "malformed_token"
"""Cabeçalho ilegível ou sem `kid` quando o JWKS tem mais de uma chave."""
MOTIVO_ASSINATURA_INVALIDA = "invalid_signature"
"""A assinatura não confere com a chave do realm."""
MOTIVO_EXPIRADO = "expired"
"""Assinatura válida, mas `exp` já passou."""
MOTIVO_CLAIMS_INVALIDAS = "invalid_claims"
"""Recusado por cabeçalho `crit` ou, com assinatura válida e sem expirar, por
outra claim."""
MOTIVO_AZP_NAO_PERMITIDO = "azp_not_allowed"
"""Token válido do realm, de um client fora de `KEYCLOAK_TRUSTED_CLIENTS`."""


class Recusa(NamedTuple):
    """Por que um token foi recusado, sem o token.

    `azp` só vem preenchido quando a assinatura conferiu: antes disso o valor
    é do cliente e não diz nada.
    """

    motivo: str
    azp: str | None = None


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
        resultado = await self.verificar(token)
        return resultado if isinstance(resultado, AccessToken) else None

    async def verificar(self, token: str) -> AccessToken | Recusa:
        """Valida o token e, se recusar, diz o motivo (CHATR-497).

        O `JWTVerifier` nativo só devolve `None`. Para separar os motivos, a
        chave é buscada antes (a mesma busca que ele faz, servida pelo cache
        do JWKS) e, se ele recusar, a assinatura e o `exp` são conferidos de
        novo só para classificar. Esse trabalho extra fica no caminho da
        recusa; o token aceito passa pela validação nativa uma vez só.
        """
        try:
            chave = await self._get_verification_key(token)
        except ValueError as erro:
            return Recusa(self._motivo_da_falha_de_chave(erro))
        except (TypeError, KeyError, AttributeError, RecursionError, JoseError):
            # Fora do `try` do `load_access_token` nativo, o que ele engolia
            # escaparia como 500: cabeçalho que não é objeto JSON, `kid` não
            # hashable, JWKS que não é objeto. Todos são 401.
            return Recusa(
                MOTIVO_JWKS_INDISPONIVEL
                if self._ultimo_refresh_do_jwks_falhou()
                else MOTIVO_TOKEN_MALFORMADO
            )

        access_token = await super().load_access_token(token)
        if access_token is None:
            return self._classificar_recusa(token, chave)

        azp = access_token.claims.get("azp")
        if self.allowed_azp and azp not in self.allowed_azp:
            return Recusa(
                MOTIVO_AZP_NAO_PERMITIDO, azp=azp if isinstance(azp, str) else None
            )
        # Sem allowlist configurada: aceita qualquer client válido do realm.
        return access_token

    def _motivo_da_falha_de_chave(self, erro: ValueError) -> str:
        """Classifica a falha ao obter a chave do token no JWKS do realm.

        O fastmcp embrulha tudo em `ValueError` encadeadas; cada uma começa
        com um texto fixo dele. Só o começo de cada mensagem é comparado: o
        `kid` do token, que vem do cliente, aparece no meio do texto e não
        consegue forjar um motivo. Os testes cobrem cada caso para um bump do
        fastmcp que mude esses textos não passar calado.
        """
        atual: BaseException | None = erro
        while atual is not None:
            texto = str(atual)
            if texto.startswith(("Failed to fetch JWKS", "Invalid JWKS JSON")):
                return MOTIVO_JWKS_INDISPONIVEL
            if texto.startswith("No keys found in JWKS"):
                return MOTIVO_JWKS_INDISPONIVEL
            if texto.startswith("Key ID "):
                return MOTIVO_KID_DESCONHECIDO
            if texto.startswith("No matching fresh JWKS key"):
                # Dentro da janela entre duas buscas do JWKS o fastmcp nem
                # tenta de novo: o motivo é o da última busca.
                return (
                    MOTIVO_JWKS_INDISPONIVEL
                    if self._ultimo_refresh_do_jwks_falhou()
                    else MOTIVO_KID_DESCONHECIDO
                )
            atual = atual.__cause__
        return MOTIVO_TOKEN_MALFORMADO

    def _ultimo_refresh_do_jwks_falhou(self) -> bool:
        """A última busca do JWKS falhou (CHATR-497).

        O fastmcp marca a hora de cada tentativa e só atualiza a hora do cache
        quando a busca dá certo: tentativa mais nova que o cache é busca que
        falhou. Lê atributos internos do `JWTVerifier`; se sumirem num bump,
        cai em `False` e os testes de JWKS fora do ar acusam.
        """
        tentativa = getattr(self, "_jwks_last_refresh_attempt", None)
        cache = getattr(self, "_jwks_cache_time", None)
        if not isinstance(tentativa, (int, float)) or not isinstance(
            cache, (int, float)
        ):
            return False
        return tentativa > cache

    def _classificar_recusa(self, token: str, chave: str | bytes) -> Recusa:
        """Motivo de um token que o `JWTVerifier` nativo recusou com a chave
        certa em mãos, na ordem dele: cabeçalho `crit`, assinatura, `exp`."""
        try:
            cabecalho = decode_jwt_header(token)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return Recusa(MOTIVO_TOKEN_MALFORMADO)
        if not isinstance(cabecalho, dict):
            return Recusa(MOTIVO_TOKEN_MALFORMADO)
        if cabecalho.get("crit") is not None:
            # O nativo recusa `crit` desconhecido antes de olhar a assinatura,
            # e o joserfc também; nenhuma extensão crítica é usada aqui.
            return Recusa(MOTIVO_CLAIMS_INVALIDAS)

        try:
            claims = jwt.decode(
                token, jwk.import_key(chave, "RSA"), algorithms=[self.algorithm]
            ).claims
        except (JoseError, ValueError, TypeError, KeyError, AttributeError):
            return Recusa(MOTIVO_ASSINATURA_INVALIDA)

        azp = claims.get("azp")
        azp = azp if isinstance(azp, str) else None
        exp = claims.get("exp")
        if isinstance(exp, (int, float)) and exp < time.time():
            return Recusa(MOTIVO_EXPIRADO, azp=azp)
        return Recusa(MOTIVO_CLAIMS_INVALIDAS, azp=azp)
