from abc import ABC, abstractmethod
from typing import Dict, Any, Callable, List, TypeVar
import os
from functools import wraps
import traceback
import inspect

from langgraph.graph import StateGraph
from pydantic import BaseModel, ValidationError

from src.tools.multi_step_service.core.models import ServiceState, AgentResponse

from loguru import logger


class BaseWorkflow(ABC):
    """
    Classe base para todos os workflows V5.

    Cada workflow deve herdar desta classe e implementar:
    - service_name: Nome do serviço
    - description: Descrição do serviço
    - build_graph(): Método que constrói o StateGraph.

    Opcionalmente, pode definir para navegação não-linear:
    - automatic_resets: bool (default False) - Habilita reset automático
    - step_order: List[str] - Ordem dos campos principais do workflow
    - step_dependencies: Dict[str, List[str]] - O que cada campo invalida quando muda
    """

    service_name: str = ""
    description: str = ""

    # Navegação não-linear (opt-in)
    automatic_resets: bool = False
    step_order: List[str] = []
    step_dependencies: Dict[str, List[str]] = {}

    # User ID para tracking (será injetado no execute)
    _user_id: str = "unknown"

    @abstractmethod
    def build_graph(self) -> StateGraph[ServiceState]:
        """
        Constrói e retorna o grafo LangGraph para este workflow.
        Este método deve ser implementado por cada workflow filho.
        """
        pass

    async def execute(
        self, state: ServiceState, payload: Dict[str, Any]
    ) -> ServiceState:
        """
        Executa o workflow de forma assíncrona com o estado e payload fornecidos.

        Este método orquestra a execução do grafo LangGraph:
        1. Injeta payload no state (fonte única da verdade)
        2. [NOVO] Se payload vazio, reseta completamente o estado do serviço
        3. [NOVO] Se automatic_resets=True, detecta e reseta estado para navegação não-linear
        4. Compila o grafo.
        5. Invoca o grafo de forma assíncrona, executando em cascata até pausar ou terminar.
        6. Retorna o ServiceState atualizado.

        Benefícios da versão async:
        - Elimina overhead de múltiplos asyncio.run()
        - Permite paralelização de operações I/O nos nós
        - Nós do workflow podem usar await diretamente
        """

        # 0. Injeta user_id no workflow para tracking
        self._user_id = state.user_id

        # 1. Injeta payload no state - fonte única da verdade
        state.payload = payload or {}

        # 2. Reset completo se payload vazio (comportamento global para todos os workflows)
        if not payload or (isinstance(payload, dict) and len(payload) == 0):
            logger.info(
                f"🔄 Reset completo do serviço '{self.service_name}' - payload vazio detectado"
            )
            state.data = {}
            state.internal = {}
            state.status = "progress"
            state.agent_response = None
            # Não resetamos metadata para preservar histórico de criação

        # 3. Reset automático para navegação não-linear (se habilitado)
        elif self.automatic_resets and self.step_order and self.step_dependencies:
            state = self._auto_reset_for_previous_steps(state)

        # 2. Compila o grafo definido no workflow específico
        graph = self.build_graph()
        compiled_graph = graph.compile()

        # 3. Invoca o grafo de forma assíncrona
        final_state_result = await compiled_graph.ainvoke(state)

        # O LangGraph pode retornar o ServiceState diretamente ou como dict
        # Vamos garantir que sempre trabalhamos com ServiceState
        if isinstance(final_state_result, ServiceState):
            final_state = final_state_result
        else:
            # Se retornar dict, convertemos de volta para ServiceState preservando campos obrigatórios
            if "user_id" not in final_state_result:
                final_state_result["user_id"] = state.user_id
            if "service_name" not in final_state_result:
                final_state_result["service_name"] = state.service_name

            final_state = ServiceState(**final_state_result)

        # Se o grafo terminou sem uma resposta explícita, significa que o serviço foi concluído.
        if final_state.agent_response is None:
            final_state.status = "completed"
            final_state.agent_response = AgentResponse(
                service_name=self.service_name,
                description="Serviço concluído com sucesso.",
                data=final_state.data,
            )

        # Limpa o payload para não persistir (dados temporários)
        temp_agent_response = final_state.agent_response
        final_state.payload = {}

        # Mantém a resposta para o orchestrator
        final_state.agent_response = AgentResponse(
            service_name=self.service_name,
            error_message=temp_agent_response.error_message,
            description=temp_agent_response.description,
            payload_schema=temp_agent_response.payload_schema,
            data=final_state.data,
        )

        return final_state

    def _auto_reset_for_previous_steps(self, state: ServiceState) -> ServiceState:
        """
        Reset automático quando payload contém campos de steps anteriores.

        Usa StepNavigator para detectar e executar reset em cascata.
        Este método é chamado automaticamente se automatic_resets=True.

        Args:
            state: Estado do serviço

        Returns:
            Estado modificado (ou inalterado se não precisa reset)
        """
        from src.tools.multi_step_service.core.step_navigator import StepNavigator

        navigator = StepNavigator(
            step_order=self.step_order, step_dependencies=self.step_dependencies
        )

        return navigator.auto_reset(state)

    def save_graph_image(self) -> str:
        """
        Salva a imagem do grafo compilado na mesma pasta do workflow.

        Returns:
            Caminho para o arquivo de imagem salvo
        """
        try:
            # Constrói e compila o grafo
            graph = self.build_graph()
            compiled_graph = graph.compile()

            # Determina o diretório do arquivo do workflow
            workflow_file = self.__class__.__module__.replace(".", "/") + ".py"
            workflow_dir = os.path.dirname(workflow_file)

            # Se não conseguir determinar o diretório, usa o diretório atual
            if not workflow_dir or not os.path.exists(workflow_dir):
                workflow_dir = os.path.dirname(os.path.abspath(__file__))
                workflow_dir = os.path.join(workflow_dir, "..", "workflows")

            # Cria o caminho completo para a imagem
            image_filename = f"{self.service_name}.png"
            image_path = os.path.join(workflow_dir, image_filename)

            # diagram = compiled_graph.get_graph().draw_mermaid()
            g = compiled_graph.get_graph()
            logger.info(f"\n{g.draw_mermaid()}")
            # Gera e salva a imagem do grafo
            # with open(image_path, "wb") as f:
            #     f.write(g.draw_mermaid_png())

            return image_path

        except Exception:
            raise


_CAUSA_DIRETA = (
    "\nThe above exception was the direct cause of the following exception:\n\n"
)
_CONTEXTO = "\nDuring handling of the above exception, another exception occurred:\n\n"


def _traceback_sem_mensagem(erro: BaseException) -> str:
    """
    Traceback da exceção com os frames e o tipo de cada exceção da cadeia, sem
    `str(exceção)` (DEV-579).

    A última linha de um traceback do Python é `str(exceção)`, e exceção de
    domínio embute o valor que a provocou: `InvalidInscricaoError` leva a
    inscrição imobiliária na mensagem. Inscrição, guia e CDA não têm formato nem
    rótulo que a barreira de `src/utils/log.py` reconheça, então a redação não os
    alcança; a mensagem não pode entrar no log. Os frames (arquivo, linha, função
    e a linha de código-fonte) e o tipo bastam para localizar a falha, e não
    carregam valor de runtime.

    Segue `__cause__` e `__context__` como o traceback do Python, porque a
    exceção de origem costuma ser justamente a que ecoa a resposta da API.
    """
    partes: List[str] = []
    vistas = set()
    atual: BaseException | None = erro
    while atual is not None and id(atual) not in vistas:
        vistas.add(id(atual))
        tipo = type(atual)
        bloco = [
            "Traceback (most recent call last):\n",
            *traceback.format_tb(atual.__traceback__),
            f"{tipo.__module__}.{tipo.__qualname__}\n",
        ]
        if atual.__cause__ is not None:
            proxima, ligacao = atual.__cause__, _CAUSA_DIRETA
        elif atual.__context__ is not None and not atual.__suppress_context__:
            proxima, ligacao = atual.__context__, _CONTEXTO
        else:
            proxima, ligacao = None, ""
        partes[:0] = [ligacao, *bloco] if proxima is not None else bloco
        atual = proxima
    return "".join(partes)


def _mensagem_de_validacao(erro: ValidationError) -> str:
    """Orientação ao agente para uma entrada recusada pelo payload (CHATR-494).

    Usa só a mensagem que o próprio validador escreveu (`ValueError` dentro de
    um `field_validator`) ou um texto genérico com o nome do campo. Nunca o
    `str(erro)` do pydantic, que repete o valor digitado (`input_value`) e
    aponta para `errors.pydantic.dev`.
    """
    partes = []
    for detalhe in erro.errors(include_url=False, include_input=False):
        campo = ".".join(str(parte) for parte in detalhe.get("loc", ())) or "entrada"
        causa = (detalhe.get("ctx") or {}).get("error")
        if detalhe.get("type") == "value_error" and causa is not None:
            partes.append(str(causa))
        elif detalhe.get("type") == "missing":
            partes.append(f"Informe o campo '{campo}'.")
        else:
            partes.append(f"Valor inválido para o campo '{campo}'.")
    return " ".join(partes) or "Entrada inválida."


def _resumo_de_validacao(erro: ValidationError) -> str:
    """Campo e tipo de cada recusa, para o log: sem valor nem mensagem."""
    return ", ".join(
        f"{'.'.join(str(parte) for parte in detalhe.get('loc', ())) or '-'}"
        f"={detalhe.get('type')}"
        for detalhe in erro.errors(include_url=False, include_input=False)
    )


class EntradaInvalidaError(Exception):
    """Payload do cidadão recusado pelo modelo do passo (CHATR-494).

    Separa "o cidadão digitou algo fora do formato" de falha do sistema: o
    `handle_errors` trata esta exceção como WARNING, sem traceback, e devolve
    ao agente só a orientação. Carrega apenas textos já sem o valor digitado;
    a `ValidationError` original (cujo `str` repete o `input_value`) não fica
    encadeada.
    """

    def __init__(self, erro: ValidationError) -> None:
        self.orientacao = _mensagem_de_validacao(erro)
        self.resumo = f"{erro.title}: {_resumo_de_validacao(erro)}"
        super().__init__(self.orientacao)


M = TypeVar("M", bound=BaseModel)


def validar_payload(modelo: type[M], payload: Dict[str, Any]) -> M:
    """`modelo.model_validate(payload)` que recusa com `EntradaInvalidaError`.

    Use só para o payload que vem do cidadão. Dado de API externa continua com
    `model_validate` direto: ali uma `ValidationError` é falha do sistema e
    precisa do ERROR com traceback.
    """
    try:
        return modelo.model_validate(payload)
    except ValidationError as erro:
        raise EntradaInvalidaError(erro) from None


def handle_errors(node_func: Callable) -> Callable:
    """
    Decorator para envolver nós assíncronos do grafo com tratamento de exceções.
    Preserva a AgentResponse preparada pelo nó mesmo em caso de erro.

    Nota: Atualmente suporta apenas funções assíncronas (async def).
    """

    if not inspect.iscoroutinefunction(node_func):
        raise TypeError(
            f"handle_errors decorator requer função assíncrona. "
            f"'{node_func.__name__}' não é async def."
        )

    @wraps(node_func)
    async def wrapper(instance, state: ServiceState) -> ServiceState:
        try:
            return await node_func(instance, state)
        except EntradaInvalidaError as e:
            # Entrada recusada pelo payload: é o cidadão digitando algo fora do
            # formato (CPF no lugar da inscrição), não falha do sistema.
            # WARNING sem traceback e sem valor; o agente recebe uma orientação
            # para pedir o dado de novo (CHATR-494).
            logger.warning(
                f"Entrada inválida em {state.service_name}.{node_func.__name__} "
                f"({e.resumo})"
            )
            response = state.agent_response or AgentResponse()
            response.error_message = e.orientacao
            state.agent_response = response
            state.status = "error"
            return state
        except Exception as e:
            traceback_str = _traceback_sem_mensagem(e)
            logger.error(
                f"\nError in service: {state.service_name}\nuser_id:{state.user_id}\nnode:{node_func.__name__}\n{traceback_str}",
            )
            # Pega a AgentResponse que o nó já deve ter colocado no estado.
            # Se, por algum motivo, não houver uma, cria uma nova.
            response = state.agent_response or AgentResponse()

            # Adiciona a mensagem de erro da exceção à resposta existente.
            # A descrição e o schema que já estavam lá são preservados.
            response.error_message = str(e)

            state.agent_response = response
            state.status = "error"

            return state

    return wrapper
