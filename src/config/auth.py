"""Autenticação de quem chama o servidor MCP."""

from src.config.base import BaseConfig, ConjuntoCsv


class AuthConfig(BaseConfig, contexto="auth"):
    VALID_TOKENS: str
    # Autenticação JWT via Keycloak ("Identidade Carioca") para o servidor MCP
    # atuar como Resource Server (novo consumidor: Salesforce via OAuth 2.0).
    # Enquanto ausentes, a autenticação permanece 100% baseada em VALID_TOKENS
    # (token estático) — ver HybridTokenVerifier em src/middleware/hybrid_verifier.py.
    # As duas aceitam uma lista separada por vírgula, pareada por posição, para
    # aceitar mais de um realm durante uma migração de issuer (CHATR-497); o
    # pareamento é feito por `parse_keycloak_realms` em
    # src/middleware/keycloak_verifier.py.
    KEYCLOAK_JWKS_URI: str | None = None
    KEYCLOAK_ISSUER: str | None = None
    # Lista de client_ids (azp) autorizados a autenticar via JWT do Keycloak,
    # espelhando TRUSTED_SERVICE_CLIENTS do app-rmi. CSV separado por vírgula
    # (ex: "salesforce-mcp-client"). Vazia = qualquer client válido do realm.
    # `frozenset`: é a allowlist de `azp` (controle de acesso) e ninguém a altera
    # depois do import (CHATR-153).
    KEYCLOAK_TRUSTED_CLIENTS: ConjuntoCsv = frozenset()
