"""
Core components do framework multi-step service.
"""

from functools import lru_cache

from src.tools.multi_step_service.core.base_workflow import (
    BaseWorkflow,
    EntradaInvalidaError,
    handle_errors,
    validar_payload,
)
from src.tools.multi_step_service.core.step_navigator import StepNavigator
from src.tools.multi_step_service.core.models import (
    ServiceState,
    AgentResponse,
    ServiceRequest,
)
from src.tools.multi_step_service.core.state import StateManager, StateMode
from src.tools.multi_step_service.core.orchestrator import Orchestrator

DESCRIPTION = """
    Sistema de serviços multi-step com gerenciamento de estado e navegação não-linear.
    
    **IMPORTANTE!! Esta tool funciona APENAS para os seguintes serviços:**
    
    __replace__available_services__
    
    Args:
        service_name: Nome do serviço (ex: "bank_account")
        payload_json: JSON serializado com os campos solicitados no payload_schema_json.
        user_id: ID roteavel do usuário/sessão. No Agentforce, usar o routableId.

    COMO PREENCHER O PAYLOAD_JSON:
    Este sistema gerencia o estado da conversa. Sua decisão sobre o que enviar no `payload_json` define o comportamento do fluxo:

    1. FLUXO SEQUENCIAL (Comportamento Padrão):
       - O sistema fornece um `payload_schema_json` indicando o que é necessário para a etapa atual.
       - Se o usuário responder a pergunta atual, envie apenas o campo solicitado em JSON string.

    2. FLUXO DE CORREÇÃO (Navegação/Rollback):
       - O usuário pode mudar de ideia sobre uma informação já fornecida em etapas anteriores.
       - Se o usuário corrigir um dado passado (ex: mudar a data, o tipo de serviço, etc.), **envie este campo no payload_json**, ignorando o schema da etapa atual.
       - O sistema detectará que é um campo anterior, resetará o fluxo para aquele ponto e limpará as etapas dependentes.

    Exemplo Genérico (Contexto: Agendamento):
    
    [Cenário A - Seguindo o fluxo]
        - O sistema pede: "data_agendamento" (Etapa 2)
        - Usuário responde: "Dia 25 de outubro"
        - Ação: Envie "{\"data_agendamento\":\"2025-10-25\"}"

    [Cenário B - Correção de etapa anterior]
        - O sistema pede: "horario_disponivel" (Etapa 3)
        - Usuário responde: "Espere, quero mudar a especialidade para Cardiologia" (Dado da Etapa 1)
        - Ação: Envie "{\"especialidade\":\"cardiologia\"}"
        * O sistema voltará automaticamente para a Etapa 1 e pedirá a data novamente depois.
    """


@lru_cache(maxsize=1)
def _get_workflow_descriptions():
    """Generate workflow descriptions for the tool docstring.

    Memoizada: a lista de workflows é fixa com o processo de pé, e `Orchestrator()`
    não precisa ser instanciado de novo a cada leitura de `tools_description`.
    Nos testes, `_get_workflow_descriptions.cache_clear()` descarta o resultado.
    """
    orchestrator = Orchestrator()
    workflow_dict = orchestrator.list_workflows()

    if not workflow_dict:
        return "- Nenhum workflow disponível"

    descriptions = []
    for service_name, description in workflow_dict.items():
        descriptions.append(f"- {service_name}: {description}")

    description_replacer = "\n        ".join(descriptions)

    return DESCRIPTION.replace("__replace__available_services__", description_replacer)


def __getattr__(name: str):
    """`tools_description` é resolvida sob demanda (PEP 562).

    Calculá-la em tempo de import instanciava um `Orchestrator`, que precisa da
    lista `workflows` — fechando o ciclo `workflows` → `bank_account` → `core`
    → `orchestrator` → `workflows` sempre que o pacote fosse importado pela
    ponta de `workflows` (é o que os testes de `divida_ativa` fazem). Só não
    quebrava porque `src/__init__.py` importava `src.app` de forma ansiosa e
    aquecia o grafo pela ponta de `core`.
    """
    if name == "tools_description":
        return _get_workflow_descriptions()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BaseWorkflow",
    "handle_errors",
    "EntradaInvalidaError",
    "validar_payload",
    "StepNavigator",
    "ServiceState",
    "AgentResponse",
    "ServiceRequest",
    "StateManager",
    "StateMode",
    "Orchestrator",
    "tools_description",
]
