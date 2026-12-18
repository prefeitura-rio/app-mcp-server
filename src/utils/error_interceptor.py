"""
Error Interceptor Utility

Utilitário para enviar erros de API e outros erros para o sistema de monitoramento
via endpoint de error interceptor.

Este módulo fornece funções assíncronas para reportar erros de forma não-bloqueante,
garantindo que falhas no envio de erros não afetem o fluxo principal da aplicação.
"""

import asyncio
import inspect
import json
import traceback as tb
from collections.abc import Mapping
from typing import Any, Callable, Dict, Optional, Sequence, Set

import httpx
from google.cloud import bigquery
from loguru import logger
from opentelemetry import trace

from src.config import env
from src.middleware.request_context import get_user_id
from src.utils.json_utils import CustomJSONEncoder
from src.utils.pii import (
    mascarar_ultimos_quatro,
    redigir_padroes_pii,
    redigir_texto,
    resumir_texto_livre,
)
from src.utils.tool_errors import JA_REPORTADA


# ---------------------------------------------------------------------------
# Correlação com traces do OpenTelemetry (CHATR-113)
# ---------------------------------------------------------------------------
#
# Reusa exatamente o mesmo padrão de acesso ao contexto de trace/span usado
# em `src/observability/tracing.py`: `opentelemetry.trace.get_current_span()`
# seguido de `.get_span_context()`. Isso permite correlacionar um erro
# reportado ao interceptor com o trace correspondente no SigNoz (CHATR-110),
# sem introduzir nenhuma dependência nova nem exigir que o tracing esteja
# habilitado -- quando não há span ativo/válido, o contexto é simplesmente
# omitido do payload.


def _get_current_trace_context() -> Dict[str, str]:
    """
    Obtém trace_id/span_id (em hexadecimal, mesmo formato usado pelo
    OTel/SigNoz) do span atualmente ativo, se houver.

    Degrada graciosamente em qualquer cenário sem trace ativo (tracing não
    configurado, span inválido, ou qualquer erro inesperado ao acessar o
    contexto): nunca levanta exceção, apenas retorna um dicionário vazio.

    Returns:
        Dict com as chaves "trace_id" (32 caracteres hex) e "span_id" (16
        caracteres hex) se houver um span ativo válido, ou `{}` caso
        contrário.
    """
    try:
        span_context = trace.get_current_span().get_span_context()
        if not span_context.is_valid:
            return {}
        return {
            "trace_id": trace.format_trace_id(span_context.trace_id),
            "span_id": trace.format_span_id(span_context.span_id),
        }
    except Exception:
        # Nunca deixamos um problema de acesso ao contexto de trace impedir
        # o envio do relatório de erro em si.
        return {}


# ---------------------------------------------------------------------------
# Redação de PII (CHATR-113, estendida no CHATR-167)
# ---------------------------------------------------------------------------
#
# Os padrões e as máscaras vivem em `src/utils/pii.py` desde o CHATR-167. Antes
# disso esta era uma das duas ilhas isoladas de redação do projeto -- e cobria
# só CPF pontuado e "10 a 13 dígitos", o que rotulava CPF sem pontuação como
# telefone e não enxergava e-mail, CNPJ nem blob em base64.
#
# Como `input_body` chega aqui já serializado como string (ver
# `send_error_to_interceptor` abaixo), a substituição opera sobre texto puro e
# não é ciente da estrutura JSON subjacente -- em casos raros a substituição
# poderia invalidar o JSON resultante; tradeoff aceito desde o CHATR-113.
#
# Aqui se usa `redigir_padroes_pii`, e não `redigir_texto`: a redação por chave
# apagaria o `"nome"` e o `"cliente"` do payload, e o contexto de debug do
# interceptor é um destino diferente do log indexado -- a decisão do CHATR-113
# de preservá-lo continua valendo.


def _mask_last_four_digits(value: str) -> str:
    """Mantém visíveis só os últimos 4 caracteres. Ver `mascarar_ultimos_quatro`."""
    return mascarar_ultimos_quatro(value)


def _redact_pii_in_text(text: str) -> str:
    """Redige PII de formato reconhecível em texto livre. Ver `redigir_padroes_pii`."""
    return redigir_padroes_pii(text)


def _redact_error_text(text: Any) -> Any:
    """
    Redige a mensagem e o traceback do erro. Ver `redigir_texto`.

    Valor que não é texto (um chamador que passa `None` ou o objeto da exceção)
    vira texto antes, para não sair cru pelo `json.dumps`.
    """
    if text is None:
        return None
    return redigir_texto(text if isinstance(text, str) else str(text))


_QUERY_PARAMETER_TYPES = (
    bigquery.ScalarQueryParameter,
    bigquery.ArrayQueryParameter,
    bigquery.StructQueryParameter,
)


def _describe_query_parameter(param: Any) -> Dict[str, Any]:
    """
    Nome e tipo de um parâmetro de query do BigQuery, nunca o valor.

    O valor pode ser um nome, endereço ou data de nascimento que a redação por
    regex não reconhece; o nome e o tipo bastam para localizar a query.
    """
    try:
        parameter_type = param.to_api_repr().get("parameterType") or {}
    except Exception:
        parameter_type = {}
    return {
        "name": getattr(param, "name", None),
        "type": parameter_type.get("type", type(param).__name__),
    }


class _InterceptorJSONEncoder(CustomJSONEncoder):
    """
    `CustomJSONEncoder` que nunca levanta `TypeError` (CHATR-322).

    O `input_body` carrega os argumentos crus da função que falhou -- por
    exemplo, a lista de `ScalarQueryParameter` de `get_bigquery_result`. Um
    `TypeError` aqui derrubava o report e, sem o `try` no `async_wrapper`,
    tomava o lugar da exceção original. O fallback fica restrito ao
    interceptor: os demais usos do `CustomJSONEncoder` (DLQ, gravação no
    BigQuery) continuam falhando alto.

    Parâmetros de query do BigQuery viram `{"name", "type"}`, sem o valor.
    Qualquer outro tipo vira só o nome da classe, como `_handle_error` já faz
    com os argumentos de topo -- nenhum valor cru de objeto desconhecido sai
    do processo por aqui.

    `Mapping` que não é `dict` (o `MappingProxyType` das constantes congeladas,
    como o `ERROR_SOURCE` do IPTU) vira `dict`. Sem isso o fallback abaixo o
    serializaria como a string "mappingproxy", sem erro nem log, e o campo
    `source` do report sairia corrompido (CHATR-500). Fica aqui, e não no
    `CustomJSONEncoder`, para não mudar a DLQ e a gravação no BigQuery, que
    seguem falhando alto diante de um tipo que não conhecem.
    """

    def default(self, obj):
        try:
            return super().default(obj)
        except TypeError:
            pass
        if isinstance(obj, Mapping):
            return dict(obj)
        if isinstance(obj, _QUERY_PARAMETER_TYPES):
            return _describe_query_parameter(obj)
        return type(obj).__name__


def _build_interceptor_payload(
    customer_whatsapp_number: str,
    flowname: str,
    api_endpoint: str,
    input_body: Any,
    http_status_code: int,
    error_message: str,
    traceback: Optional[str],
    source: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Monta o payload enviado ao interceptor. Pode levantar; quem chama trata."""
    # Serializa input_body para string JSON se necessário
    if isinstance(input_body, (Mapping, list)):
        input_body_str = json.dumps(
            input_body, ensure_ascii=False, cls=_InterceptorJSONEncoder
        )
    elif input_body is None:
        input_body_str = "None"
    else:
        input_body_str = str(input_body)

    # Redação básica de PII antes do envio (CHATR-113): mascara o número de
    # telefone e redige possíveis CPFs/telefones embutidos em input_body.
    masked_whatsapp_number = _mask_last_four_digits(str(customer_whatsapp_number))
    input_body_str = _redact_pii_in_text(input_body_str)

    # Prepara error_response como JSON string contendo error_message e traceback.
    # Os dois carregam o `str(e)` da exceção, que ecoa o que a API de terceiro
    # ou a validação devolveu -- e isso inclui dado do cidadão (DEV-555). Aqui
    # vai `redigir_texto`, e não só `redigir_padroes_pii` como no `input_body`:
    # além do formato, pega credencial na URL e o valor de chave rotulada
    # (`'nome': ...`, `endereco=...`), que é como o nome chega numa resposta
    # ecoada. O motivo de preservar `"nome"` no `input_body` (contexto de debug
    # dos argumentos) não vale para a mensagem. Nome sem formato nem rótulo
    # nenhuma redação alcança: quem relança tem de mandar só o tipo.
    error_response_data = {"error_message": _redact_error_text(error_message)}
    if traceback:
        error_response_data["traceback"] = _redact_error_text(traceback)
    error_response_str = json.dumps(error_response_data, ensure_ascii=False)

    # Serializa source como JSON string se for dicionário. Um `extract_source`
    # pode injetar datetime/Enum/objeto aqui; usa o mesmo encoder do input_body.
    if source is not None:
        source_str = json.dumps(
            source, indent=2, ensure_ascii=False, cls=_InterceptorJSONEncoder
        )
    else:
        source_str = "mcp"

    payload = {
        "customer_whatsapp_number": masked_whatsapp_number,
        "source": source_str,
        "flowname": flowname,
        "api_endpoint": api_endpoint,
        "input_body": input_body_str,
        "http_status_code": http_status_code,
        "error_response": error_response_str,
    }
    # Correlação com trace/span do OTel (CHATR-110/CHATR-113): presente
    # apenas quando há um trace ativo, ausente do payload caso contrário.
    payload.update(_get_current_trace_context())
    return payload


async def send_error_to_interceptor(
    customer_whatsapp_number: str,
    flowname: str,
    api_endpoint: str,
    input_body: Any,
    http_status_code: int,
    error_message: str,
    traceback: Optional[str] = None,
    source: Optional[Mapping[str, Any]] = None,
) -> bool:
    """
    Envia um erro para o error interceptor de forma assíncrona.

    Args:
        customer_whatsapp_number: ID do usuário do WhatsApp (user_id)
        flowname: Nome do fluxo no formato "multi_step_service(service_name)" ou "tool_name"
        api_endpoint: URL do endpoint que foi chamado
        input_body: Body que foi enviado na chamada (será serializado para JSON)
        http_status_code: Código HTTP de erro retornado
        error_message: Mensagem de erro principal
        traceback: Stack trace do erro (opcional)
        source: Fonte do erro (padrão: "mcp")

    Returns:
        True se o envio foi agendado; False se não há configuração, se o
        payload não pôde ser montado ou se o teto de envios em voo foi
        atingido. O resultado do POST só aparece no log.

    Não bloqueia quem reporta (CHATR-495): o payload é montado aqui, no
    contexto da chamada (trace, `user_id`), e só o POST vai para uma task em
    background, rastreada em `_pending_interceptor_tasks`. Antes, a tool
    esperava o POST, até 10 s, antes de responder ao cidadão. Quem precisa do
    POST concluído (teste, `asyncio.run` de chamador síncrono) usa
    `aguardar_envios_pendentes()`.

    Nunca levanta exceção (CHATR-322): falha na montagem do payload ou no
    envio vira `warning` com traceback e retorno `False`. Vários chamadores
    (`http_client`, `divida_ativa_v2`, `external_tables`, `rock_in_rio`)
    chamam esta função dentro de um `except ...: ...; raise` e contam com isso
    para não trocar a exceção original.

    Example:
        >>> await send_error_to_interceptor(
        ...     customer_whatsapp_number="5521999999999",
        ...     flowname="multi_step_service(iptu_pagamento)",
        ...     api_endpoint="https://api.example.com/iptu/consultar",
        ...     input_body={"inscricao": "12345678"},
        ...     http_status_code=500,
        ...     error_message="Internal Server Error",
        ...     traceback="Traceback (most recent call last):\\n..."
        ... )
        True
    """

    # Valida se as configurações estão disponíveis
    if not env.ERROR_INTERCEPTOR_URL or not env.ERROR_INTERCEPTOR_TOKEN:
        logger.warning(
            "Error Interceptor não configurado (URL ou TOKEN ausente). "
            "Erro não será reportado ao sistema de monitoramento."
        )
        return False

    try:
        payload = _build_interceptor_payload(
            customer_whatsapp_number=customer_whatsapp_number,
            flowname=flowname,
            api_endpoint=api_endpoint,
            input_body=input_body,
            http_status_code=http_status_code,
            error_message=error_message,
            traceback=traceback,
            source=source,
        )
    except Exception:
        logger.opt(exception=True).warning(
            f"⚠️ Falha ao montar o payload para o interceptor: {flowname}. "
            "Continuando execução normal."
        )
        return False

    if not ENVIO_EM_BACKGROUND:
        return await _postar_no_interceptor(
            payload, flowname, api_endpoint, http_status_code
        )

    if len(_pending_interceptor_tasks) >= MAX_ENVIOS_EM_VOO:
        # Num incidente com o interceptor lento, cada falha abriria mais uma
        # task de até 10 s. Acima do teto o report é descartado, com log.
        logger.warning(
            f"⚠️ Report ao interceptor descartado: {MAX_ENVIOS_EM_VOO} envios "
            f"já em andamento. Flow: {flowname}"
        )
        return False

    try:
        task = asyncio.get_running_loop().create_task(
            _postar_no_interceptor(payload, flowname, api_endpoint, http_status_code),
            name="error-interceptor-post",
        )
    except Exception:
        logger.opt(exception=True).warning(
            f"⚠️ Falha ao agendar o envio ao interceptor: {flowname}. "
            "Continuando execução normal."
        )
        return False
    _track_interceptor_task(task)
    return True


async def _postar_no_interceptor(
    payload: Dict[str, Any],
    flowname: str,
    api_endpoint: str,
    http_status_code: int,
) -> bool:
    """O POST ao interceptor, já com o payload montado. Roda em background e
    nunca levanta: o resultado vai para o log.

    O `timeout` do httpx vale por operação (conexão, escrita, leitura), então
    sozinho não limita o POST inteiro; `PRAZO_DO_POST` limita.
    """
    try:
        async with (
            asyncio.timeout(PRAZO_DO_POST),
            httpx.AsyncClient(timeout=10.0) as client,
        ):
            response = await client.post(
                env.ERROR_INTERCEPTOR_URL,
                json=payload,
                headers={
                    "accept": "application/json",
                    "x-api-key": env.ERROR_INTERCEPTOR_TOKEN,
                    "Content-Type": "application/json",
                },
            )

            if response.status_code == 200:
                logger.info(
                    f"✅ Erro reportado ao interceptor: {flowname} | "
                    f"Endpoint: {api_endpoint} | Status: {http_status_code}"
                )
                return True
            else:
                logger.warning(
                    f"⚠️ Falha ao reportar erro ao interceptor. "
                    f"Status: {response.status_code} | Response: {response.text[:200]}"
                )
                return False

    except (httpx.TimeoutException, TimeoutError):
        logger.warning(
            "⚠️ Timeout ao enviar erro para o interceptor. Continuando execução normal."
        )
        return False
    except Exception:
        logger.opt(exception=True).warning(
            "⚠️ Erro ao enviar erro para o interceptor. Continuando execução normal."
        )
        return False


def serialize_source(source: Mapping[str, Any]) -> str:
    """
    Serializa qualquer dicionário source para uma string legível.

    Formato: key=value | key=value | ...
    Dicionários nested são serializados recursivamente.

    Args:
        source: Dicionário com qualquer formato

    Returns:
        String formatada para o flowname

    Examples:
        >>> serialize_source({"source": "mcp", "tool": "search"})
        'source=mcp | tool=search'

        >>> serialize_source({"source": "mcp", "tool": "multi_step_service", "workflow": "iptu_pagamento"})
        'source=mcp | tool=multi_step_service | workflow=iptu_pagamento'

        >>> serialize_source({"source": "mcp", "tool": "equipments", "function": "get_nearby", "address": "Av. Vargas"})
        'source=mcp | tool=equipments | function=get_nearby | address=Av. Vargas'
    """
    parts = []

    def add_value(key: str, value: Any):
        if isinstance(value, Mapping):
            # Para dicts nested, adiciona cada chave com prefixo
            for k, v in value.items():
                add_value(f"{key}.{k}", v)
        else:
            # Limita o tamanho do valor para evitar flownames gigantes
            str_value = str(value)[:50] if value is not None else ""
            parts.append(f"{key}={str_value}")

    for key, value in source.items():
        add_value(key, value)

    return " | ".join(parts)


async def send_api_error(
    user_id: str,
    source: Mapping[str, Any],
    api_endpoint: str,
    request_body: Any,
    status_code: int,
    error_message: str,
    traceback: Optional[str] = None,
) -> bool:
    """
    Envia erros de API HTTP para o interceptor.

    Args:
        user_id: ID do usuário (WhatsApp number)
        source: Dicionário com qualquer formato identificando a origem do erro
        api_endpoint: URL do endpoint da API que falhou
        request_body: Body da requisição que causou erro
        status_code: Código HTTP de erro
        error_message: Mensagem de erro
        traceback: Stack trace do erro (opcional)

    Returns:
        True se o envio foi agendado (ver `send_error_to_interceptor`)

    Example - Workflow:
        >>> await send_api_error(
        ...     user_id="5521999999999",
        ...     source={
        ...         "source": "mcp",
        ...         "tool": "multi_step_service",
        ...         "workflow": "iptu_pagamento",
        ...         "step": "consultar_guias"
        ...     },
        ...     api_endpoint="https://api.dados.rio/iptu/consultar",
        ...     request_body={"inscricao": "12345678"},
        ...     status_code=503,
        ...     error_message="Service Unavailable",
        ... )
        # Flowname será gerado via serialize_source(source)

    Example - Tool simples:
        >>> await send_api_error(
        ...     user_id="5521999999999",
        ...     source={"source": "mcp", "tool": "search"},
        ...     api_endpoint="https://api.typesense.io/search",
        ...     request_body={"q": "teste"},
        ...     status_code=500,
        ...     error_message="Internal Error",
        ... )
    """

    flowname = serialize_source(source)

    return await send_error_to_interceptor(
        customer_whatsapp_number=user_id,
        flowname=flowname,
        api_endpoint=api_endpoint,
        input_body=request_body,
        http_status_code=status_code,
        error_message=error_message,
        traceback=traceback,
        source=source,
    )


async def send_general_error(
    user_id: str,
    source: Mapping[str, Any],
    error_type: str,
    error_message: str,
    traceback: Optional[str] = None,
    http_status_code: int = 0,
    input_body: Optional[Any] = None,
) -> bool:
    """
    Envia erros gerais (não relacionados a APIs externas) para o interceptor.

    Args:
        user_id: ID do usuário (WhatsApp number)
        source: Dicionário com qualquer formato identificando a origem do erro
        error_type: Tipo do erro (ex: "ValidationError", "ProcessingError")
        error_message: Mensagem de erro
        traceback: Stack trace do erro (opcional)
        http_status_code: Código de status (0 para erros internos)
        input_body: Parâmetros passados para a função (opcional)

    Returns:
        True se o envio foi agendado (ver `send_error_to_interceptor`)

    Example - Tool simples:
        >>> await send_general_error(
        ...     user_id="5521999999999",
        ...     source={"source": "mcp", "tool": "search"},
        ...     error_type="TimeoutError",
        ...     error_message="Busca demorou demais",
        ... )
        # Flowname será gerado via serialize_source(source)

    Example - Workflow:
        >>> await send_general_error(
        ...     user_id="5521999999999",
        ...     source={
        ...         "source": "mcp",
        ...         "tool": "multi_step_service",
        ...         "workflow": "iptu_pagamento",
        ...         "step": "validar_inscricao"
        ...     },
        ...     error_type="ValidationError",
        ...     error_message="Inscrição imobiliária inválida",
        ... )
    """

    flowname = serialize_source(source)

    return await send_error_to_interceptor(
        customer_whatsapp_number=user_id,
        flowname=flowname,
        api_endpoint=f"internal://{error_type}",
        input_body=input_body if input_body is not None else source,
        http_status_code=http_status_code,
        error_message=error_message,
        traceback=traceback,
        source=source,
    )


# ---------------------------------------------------------------------------
# Tracking de tasks fire-and-forget do interceptor (CHATR-113)
# ---------------------------------------------------------------------------
#
# `sync_wrapper` (abaixo) agenda `_handle_error(...)` via
# `loop.create_task(...)` sem dar `await`, pois o contrato do decorator é
# nunca bloquear o chamador original. O problema conhecido do asyncio é que
# a *event loop* só guarda uma referência fraca a cada task -- sem uma
# referência forte guardada em algum outro lugar, o garbage collector pode
# coletar a task no meio da execução (perdendo o report silenciosamente,
# sem nenhuma exceção ou log). Este set guarda essa referência forte
# enquanto a task está pendente; o próprio callback de conclusão se
# encarrega de removê-la.
_pending_interceptor_tasks: Set[asyncio.Task] = set()

# O POST ao interceptor sai em background (CHATR-495). Os testes unitários
# desligam isto (`src/tests/unit/conftest.py`) para conferir o payload logo após
# a chamada, sem esperar a task; os testes do próprio envio em background ligam.
ENVIO_EM_BACKGROUND = True

# Teto de POSTs ao interceptor em andamento ao mesmo tempo (CHATR-495). Fora de
# incidente são poucos por hora; o teto só age com o interceptor lento.
MAX_ENVIOS_EM_VOO = 200

# Teto do POST inteiro, em segundos. Fica abaixo do prazo de
# `aguardar_envios_pendentes`, para que a espera do chamador síncrono nunca corte
# um POST que ainda iria terminar.
PRAZO_DO_POST = 10.0

# Quanto o encerramento do processo espera pelos POSTs em andamento (ver
# `aguardar_no_encerramento`). Entra no orçamento de encerramento do pod, junto
# com o preStop e o flush do BigQuery.
PRAZO_NO_ENCERRAMENTO = 5.0


def _track_interceptor_task(task: asyncio.Task) -> None:
    """
    Registra uma task fire-and-forget do interceptor para que não seja
    coletada pelo GC antes de terminar, e loga (sem propagar) qualquer
    exceção não tratada ao concluir.

    Continua fire-and-forget: nada aqui bloqueia ou aguarda o chamador
    original, apenas torna a task observável até sua conclusão.
    """
    _pending_interceptor_tasks.add(task)

    def _on_done(finished_task: asyncio.Task) -> None:
        _pending_interceptor_tasks.discard(finished_task)
        if finished_task.cancelled():
            # Ex.: o `asyncio.run` de um chamador síncrono encerrou antes do
            # POST. Sem este log o report sumiria sem rastro.
            logger.warning(
                "⚠️ Report ao interceptor cancelado antes de terminar o envio."
            )
            return
        exc = finished_task.exception()
        if exc is not None:
            logger.opt(exception=exc).warning(
                "Task de report ao error interceptor falhou."
            )

    task.add_done_callback(_on_done)


async def aguardar_envios_pendentes(timeout: float = 15.0) -> int:
    """Espera os envios ao interceptor em andamento nesta event loop.

    Para quem não pode deixar o POST para depois: o chamador síncrono que roda
    o report num `asyncio.run` (que cancela as tasks pendentes ao sair) e os
    testes que conferem o que foi enviado. Nunca levanta; devolve quantos
    envios ainda não tinham terminado quando o prazo acabou.
    """
    try:
        loop = asyncio.get_running_loop()
        # Cópia atômica: o set é global, e a loop do servidor o altera enquanto
        # um chamador síncrono espera aqui de dentro de uma thread do executor.
        # Iterar o set direto daria "Set changed size during iteration".
        pendentes = [
            t for t in list(_pending_interceptor_tasks) if t.get_loop() is loop
        ]
        if not pendentes:
            return 0
        _, restantes = await asyncio.wait(pendentes, timeout=timeout)
        return len(restantes)
    except Exception:
        logger.opt(exception=True).warning(
            "⚠️ Falha ao aguardar os envios ao interceptor."
        )
        return 0


async def reportar_e_aguardar(coro: Any) -> Any:
    """Roda `coro` (um report) e espera os POSTs que ele agendou.

    É o que um chamador síncrono passa ao `asyncio.run`: sem a espera, o
    `asyncio.run` cancelaria o POST em background ao encerrar a loop.
    """
    resultado = await coro
    restantes = await aguardar_envios_pendentes()
    if restantes:
        logger.warning(
            f"⚠️ {restantes} envio(s) ao interceptor ainda em andamento no fim "
            "do prazo; serão cancelados."
        )
    return resultado


async def aguardar_no_encerramento(prazo: Optional[float] = None) -> int:
    """Espera, no encerramento do processo, os POSTs ao interceptor em andamento.

    Chamada pelo `AguardarReportsNoEncerramento` no `lifespan.shutdown` da ASGI,
    que a uvicorn manda no SIGTERM com a loop ainda de pé. O `finally` do
    lifespan do FastMCP não serve: não roda no SIGTERM (ver `src/app.py`).
    Devolve quantos envios ficaram sem terminar.
    """
    prazo = PRAZO_NO_ENCERRAMENTO if prazo is None else prazo
    em_andamento = len(_pending_interceptor_tasks)
    if not em_andamento:
        return 0
    logger.info(
        f"Encerramento: aguardando {em_andamento} envio(s) ao interceptor "
        f"(até {prazo:g}s)."
    )
    restantes = await aguardar_envios_pendentes(timeout=prazo)
    if restantes:
        logger.warning(
            f"⚠️ Encerramento: {restantes} envio(s) ao interceptor não terminaram "
            "no prazo e serão perdidos."
        )
    return restantes


# ---------------------------------------------------------------------------
# Um alerta por falha (CHATR-495)
# ---------------------------------------------------------------------------
#
# A mesma exceção sobe por várias camadas que reportam: o `InterceptedHTTPClient`
# e um ou mais `@interceptor`. Antes, cada uma mandava o seu alerta. Agora a
# primeira que reporta marca a exceção, e as de cima a deixam passar.


def _ja_reportada(e: BaseException) -> bool:
    """A falha já tem alerta, de uma camada de baixo ou de `falha_tecnica`."""
    return getattr(e, JA_REPORTADA, False) is True


def marcar_como_reportada(e: BaseException) -> None:
    """Marca `e` para os `@interceptor` por onde ela ainda vai subir.

    Só depois de o envio ser aceito: se foi recusado (sem configuração, payload
    que não montou, teto de envios), a camada de cima tenta. Aceito não é
    entregue: o POST roda em background, e a falha dele só vai ao log.
    """
    try:
        setattr(e, JA_REPORTADA, True)
    except Exception:
        # Exceção que não aceita atributo: na pior hipótese sai um alerta a mais.
        pass


def herdar_reporte(nova: Exception, original: BaseException) -> Exception:
    """`nova` com a marca de `original`, para quem troca a exceção que sobe.

    Uso: `raise herdar_reporte(Exception("..."), e) from None`. A marca não passa
    sozinha pelo encadeamento (`__context__`) porque uma falha diferente, levantada
    enquanto se trata a primeira, também aparece encadeada e precisa do seu alerta.
    """
    if _ja_reportada(original):
        marcar_como_reportada(nova)
    return nova


_SIMPLE_ARGUMENT_TYPES = (str, int, float, bool, list, dict, type(None))


def _named_call_arguments(func: Callable, args: tuple, kwargs: dict) -> Dict[str, Any]:
    """Argumentos da chamada por nome, sem `self`/`cls`. Posicional que sobra
    da assinatura (`*args`) fica de fora, como sempre ficou."""
    param_names = list(inspect.signature(func).parameters.keys())
    arguments: Dict[str, Any] = {}
    for i, arg in enumerate(args):
        if i < len(param_names):
            param_name = param_names[i]
            if param_name not in ("self", "cls"):
                arguments[param_name] = arg
    arguments.update(kwargs)
    return arguments


def _describe_call_arguments(
    func: Callable, args: tuple, kwargs: dict
) -> Dict[str, str]:
    """Nome e tipo de cada argumento, nunca o valor (DEV-278)."""
    try:
        arguments = _named_call_arguments(func, args, kwargs)
    except Exception:
        arguments = dict(kwargs)
    return {name: type(value).__name__ for name, value in arguments.items()}


def _build_input_body(
    func: Callable,
    args: tuple,
    kwargs: dict,
    extract_input_body: Optional[Callable],
    free_text_params: Sequence[str],
) -> Any:
    """
    `input_body` do report de `@interceptor`.

    Sem configuração, são os argumentos da chamada: tipos simples com o valor,
    o resto só com o nome da classe. Os de `free_text_params` (a pergunta do
    cidadão) viram `resumir_texto_livre`: tamanho e tipos de dado pessoal, nunca
    o texto. `extract_input_body` substitui tudo isso; se ele falhar, vão só o
    nome e o tipo de cada argumento, porque a função pediu para controlar o que
    sai e o padrão levaria os valores (DEV-278).
    """
    if extract_input_body is not None:
        try:
            return extract_input_body(args, kwargs)
        except Exception as extract_error:
            # Só o tipo: a mensagem pode trazer o valor que se quis esconder.
            logger.warning(
                f"extract_input_body falhou ({type(extract_error).__name__}); "
                "input_body vai só com o nome e o tipo dos argumentos."
            )
            return _describe_call_arguments(func, args, kwargs)

    try:
        arguments = _named_call_arguments(func, args, kwargs)
    except Exception:
        arguments = dict(kwargs)

    input_body: Dict[str, Any] = {}
    for name, value in arguments.items():
        if name in free_text_params:
            input_body[name] = resumir_texto_livre(value)
        elif isinstance(value, _SIMPLE_ARGUMENT_TYPES):
            input_body[name] = value
        else:
            input_body[name] = str(type(value).__name__)
    return input_body


def interceptor(
    source: Mapping[str, Any],
    error_types: tuple = (Exception,),
    extract_user_id: Optional[Callable] = None,
    extract_source: Optional[Callable] = None,
    extract_input_body: Optional[Callable] = None,
    free_text_params: Sequence[str] = (),
):
    """
    Decorator para capturar e reportar erros automaticamente.

    Este decorator intercepta exceções, envia para o sistema de monitoramento
    e re-levanta a exceção para que o fluxo normal de tratamento de erros continue.
    Exceção já reportada por uma camada de baixo só é re-levantada (CHATR-495).

    Suporta funções sync e async automaticamente.

    Args:
        source: Dicionário base identificando a origem do erro (qualquer formato)
        error_types: Tuple de tipos de exceção a interceptar (padrão: (Exception,))
        extract_user_id: Função para extrair user_id: (args, kwargs) -> str.
            Dispensável dentro de uma tool call: sem ela, o `user_id` é o do
            contexto de request (`get_user_id()`), ou o do `self.user_id` / do
            argumento `user_id` nomeado da função decorada, quando existirem.
            Passe-a só para a função que pode rodar fora de uma tool call (loop
            de background, worker) ou cujo usuário não é o da chamada em curso.
        extract_source: Função para extrair/modificar source: (args, kwargs, base_source) -> dict
            Permite adicionar informações dinâmicas ao source base.
        extract_input_body: Função que define o input_body do report: (args, kwargs) -> Any.
            Substitui a cópia dos argumentos; se levantar, o input_body leva só o
            nome e o tipo de cada argumento, nunca o valor.
        free_text_params: Nomes dos argumentos de texto livre do cidadão (a pergunta,
            o contexto). No input_body viram tamanho e tipos de dado pessoal
            (`resumir_texto_livre`), nunca o texto (DEV-278).

    Returns:
        Decorator que intercepta erros

    Example - Tool simples:
        >>> @interceptor(source={"source": "mcp", "tool": "search"})
        ... async def get_google_search(query: str):
        ...     return await do_search(query)
        # Flowname: "source=mcp | tool=search | function=get_google_search"

    Example - Workflow:
        >>> @interceptor(
        ...     source={"source": "mcp", "tool": "multi_step_service", "workflow": "iptu_pagamento"},
        ... )
        ... async def consultar_guias(self, inscricao: str):
        ...     return await self._fetch_guias(inscricao)
        # Flowname: "source=mcp | tool=multi_step_service | workflow=iptu_pagamento | function=consultar_guias"

    Example - Source dinâmico:
        >>> @interceptor(
        ...     source={"source": "mcp", "tool": "equipments"},
        ...     extract_source=lambda args, kwargs, base: {**base, "address": kwargs.get("address", "")[:30]}
        ... )
        ... async def get_nearby_equipments(address: str):
        ...     return await fetch_equipments(address)
        # Flowname: "source=mcp | tool=equipments | address=Av. Presidente Vargas | function=get_nearby_equipments"
    """
    from functools import wraps

    if isinstance(free_text_params, str):
        free_text_params = (free_text_params,)
    free_text_params = tuple(free_text_params)

    def decorator(func):
        @wraps(func)
        async def async_wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except error_types as e:
                if not _ja_reportada(e):
                    # O report nunca pode trocar a exceção original (CHATR-322).
                    # `send_error_to_interceptor` já é total; este `try` cobre
                    # o que vem antes dela em `_handle_error`.
                    try:
                        if await _handle_error(func, args, kwargs, e):
                            marcar_como_reportada(e)
                    except Exception as report_error:
                        logger.opt(exception=report_error).warning(
                            "Falha ao reportar ao interceptor."
                        )
                raise

        @wraps(func)
        def sync_wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except error_types as e:
                if _ja_reportada(e):
                    raise
                # Para funções sync, executamos o report de forma síncrona via asyncio
                try:
                    loop = asyncio.get_running_loop()
                    task = loop.create_task(_handle_error(func, args, kwargs, e))
                    _track_interceptor_task(task)
                    marcar_como_reportada(e)
                except RuntimeError:
                    # Não há event loop rodando, tenta criar um
                    try:
                        if asyncio.run(
                            reportar_e_aguardar(_handle_error(func, args, kwargs, e))
                        ):
                            marcar_como_reportada(e)
                    except Exception as send_error:
                        # Log silencioso se falhar ao enviar erro
                        logger.opt(exception=send_error).warning(
                            "Falha ao enviar erro para interceptor."
                        )
                raise

        async def _handle_error(func, args, kwargs, e) -> bool:
            """Processa e reporta o erro; devolve se o envio foi aceito."""
            # Extrai user_id. O padrão é o do contexto de request, lido aqui, no
            # momento do report ("unknown" fora de uma tool call); o `self.user_id`
            # e o argumento `user_id` nomeado, quando existem, têm precedência.
            user_id = get_user_id()
            if extract_user_id:
                try:
                    user_id = extract_user_id(args, kwargs)
                except Exception:
                    pass
            elif args and hasattr(args[0], "user_id"):
                user_id = args[0].user_id
            elif "user_id" in kwargs:
                user_id = kwargs["user_id"]

            # Constrói source final
            # Começa com o source base e permite modificações via extract_source
            final_source = dict(source)  # Copia para não modificar o original

            if extract_source:
                try:
                    final_source = extract_source(args, kwargs, final_source)
                except Exception:
                    pass

            # Adiciona nome da função ao source
            final_source["function"] = func.__name__

            # Captura traceback
            error_traceback = tb.format_exc()

            # Captura parâmetros da função para input_body
            input_body = _build_input_body(
                func, args, kwargs, extract_input_body, free_text_params
            )

            # Reporta o erro com novo formato de dicionário
            return await send_general_error(
                user_id=user_id,
                source=final_source,
                error_type=type(e).__name__,
                error_message=str(e),
                traceback=error_traceback,
                input_body=input_body if input_body is not None else source,
            )

        # Retorna o wrapper apropriado baseado no tipo da função
        if asyncio.iscoroutinefunction(func):
            return async_wrapper
        else:
            return sync_wrapper

    return decorator
