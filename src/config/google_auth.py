"""Modo de autenticação no Google Cloud (INFRAVPIA-927).

`GOOGLE_AUTH_MODE` escolhe de onde vêm as credenciais do BigQuery e do GCS:

- `key` (padrão): chaves JSON de service account em base64, nas variáveis
  `GCP_SERVICE_ACCOUNT_CREDENTIALS` (BigQuery) e `WORKFLOWS_GCP_SERVICE_ACCOUNT`
  (bucket de workflows). É o comportamento de sempre.
- `adc`: Application Default Credentials (`google.auth.default()`). No GKE com
  Workload Identity, é a service account mapeada para a KSA do pod, sem chave.
  As duas variáveis de chave são ignoradas mesmo se preenchidas: durante a
  migração o Infisical ainda as entrega, e o modo vem de um `env:` explícito do
  manifest.

Este módulo não importa `src.config.env`: o preflight (`src/health/preflight.py`)
valida a mesma variável antes da aplicação subir.
"""

from __future__ import annotations

from typing import Optional

ENV_NAME = "GOOGLE_AUTH_MODE"

MODE_KEY = "key"
MODE_ADC = "adc"
VALID_MODES: tuple[str, ...] = (MODE_KEY, MODE_ADC)
DEFAULT_MODE = MODE_KEY


class GoogleAuthModeError(ValueError):
    """`GOOGLE_AUTH_MODE` com valor fora de `VALID_MODES`."""


def parse_google_auth_mode(raw: Optional[str]) -> str:
    """Lê o valor bruto da variável. Ausente ou vazia vale `DEFAULT_MODE`.

    Preenchida e inválida levanta `GoogleAuthModeError`: cair no padrão em
    silêncio faria um `adc` digitado errado continuar usando a chave.
    """
    if raw is None or not raw.strip():
        return DEFAULT_MODE
    mode = raw.strip().lower()
    if mode not in VALID_MODES:
        raise GoogleAuthModeError(
            f"{ENV_NAME} inválida: {raw.strip()!r} (valores aceitos: "
            f"{', '.join(VALID_MODES)})"
        )
    return mode
