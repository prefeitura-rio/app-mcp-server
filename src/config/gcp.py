"""Credenciais e projeto do Google Cloud.

As obrigatórias dependem de `GOOGLE_AUTH_MODE`. Por isso `BIGQUERY_PROJECT_ID`
mora aqui, e não no contexto do BigQuery.
"""

from __future__ import annotations

from typing import Any

from loguru import logger
from pydantic import ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError

from src.config.base import BaseConfig, TextoAparado
from src.config.google_auth import (
    DEFAULT_MODE,
    MODE_ADC,
    MODE_KEY,
    parse_google_auth_mode,
)


class GcpConfig(BaseConfig, contexto="gcp"):
    # De onde vêm as credenciais do Google Cloud (INFRAVPIA-927): `key` (padrão)
    # usa as chaves em base64 de `WORKFLOWS_GCP_SERVICE_ACCOUNT` e
    # `GCP_SERVICE_ACCOUNT_CREDENTIALS`; `adc` usa Application Default Credentials
    # (Workload Identity no GKE) e ignora as chaves, mesmo preenchidas. Valor
    # inválido derruba o boot. Detalhes em `src/config/google_auth.py`.
    GOOGLE_AUTH_MODE: str = DEFAULT_MODE
    # Chave do BigQuery. Obrigatória no modo `key`; no `adc` não é lida.
    GCP_SERVICE_ACCOUNT_CREDENTIALS: str = ""
    # Chave do bucket de workflows. Obrigatória no modo `key`; no `adc` não é lida.
    WORKFLOWS_GCP_SERVICE_ACCOUNT: str = ""
    # Projeto onde rodam os jobs do BigQuery e o cliente do GCS, só no modo `adc`,
    # em que é obrigatória: a credencial do Workload Identity não traz projeto. No
    # modo `key` é ignorada e vale o `project_id` da chave, como sempre foi — assim
    # um rollback do modo que esqueça a variável no manifest não muda nada.
    BIGQUERY_PROJECT_ID: TextoAparado = ""
    WORKFLOWS_GCS_BUCKET: str

    @field_validator("GOOGLE_AUTH_MODE", mode="before")
    @classmethod
    def _modo_valido(cls, valor: Any) -> Any:
        return parse_google_auth_mode(valor)

    # Por campo, e não num validador do modelo: este só roda quando todos os
    # campos passam, e a variável faltante ficaria de fora do relatório.
    @field_validator("GCP_SERVICE_ACCOUNT_CREDENTIALS", "WORKFLOWS_GCP_SERVICE_ACCOUNT")
    @classmethod
    def _obrigatoria_no_modo_key(cls, valor: str, info: ValidationInfo) -> str:
        return _exigir_no_modo(MODE_KEY, valor, info)

    @field_validator("BIGQUERY_PROJECT_ID")
    @classmethod
    def _obrigatoria_no_modo_adc(cls, valor: str, info: ValidationInfo) -> str:
        return _exigir_no_modo(MODE_ADC, valor, info)

    @model_validator(mode="after")
    def _avisa_chave_ignorada(self) -> GcpConfig:
        if self.GOOGLE_AUTH_MODE == MODE_ADC and (
            self.GCP_SERVICE_ACCOUNT_CREDENTIALS or self.WORKFLOWS_GCP_SERVICE_ACCOUNT
        ):
            logger.info(
                "GOOGLE_AUTH_MODE=adc: GCP_SERVICE_ACCOUNT_CREDENTIALS e "
                "WORKFLOWS_GCP_SERVICE_ACCOUNT estão preenchidas, mas são ignoradas."
            )
        return self


def _exigir_no_modo(modo: str, valor: str, info: ValidationInfo) -> str:
    # Com o modo inválido ele não está em `info.data`, e só o erro dele sai.
    if not valor and info.data.get("GOOGLE_AUTH_MODE") == modo:
        raise PydanticCustomError(
            "missing", "obrigatória com GOOGLE_AUTH_MODE={modo}", {"modo": modo}
        )
    return valor
