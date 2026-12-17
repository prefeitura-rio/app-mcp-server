"""CHATR-494: entrada inválida do cidadão no IPTU vira orientação ao agente.

Antes, o `handle_errors` devolvia `str(ValidationError)`, que repete o valor
digitado (`input_value`) e aponta para `errors.pydantic.dev`, e logava cada
recusa como ERROR com traceback. Agora o payload do cidadão é validado por
`validar_payload`, e a recusa vira WARNING sem valor nem traceback.

Invariantes:
- o agente recebe uma orientação curta, sem o valor digitado nem texto do pydantic;
- o log da recusa é WARNING, sem traceback e sem o valor;
- `ValidationError` fora de `validar_payload` (dado de API) continua ERROR.

Dados sintéticos.
"""

import pytest
from loguru import logger
from pydantic import BaseModel

from src.tools.multi_step_service.core.base_workflow import (
    EntradaInvalidaError,
    handle_errors,
    validar_payload,
)
from src.tools.multi_step_service.core.models import ServiceState
from src.tools.multi_step_service.workflows.iptu_pagamento import iptu_workflow
from src.tools.multi_step_service.workflows.iptu_pagamento.core.models import (
    InscricaoImobiliariaPayload,
)

CPF_SINTETICO = "12345678909"
TELEFONE_SINTETICO = "21987654321"


@pytest.fixture
def registros():
    capturados = []
    sink_id = logger.add(
        lambda m: capturados.append(
            (m.record["level"].name, m.record["message"], m.record["exception"])
        ),
        level="DEBUG",
    )
    try:
        yield capturados
    finally:
        logger.remove(sink_id)


def _estado(payload) -> ServiceState:
    return ServiceState(
        user_id="usuario-sintetico", service_name="iptu_pagamento", payload=payload
    )


def _workflow():
    return iptu_workflow.IPTUWorkflow(use_fake_api=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("digitado", [CPF_SINTETICO, TELEFONE_SINTETICO])
async def test_cpf_ou_telefone_no_lugar_da_inscricao_vira_orientacao(
    digitado, registros
):
    state = await _workflow()._informar_inscricao_imobiliaria(
        _estado({"inscricao_imobiliaria": digitado})
    )

    mensagem = state.agent_response.error_message
    assert state.status == "error"
    assert "parece um CPF ou telefone" in mensagem
    assert "carnê do IPTU" in mensagem
    assert digitado not in mensagem
    assert "pydantic" not in mensagem
    assert "input_value" not in mensagem


@pytest.mark.asyncio
async def test_recusa_loga_warning_sem_valor_e_sem_traceback(registros):
    await _workflow()._informar_inscricao_imobiliaria(
        _estado({"inscricao_imobiliaria": CPF_SINTETICO})
    )

    assert [nivel for nivel, _, _ in registros if nivel == "ERROR"] == []
    [(nivel, texto, excecao)] = [r for r in registros if r[0] == "WARNING"]
    assert excecao is None
    assert "iptu_pagamento._informar_inscricao_imobiliaria" in texto
    assert "InscricaoImobiliariaPayload" in texto
    assert "inscricao_imobiliaria=value_error" in texto
    assert CPF_SINTETICO not in texto


def test_inscricao_formatada_continua_valida():
    validado = validar_payload(
        InscricaoImobiliariaPayload, {"inscricao_imobiliaria": "0.000.001-8"}
    )

    assert validado.inscricao_imobiliaria == "00000018"


def test_campo_ausente_pede_o_campo_pelo_nome():
    with pytest.raises(EntradaInvalidaError) as exc:
        validar_payload(InscricaoImobiliariaPayload, {})

    assert exc.value.orientacao == "Informe o campo 'inscricao_imobiliaria'."
    assert (
        exc.value.resumo == "InscricaoImobiliariaPayload: inscricao_imobiliaria=missing"
    )


def test_erro_de_tipo_do_pydantic_vira_texto_generico_sem_valor():
    class _Modelo(BaseModel):
        quantidade: int

    with pytest.raises(EntradaInvalidaError) as exc:
        validar_payload(_Modelo, {"quantidade": "dez-mil"})

    assert exc.value.orientacao == "Valor inválido para o campo 'quantidade'."
    assert "dez-mil" not in exc.value.resumo
    # A ValidationError original, cujo texto repete o valor, não fica encadeada.
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__ is True


class _Modelo(BaseModel):
    valor: int


class _No:
    @handle_errors
    async def le_resposta_da_api(self, state: ServiceState) -> ServiceState:
        # Dado de API externa: `model_validate` direto, falha do sistema.
        _Modelo.model_validate({"valor": "nao-numerico"})
        return state


@pytest.mark.asyncio
async def test_validation_error_de_dado_de_api_continua_erro(registros):
    state = await _No().le_resposta_da_api(_estado({}))

    assert state.status == "error"
    assert any(nivel == "ERROR" for nivel, _, _ in registros)
    assert not any(nivel == "WARNING" for nivel, _, _ in registros)
