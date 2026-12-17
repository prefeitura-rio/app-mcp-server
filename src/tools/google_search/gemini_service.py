from typing import Dict, Any, List, Optional, Sequence
import asyncio
from google import genai
from google.genai.types import (
    Tool,
    UrlContext,
    ThinkingConfig,
    GenerateContentConfig,
    GoogleSearch,
    Content,
    Part,
    GenerateContentResponse,
)
import src.config.env as env
from src.config.gemini_search import (
    MIN_ATTEMPT_SECONDS,
    URL_RESOLUTION_RESERVE_SECONDS,
    SearchModelConfig,
    search_deadline_seconds,
)
from uuid import uuid4

from datetime import datetime
from functools import lru_cache
import httpx
import random
import re
import time
from collections import Counter

from src.middleware.request_context import get_user_id
from src.utils.log import logger
from src.utils.pii import MARCADORES_QUERY
from src.utils.error_interceptor import interceptor, send_api_error
from src.utils.http_client import InterceptedHTTPClient
from google.genai import errors as genai_errors
from opentelemetry import trace

from src.observability.tracing import traced_stage
from urllib.parse import urljoin, urlparse

from src.tools.google_search import domain_filter as filtro_de_dominios

# Respostas fixas quando a busca terminou, mas sem fonte que possa chegar ao
# cidadão. O texto do Gemini é descartado nos dois casos.
SEM_FONTE_CONFIAVEL_MESSAGE = (
    "Desculpe, mas não consegui encontrar informações confiáveis sobre este tópico "
    "em fontes oficiais. Esta consulta pode estar fora do escopo do meu "
    "conhecimento, que se concentra em serviços municipais do Rio de Janeiro e "
    "fontes governamentais oficiais."
)
FONTES_FORA_DO_ESCOPO_MESSAGE = (
    "Desculpe, mas as informações encontradas para esta consulta vêm de fontes que "
    "estão fora do escopo do meu conhecimento. Eu me concentro em fornecer "
    "informações sobre serviços municipais do Rio de Janeiro usando apenas fontes "
    "governamentais oficiais e confiáveis."
)


# Códigos 4xx que, apesar de "erro do cliente", são transitórios: 429 é saturação de
# cota/capacidade e 408 é timeout do lado do servidor. Os demais 4xx não melhoram com
# repetição.
RETRYABLE_CLIENT_CODES = frozenset({408, 429})

# Mensagens devolvidas ao agente quando a busca não pode ser concluída. Substituem a
# exceção crua, que antes vazava para o usuário final (CHATR-122).
SEARCH_UNAVAILABLE_MESSAGE = (
    "A busca na web está temporariamente indisponível porque o serviço de pesquisa "
    "está sobrecarregado neste momento. Informe ao usuário que houve uma instabilidade "
    "momentânea e peça que tente novamente em alguns instantes. NÃO responda à "
    "pergunta com informações não verificadas."
)
SEARCH_FAILED_MESSAGE = (
    "Não foi possível concluir a busca na web neste momento por uma falha no serviço "
    "de pesquisa. Informe ao usuário que houve um problema momentâneo e peça que tente "
    "novamente em alguns instantes. NÃO responda à pergunta com informações não "
    "verificadas."
)

# Falhas de capacidade/latência: o usuário deve ouvir "instabilidade momentânea", não
# "erro". Qualquer outro tipo cai na mensagem genérica.
TRANSIENT_ERROR_KINDS = frozenset(
    {"gemini_unavailable", "gemini_rate_limited", "timeout", "deadline"}
)

# `URL_RESOLUTION_RESERVE_SECONDS` e `MIN_ATTEMPT_SECONDS` vêm de
# `src/config/gemini_search.py`, que valida a lista de modelos contra eles.
# Fração do budget de raciocínio a partir da qual a chamada é marcada como "bateu no
# teto". O Gemini para alguns tokens antes do valor configurado (8.190 de 8.192 nos
# testes de 2026-10-05).
REASONING_BUDGET_HIT_RATIO = 0.95
# `finish_reason` que não indicam falha. `None` e `FINISH_REASON_UNSPECIFIED` seguem o
# fluxo normal, como antes desta checagem existir.
FINISH_REASONS_OK = frozenset({None, "STOP", "FINISH_REASON_UNSPECIFIED"})


def classify_search_error(exc: BaseException) -> Dict[str, Any]:
    """Classifica a exceção de uma tentativa de busca.

    `genai.errors.APIError` expõe `code` (status HTTP) e `status` (ex.: "UNAVAILABLE").
    O 503/UNAVAILABLE — a saturação de capacidade do Gemini, com a mensagem "high
    demand" — ganha rótulo próprio para poder ser medido separado dos demais 5xx.
    """
    code = getattr(exc, "code", None)
    code = code if isinstance(code, int) else None
    status = getattr(exc, "status", None)
    status = status if isinstance(status, str) else None

    if isinstance(exc, genai_errors.ClientError):
        retryable = code in RETRYABLE_CLIENT_CODES
        kind = "gemini_rate_limited" if retryable else "gemini_client_error"
    elif isinstance(exc, genai_errors.ServerError):
        retryable = True
        kind = (
            "gemini_unavailable"
            if code == 503 or status == "UNAVAILABLE"
            else "gemini_server_error"
        )
    elif isinstance(exc, asyncio.TimeoutError):
        retryable = True
        kind = "timeout"
    else:
        retryable = True
        kind = "unexpected_error"

    return {"kind": kind, "status": status, "code": code, "retryable": retryable}


def server_retry_delay(exc: BaseException) -> float | None:
    """Extrai o `retryDelay` (google.rpc.RetryInfo) do corpo do erro, se houver.

    Quando a própria API informa quanto esperar, esse valor vale mais que o backoff
    que calculamos às cegas.
    """
    details = getattr(exc, "details", None)
    if not isinstance(details, dict):
        return None

    error = details.get("error")
    entries = error.get("details") if isinstance(error, dict) else None
    if not isinstance(entries, list):
        return None

    for entry in entries:
        if not isinstance(entry, dict) or "RetryInfo" not in str(
            entry.get("@type", "")
        ):
            continue
        raw = entry.get("retryDelay")
        if raw is None:
            continue
        try:
            return float(str(raw).rstrip("s"))
        except ValueError:
            logger.warning(f"retryDelay em formato inesperado: {raw!r}")

    return None


def backoff_seconds(attempt: int, base: float, cap: float) -> float:
    """Backoff exponencial com teto e *equal jitter*.

    O jitter existe para evitar o efeito manada: sem ele, todas as requisições que
    falharam no mesmo segundo voltariam juntas e recriariam o pico que causou o 503.
    """
    window = min(base * (2**attempt), cap)
    return window / 2 + random.uniform(0, window / 2)


def next_wait_seconds(
    exc: BaseException, attempt: int, base: float, cap: float
) -> float:
    """Quanto esperar antes da próxima tentativa.

    Quando a própria API informa o tempo de espera, esse valor vale mais que o backoff
    calculado às cegas — mas continua limitado pelo teto, para não travar o chat.
    """
    server_delay = server_retry_delay(exc)
    if server_delay is not None:
        return min(server_delay, cap)
    return backoff_seconds(attempt, base, cap)


def _deadline_error() -> Dict[str, Any]:
    return {"kind": "deadline", "status": None, "code": None, "retryable": False}


def _finish_reason_name(candidate: Any) -> str | None:
    """`FinishReason` do SDK como string (`"STOP"`, `"MAX_TOKENS"`…), ou `None`."""
    finish_reason = getattr(candidate, "finish_reason", None)
    if finish_reason is None:
        return None
    return getattr(finish_reason, "value", None) or str(finish_reason)


def _thinking_config(config: SearchModelConfig) -> ThinkingConfig:
    """Raciocínio por geração de modelo (CHATR-298): os 2.x usam budget de tokens
    (CHATR-234); os 3.x usam nível, e no `MINIMAL` não gastam raciocínio. A
    configuração já chega com exatamente um dos dois."""
    if config.thinking_budget is not None:
        return ThinkingConfig(thinking_budget=config.thinking_budget)
    return ThinkingConfig(thinking_level=config.thinking_level)


def _generation_config(config: SearchModelConfig) -> GenerateContentConfig:
    """Parâmetros da chamada, vindos da configuração do modelo (CHATR-298)."""
    return GenerateContentConfig(
        temperature=config.temperature,
        thinking_config=_thinking_config(config),
        max_output_tokens=config.max_output_tokens,
        tools=[
            Tool(google_search=GoogleSearch()),
            Tool(url_context=UrlContext()),
        ],
        response_mime_type="text/plain",
    )


def _marcar_span(**atributos: Any) -> None:
    """Grava atributos no span ativo; sem span, não faz nada."""
    span = trace.get_current_span()
    for chave, valor in atributos.items():
        if valor is not None:
            span.set_attribute(chave, valor)


def _registrar_geracao(
    tokens_metadata: Dict[str, Any],
    finish_reason: str | None,
    config: SearchModelConfig,
):
    """Publica contadores e `finish_reason` no span e no log; devolve se o
    raciocínio bateu no budget.

    Bater no budget não é falha: com o teto, o loop de raciocínio termina em ~30 s
    com uma resposta curta e `finish_reason=STOP`. Só fica marcado para medir.
    """
    # Os 3.x não têm budget: nunca "batem no teto".
    budget = config.thinking_budget or 0
    thoughts = tokens_metadata.get("thoughts_token_count")
    candidates = tokens_metadata.get("candidates_token_count")
    budget_hit = bool(
        budget > 0 and thoughts and thoughts >= budget * REASONING_BUDGET_HIT_RATIO
    )
    _marcar_span(
        **{
            "gemini.finish_reason": finish_reason,
            "gemini.thoughts_token_count": thoughts,
            "gemini.candidates_token_count": candidates,
            "gemini.reasoning_budget_hit": budget_hit,
        }
    )
    logger.info(
        f"Geração do Gemini | finish_reason={finish_reason} thoughts={thoughts} "
        f"resposta={candidates} reasoning_budget={budget} "
        f"max_output={config.max_output_tokens} "
        f"reasoning_budget_hit={budget_hit}"
    )
    return budget_hit


def _registrar_bloqueio(
    bloqueio: filtro_de_dominios.Bloqueio, etapa: str, motivos: Counter
) -> None:
    """Loga a fonte barrada e conta o motivo. O domínio de um site não é dado
    pessoal: o que ficou fora da whitelist é o insumo para revisar a lista."""
    motivos[bloqueio.motivo] += 1
    logger.info(
        f"Fonte bloqueada {etapa} da resolução | motivo={bloqueio.motivo} "
        f"dominio={bloqueio.dominio}"
    )


def _fontes_permitidas(chunks: List[Any], motivos: Counter) -> List[Any]:
    """Tira as fontes cujo domínio declarado pelo grounding o filtro de domínios
    barra (CHATR-314 e CHATR-453). Fonte sem `web` ou sem domínio conhecido passa:
    quem decide é a conferência depois da resolução."""
    filtro = filtro_de_dominios.domain_filter
    permitidas = []
    for chunk in chunks:
        web = getattr(chunk, "web", None)
        bloqueio = filtro.fonte_bloqueada(web) if web else None
        if bloqueio:
            _registrar_bloqueio(bloqueio, "antes", motivos)
        else:
            permitidas.append(chunk)
    return permitidas


async def _resolver_urls_no_prazo(chunks: List[Any], deadline_at: float) -> dict:
    """Resolve as URLs das fontes em até `URL_RESOLUTION_RESERVE_SECONDS`.

    Antes ficava com tudo o que sobrava do prazo, e o p99 da etapa chegou a 30 s;
    com dois modelos isso estouraria o teto do Salesforce (CHATR-298). Se não der
    tempo, a resposta do Gemini não é descartada nem retentada: as fontes saem com a
    URI crua do grounding, o mesmo fallback que `process_link` usa quando um link
    falha.

    Devolve só as fontes que o filtro de domínios aprovou. Toda fonte com `web.uri`
    que ficou de fora do mapa foi barrada por ele: é por isso que
    `_trechos_so_de_fontes_barradas` reconhece a fonte barrada pela ausência.
    """
    restante = min(
        URL_RESOLUTION_RESERVE_SECONDS, max(deadline_at - time.monotonic(), 0.0)
    )
    # Fonte de domínio bloqueado nem é resolvida (CHATR-314): sem entrada no mapa,
    # ela não vira citação, nem mesmo como link do Google quando o salto falha.
    motivos: Counter = Counter()
    total = len(chunks)
    chunks = _fontes_permitidas(chunks, motivos)
    try:
        # O span fica dentro do `try`: o estouro passa por ele (marcado como erro)
        # antes de virar o fallback abaixo.
        with traced_stage("gemini.resolve_urls") as stage:
            stage.set_attribute("gemini.search.url_count", len(chunks))
            stage.set_attribute("gemini.search.blocked_count", total - len(chunks))
            async with asyncio.timeout(restante):
                resolved_map = await resolve_urls(urls_to_resolve=chunks)
    except TimeoutError:
        logger.warning(
            f"Resolução de URLs estourou o prazo ({restante:.1f}s). "
            f"Seguindo com as URIs do grounding."
        )
        _marcar_span(**{"gemini.search.urls_degraded": True})
        uris = (getattr(getattr(c, "web", None), "uri", None) for c in chunks)
        resolved_map = {
            uri: {"url": uri, "error": "prazo esgotado"} for uri in uris if uri
        }
    # Nos dois caminhos: o filtro só é conferido de novo aqui.
    permitidas = _fontes_resolvidas(chunks, resolved_map, motivos)
    # Antes e depois da resolução somados. `blocked_count` (acima) segue sendo só o
    # que saiu antes da resolução, como desde o CHATR-314.
    _marcar_span(
        **{
            "gemini.search.blocked_blacklist_count": motivos[
                filtro_de_dominios.MOTIVO_BLACKLIST
            ],
            "gemini.search.blocked_whitelist_count": motivos[
                filtro_de_dominios.MOTIVO_WHITELIST
            ],
        }
    )
    return permitidas


def _fontes_resolvidas(
    chunks: List[Any], resolved_map: dict, motivos: Counter | None = None
) -> dict:
    """Ponto único do filtro de domínios depois da resolução (CHATR-314 e
    CHATR-453). Fonte fora do mapa devolvido não vira citação: `get_citations`
    não confere de novo.

    O domínio do grounding pode faltar ou divergir do destino, então o host do
    `Location` é conferido. Quando o salto no Google falha (429, timeout, 5xx,
    prazo esgotado), a fonte ficou com o link do Google, cujo destino não dá para
    conferir: vale o domínio que o grounding declarou (já conferido antes da
    resolução e conferido de novo aqui); sem domínio conhecido, ela é descartada
    enquanto alguma lista estiver preenchida. Era por esse caminho que o link do
    Google levava a um site bloqueado. A fonte não resolvida que segue ainda pode
    divergir do destino: `gemini.search.unresolved_count` mede esse resíduo.
    """
    motivos = Counter() if motivos is None else motivos
    web_por_uri: Dict[str, Any] = {}
    for chunk in chunks:
        web = getattr(chunk, "web", None)
        uri = getattr(web, "uri", None)
        if uri:
            web_por_uri.setdefault(uri, web)

    filtro = filtro_de_dominios.domain_filter
    permitidas: dict = {}
    nao_resolvidas = descartadas = 0
    for uri, resolved in resolved_map.items():
        url = resolved["url"]
        if _eh_link_do_grounding(url):
            # Destino desconhecido: o host do link é o do Google, não o do site.
            dominio = filtro_de_dominios.dominio_da_fonte(web_por_uri.get(uri))
            if not dominio and filtro.ativo:
                descartadas += 1
                logger.info(
                    "Fonte não resolvida e sem domínio conhecido descartada | "
                    f"erro={resolved.get('error')}"
                )
                continue
            bloqueio = filtro.dominio_bloqueado(dominio) if dominio else None
        else:
            bloqueio = filtro.url_bloqueada(url)
        if bloqueio:
            _registrar_bloqueio(bloqueio, "depois", motivos)
            continue
        if resolved.get("error") is not None:
            nao_resolvidas += 1
        permitidas[uri] = resolved

    _marcar_span(
        **{
            "gemini.search.unresolved_count": nao_resolvidas,
            "gemini.search.unresolved_discarded_count": descartadas,
        }
    )
    return permitidas


def _trechos_so_de_fontes_barradas(response: Any, fontes_aprovadas: dict) -> list:
    """Trechos do texto do Gemini cujo suporte só tem fontes que o filtro de
    domínios barrou (CHATR-453), na ordem em que aparecem.

    Fonte barrada é a que tem `web.uri` e ficou fora do mapa de
    `_resolver_urls_no_prazo`. Um índice inválido ou um chunk sem `web.uri` não
    conta como barrado: o trecho com esse suporte fica, porque não há como dizer
    de onde ele veio. Trecho sem suporte nenhum também fica.

    Devolve os `segment` inteiros; quem corta usa o `text` deles, porque os
    índices do grounding são em bytes e o texto é cortado em caracteres.
    """
    metadata = getattr(response.candidates[0], "grounding_metadata", None)
    chunks = getattr(metadata, "grounding_chunks", None) or []
    supports = getattr(metadata, "grounding_supports", None) or []

    def barrado(indice: Any) -> bool:
        if not isinstance(indice, int) or not 0 <= indice < len(chunks):
            return False
        uri = getattr(getattr(chunks[indice], "web", None), "uri", None)
        return bool(uri) and uri not in fontes_aprovadas

    trechos = []
    for support in supports:
        indices = getattr(support, "grounding_chunk_indices", None) or []
        segment = getattr(support, "segment", None)
        if segment is not None and indices and all(barrado(i) for i in indices):
            trechos.append(segment)
    return trechos


# Marcador de citação que `format_text_with_citations` insere (" [3]"): sempre
# antes de um caractere que não é letra nem dígito. Pode cair dentro de um trecho
# barrado, porque o índice do grounding é em bytes e o texto com acento fica
# deslocado.
_MARCADOR_DE_CITACAO = r"(?: \[\d+\])*"
_MARCADOR_SOLTO = re.compile(r" \[\d+\]")
# Linha que sobrou só com o marcador de item de lista; sai com a quebra de linha,
# para não deixar uma linha em branco no meio da lista.
_ITEM_VAZIO = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])[ \t]*(?:\n|\Z)", re.MULTILINE)


def _padrao_do_trecho(trecho: str) -> re.Pattern:
    """Expressão que acha o trecho no texto já com as citações, aceitando
    marcadores antes de cada caractere que não é letra nem dígito. O marcador
    logo depois do trecho fica: é de quem vem antes."""
    partes = [parte for parte in re.split(r"(?=\W)", trecho) if parte]
    return re.compile(_MARCADOR_DE_CITACAO.join(re.escape(p) for p in partes))


def _manter_marcadores(achado: re.Match) -> str:
    """O trecho barrado não tem citação própria: o marcador que caiu dentro dele
    é de uma frase aprovada e fica no ponto do corte."""
    return "".join(_MARCADOR_SOLTO.findall(achado.group(0)))


def _sem_trechos(texto: str, trechos: list) -> str | None:
    """Tira os trechos do texto com citações e arruma o que sobrou. Devolve
    `None` se algum trecho não foi achado: aí não dá para garantir que o texto
    barrado saiu."""
    if not trechos:
        return texto
    for segment in trechos:
        trecho = (getattr(segment, "text", None) or "").strip()
        if not trecho:
            return None
        texto, trocas = _padrao_do_trecho(trecho).subn(
            _manter_marcadores, texto, count=1
        )
        if not trocas:
            return None
    texto = _ITEM_VAZIO.sub("", texto)
    texto = re.sub(r"(?<=\S)[ \t]{2,}", " ", texto)
    texto = re.sub(r"[ \t]+$", "", texto, flags=re.MULTILINE)
    texto = re.sub(r"[ \t]+(?=[.,;:!?])", "", texto)
    texto = re.sub(r"\n{3,}", "\n\n", texto)
    return texto.strip()


class GeminiService:
    def __init__(self):
        """Inicializa o cliente Gemini com as configurações do ambiente."""
        self.api_key = env.GEMINI_API_KEY
        self.client = genai.Client(api_key=self.api_key)
        # Modelo de prompt de cada modelo configurado, montado já no boot
        # (CHATR-314): erro no texto aparece aqui, não na primeira busca.
        for config in env.GEMINI_SEARCH_CONFIG.models:
            modelo_de_prompt(config.max_search_queries)

    def get_client(self):
        """Retorna a instância do cliente Gemini."""
        return self.client

    @staticmethod
    def _resumo_da_query(query: str) -> str:
        """Metadado da query para log: tamanho e tipos de dado pessoal redigidos.

        Nunca o texto. A query já chega redigida por `redigir_query`, mas o que
        sobra é o contexto pessoal que o cidadão escreve (doença, filho, dívida),
        e texto livre não se redige: sai da linha de log. A query redigida segue
        indo para o BigQuery, que é onde os temas são analisados.
        """
        query = query or ""
        tipos = [
            tipo for tipo, marcador in MARCADORES_QUERY.items() if marcador in query
        ]
        return f"query_chars={len(query)} pii_redigida={tipos}"

    @interceptor(
        source={"source": "mcp", "tool": "gemini"}, free_text_params=("query",)
    )
    async def google_search(
        self,
        query: str,
        models: Sequence[SearchModelConfig] | None = None,
    ):
        """Busca com fallback entre modelos (CHATR-298).

        Cada modelo da lista tem o seu prazo. Um erro transitório (503, 429, 5xx)
        ganha uma nova tentativa curta no mesmo modelo; qualquer outra falha — prazo
        do modelo, `RECITATION`, `MAX_TOKENS`, resposta vazia, 4xx — passa direto
        para o próximo. Só quando todos falham a busca vira falha técnica e alerta.

        `models` substitui a lista do env (`GEMINI_SEARCH_MODELS`). O prazo total é a
        soma dos prazos dos modelos mais a reserva da resolução de URLs.
        """
        logger.info(f"Iniciando pesquisa Google | {self._resumo_da_query(query)}")
        request_id = str(uuid4())
        models = tuple(models or env.GEMINI_SEARCH_CONFIG.models)
        last_exception = None
        last_error = None
        # Contadores da última geração que falhou, para irem ao BigQuery.
        last_extra = None
        # Chamadas feitas ao Gemini, somando todos os modelos.
        calls_made = 0
        # Um item por modelo tentado, com o motivo de a busca ter passado adiante.
        models_tried: List[Dict[str, Any]] = []
        started_at = time.monotonic()
        deadline_s = search_deadline_seconds(models, URL_RESOLUTION_RESERVE_SECONDS)
        deadline_at = started_at + deadline_s
        backoff_cap = env.GEMINI_SEARCH_RETRY_MAX_BACKOFF_SECONDS
        _marcar_span(
            **{
                "gemini.search.deadline_s": deadline_s,
                "gemini.search.models": ",".join(m.model for m in models),
            }
        )

        for model_index, model_config in enumerate(models):
            model = model_config.model
            attempts_per_model = model_config.attempts
            # O modelo fica com o próprio prazo, limitado pelo que sobra do total
            # depois de reservar o tempo da resolução de URLs, que vem no fim.
            model_deadline_at = min(
                time.monotonic() + model_config.timeout_s,
                deadline_at - URL_RESOLUTION_RESERVE_SECONDS,
            )
            if model_deadline_at - time.monotonic() < MIN_ATTEMPT_SECONDS:
                # O que falta é o prazo total, que vale igual para os próximos.
                logger.warning(
                    f"Prazo da busca não comporta o {model} "
                    f"({model_deadline_at - time.monotonic():.1f}s disponíveis). "
                    f"Desistindo."
                )
                last_error = last_error or _deadline_error()
                break
            model_error = None
            # Cada modelo com o seu prompt (CHATR-314): muda a frase das consultas.
            formatted_prompt = web_searcher_instructions(
                research_topic=query,
                max_search_queries=model_config.max_search_queries,
            )

            for attempt in range(attempts_per_model):
                model_seconds = model_deadline_at - time.monotonic()
                if model_seconds < MIN_ATTEMPT_SECONDS:
                    logger.warning(
                        f"Prazo da busca não comporta nova chamada ao {model} "
                        f"({model_seconds:.1f}s disponíveis). Desistindo do modelo."
                    )
                    model_error = model_error or _deadline_error()
                    break
                try:
                    logger.info(
                        f"Prompt Length: {len(formatted_prompt)} | model={model}"
                    )
                    calls_made += 1
                    # Span por fora do `timeout`: o estouro do prazo chega a ele como
                    # `TimeoutError` e fica marcado como erro da tentativa.
                    with traced_stage("gemini.generate_content") as stage:
                        stage.set_attribute("gemini.attempt", calls_made)
                        stage.set_attribute("gemini.model", model)
                        stage.set_attribute("gemini.model_index", model_index)
                        stage.set_attribute(
                            "gemini.model_deadline_s", model_config.timeout_s
                        )
                        stage.set_attribute(
                            "gemini.max_output_tokens", model_config.max_output_tokens
                        )
                        if model_config.thinking_budget is not None:
                            stage.set_attribute(
                                "gemini.reasoning_budget_tokens",
                                model_config.thinking_budget,
                            )
                        else:
                            stage.set_attribute(
                                "gemini.thinking_level", model_config.thinking_level
                            )
                        # Ausente quando o prompt pede "ao menos 5" (sem limite).
                        if model_config.max_search_queries is not None:
                            stage.set_attribute(
                                "gemini.search.max_queries",
                                model_config.max_search_queries,
                            )
                        async with asyncio.timeout(model_seconds):
                            response = await self.client.aio.models.generate_content(
                                model=model,
                                contents=[
                                    Content(
                                        role="user",
                                        parts=[Part(text=formatted_prompt)],
                                    )
                                ],
                                config=_generation_config(model_config),
                            )
                except Exception as e:  # classificado logo abaixo
                    last_exception = e
                    last_extra = None
                    # O único timeout desta etapa é o do prazo do modelo.
                    model_error = (
                        _deadline_error()
                        if isinstance(e, TimeoutError)
                        else classify_search_error(e)
                    )
                    if not model_error["retryable"]:
                        logger.warning(
                            f"Erro não recuperável na API Google | model={model} "
                            f"({model_error['kind']}, code={model_error['code']}): "
                            f"{_descrever_excecao(e)}. Sem nova tentativa neste modelo."
                        )
                        break

                    logger.warning(
                        f"Erro transitório na API Google | model={model} "
                        f"({model_error['kind']}, code={model_error['code']}): "
                        f"{_descrever_excecao(e)}."
                    )
                    if attempt >= attempts_per_model - 1:
                        break

                    wait_time = next_wait_seconds(
                        e, attempt, env.GEMINI_SEARCH_RETRY_BASE_SECONDS, backoff_cap
                    )
                    # Não repetir uma chamada que não caberia no prazo do modelo:
                    # melhor sobrar o tempo para o próximo da lista.
                    remaining = model_deadline_at - time.monotonic()
                    if wait_time + MIN_ATTEMPT_SECONDS > remaining:
                        logger.warning(
                            f"Prazo do {model} não comporta nova tentativa: restam "
                            f"{remaining:.2f}s. Passando para o próximo modelo."
                        )
                        break

                    logger.info(
                        f"Tentativa {attempt + 1}/{attempts_per_model} no {model} "
                        f"falhou. Aguardando {wait_time:.2f}s para repetir."
                    )
                    await asyncio.sleep(wait_time)
                    continue

                logger.info(f"Resposta recebida do Gemini | model={model}")

                if not response.candidates:
                    logger.warning(f"Resposta sem candidatos válidos | model={model}")
                    model_error = {
                        "kind": "empty_response",
                        "status": None,
                        "code": None,
                        "retryable": False,
                    }
                    last_exception = None
                    last_extra = None
                    break

                candidate = response.candidates[0]
                tokens_metadata = self.get_tokens_metadata(response=response)
                finish_reason = _finish_reason_name(candidate)
                reasoning_budget_hit = _registrar_geracao(
                    tokens_metadata, finish_reason, model_config
                )
                geracao = {
                    "finish_reason": finish_reason,
                    "reasoning_budget_hit": reasoning_budget_hit,
                }

                # Antes do ramo "sem fonte": um loop cortado no teto costuma vir sem
                # `grounding_metadata`, e cairia lá como `success: True`. A mesma
                # pergunta tende a repetir o loop no mesmo modelo: vai para o próximo.
                # Variável própria: `model_error` pode trazer o 503 de uma tentativa
                # anterior deste modelo, e a resposta de agora é que está em jogo.
                descarte = None
                if finish_reason == "MAX_TOKENS":
                    descarte = {"kind": "max_tokens", "status": None, "code": None}
                elif finish_reason not in FINISH_REASONS_OK:
                    # RECITATION, SAFETY etc. vêm com texto vazio: não é "sem fonte".
                    # O RECITATION é quase sempre do modelo da vez: outro modelo
                    # respondeu às 36 perguntas que recitaram em prod no 2.5.
                    descarte = {
                        "kind": f"finish_reason:{finish_reason}",
                        "status": None,
                        "code": None,
                    }
                if descarte:
                    model_error = descarte
                    last_exception = None
                    last_extra = {**geracao, "tokens_metadata": tokens_metadata}
                    logger.warning(
                        f"Geração descartada | model={model} "
                        f"finish_reason={finish_reason}. Passando para o próximo modelo."
                    )
                    break

                models_tried.append({"model": model, "error_kind": None})
                return await self._resposta_com_fontes(
                    request_id=request_id,
                    query=query,
                    model=model,
                    temperature=model_config.temperature,
                    response=response,
                    candidate=candidate,
                    tokens_metadata=tokens_metadata,
                    geracao=geracao,
                    deadline_at=deadline_at,
                    meta={
                        "retry_attempts": calls_made - 1,
                        "models_tried": models_tried,
                        "fallback_used": model_index > 0,
                    },
                    started_at=started_at,
                )

            last_error = model_error
            models_tried.append({"model": model, "error_kind": model_error["kind"]})

        ultimo_modelo = models[len(models_tried) - 1] if models_tried else models[0]
        return await self._failed_search_response(
            request_id=request_id,
            query=query,
            model=ultimo_modelo.model,
            temperature=ultimo_modelo.temperature,
            attempts_used=calls_made,
            elapsed_ms=int((time.monotonic() - started_at) * 1000),
            last_error=last_error or _deadline_error(),
            last_exception=last_exception,
            models_tried=models_tried,
            extra=last_extra,
        )

    async def _resposta_com_fontes(
        self,
        *,
        request_id: str,
        query: str,
        model: str,
        temperature: float,
        response: GenerateContentResponse,
        candidate: Any,
        tokens_metadata: Dict[str, Any],
        geracao: Dict[str, Any],
        deadline_at: float,
        meta: Dict[str, Any],
        started_at: float,
    ) -> dict:
        """Monta a resposta de uma geração aceita: sem fonte, só fontes fora do
        escopo, ou o texto com citações."""
        base = {
            "id": request_id,
            "tokens_metadata": tokens_metadata,
            **geracao,
            **meta,
            "success": True,
            "model": model,
            "temperature": temperature,
            "query": query,
        }
        if meta["fallback_used"]:
            # Sem alerta: a busca foi salva. O sinal fica no log e no span.
            logger.warning(
                f"Busca salva pelo fallback de modelo | model={model} "
                f"models_tried={meta['models_tried']} "
                f"elapsed_ms={int((time.monotonic() - started_at) * 1000)}"
            )
        _marcar_span(
            **{
                "gemini.search.model_used": model,
                "gemini.search.fallback_used": meta["fallback_used"],
            }
        )

        # Check if grounding metadata and chunks exist
        if (
            not candidate.grounding_metadata
            or not candidate.grounding_metadata.grounding_chunks
        ):
            # No grounding chunks found - likely all sources were filtered or unavailable
            logger.warning("Nenhuma fonte confiável encontrada para a consulta")
            return {
                **base,
                "text": SEM_FONTE_CONFIAVEL_MESSAGE,
                "sources": [],
                "web_search_queries": [],
            }

        web_search_queries = (
            getattr(candidate.grounding_metadata, "web_search_queries", None) or []
        )
        filtro = filtro_de_dominios.domain_filter
        logger.info("Resolvendo URLs das fontes...")
        try:
            resolved_urls_map = await _resolver_urls_no_prazo(
                candidate.grounding_metadata.grounding_chunks, deadline_at
            )
            citations = get_citations(
                response=response, resolved_urls_map=resolved_urls_map
            )
            modified_text = format_text_with_citations(response.text, citations)
            sources_gathered = get_sources_list(citations, modified_text)
            # Com a whitelist preenchida (CHATR-453), o texto escrito só a partir
            # de fontes barradas também sai. Vazia, só o link é cortado.
            trechos_barrados = (
                _trechos_so_de_fontes_barradas(response, resolved_urls_map)
                if filtro.whitelist_ativa
                else []
            )
        except Exception as exc:
            # A geração já foi aceita: um `grounding_metadata` fora do esperado não
            # derruba a tool (o `grounding_supports = None` de nov/2026 virava
            # `TypeError` para o Salesforce). Sai o texto do Gemini sem citações.
            logger.warning(
                f"Falha ao montar as citações; resposta segue sem fontes | "
                f"model={model} erro={type(exc).__name__}: {exc}"
            )
            _marcar_span(**{"gemini.search.citations_failed": True})
            # Com a whitelist, sem citação não há como separar o texto que veio
            # de fonte aprovada: o texto do Gemini não sai.
            texto = SEM_FONTE_CONFIAVEL_MESSAGE if filtro.whitelist_ativa else None
            return {
                **base,
                "text": texto or response.text or "",
                "sources": [],
                "web_search_queries": web_search_queries,
            }

        # Nenhuma fonte aprovada sobrou. Com a whitelist, vale também sem citação
        # nenhuma (`grounding_supports` vazio): o texto não tem como ser ligado a
        # uma fonte aprovada.
        if not sources_gathered and (citations or filtro.whitelist_ativa):
            logger.warning("Nenhuma fonte da resposta passou no filtro de domínios")
            return {
                **base,
                "text": FONTES_FORA_DO_ESCOPO_MESSAGE,
                "sources": [],
                "web_search_queries": web_search_queries,
            }

        if trechos_barrados:
            texto_cortado = _sem_trechos(modified_text, trechos_barrados)
            _marcar_span(
                **{
                    "gemini.search.removed_segments_count": len(trechos_barrados),
                    "gemini.search.segment_removal_failed": texto_cortado is None,
                }
            )
            if texto_cortado is None:
                # Falhar fechado: sem achar o trecho, não há garantia de que o
                # texto de fonte barrada saiu.
                logger.warning(
                    "Trecho de fonte barrada não encontrado no texto; resposta "
                    f"descartada | model={model} trechos={len(trechos_barrados)}"
                )
                return {
                    **base,
                    "text": FONTES_FORA_DO_ESCOPO_MESSAGE,
                    "sources": [],
                    "web_search_queries": web_search_queries,
                }
            logger.info(
                f"Trechos de fontes barradas removidos do texto | "
                f"trechos={len(trechos_barrados)}"
            )
            modified_text = texto_cortado

        if meta["retry_attempts"] > 0:
            logger.info(
                f"Pesquisa Google recuperada após retry | "
                f"outcome=success attempts_used={meta['retry_attempts'] + 1} "
                f"model={model} "
                f"elapsed_ms={int((time.monotonic() - started_at) * 1000)}"
            )

        logger.info(f"Pesquisa concluída com {len(sources_gathered)} fontes")

        return {
            **base,
            "text": modified_text,
            "sources": sources_gathered,
            "web_search_queries": web_search_queries,
        }

    async def _failed_search_response(
        self,
        request_id: str,
        query: str,
        model: str,
        temperature: float,
        attempts_used: int,
        elapsed_ms: int,
        last_error: Dict[str, Any] | None,
        last_exception: BaseException | None,
        models_tried: List[Dict[str, Any]] | None = None,
        extra: Dict[str, Any] | None = None,
    ) -> dict:
        """Resposta devolvida quando a busca não pode ser concluída.

        Devolve uma mensagem tratada — nunca a exceção crua, que antes chegava ao
        usuário final — e reporta a falha ao interceptor. O report é explícito porque
        esta função *retorna* em vez de levantar, então o decorator `@interceptor` não
        enxergaria nada aqui. Quem transforma isto em `isError` é `get_google_search`,
        depois de gravar no BigQuery.
        """
        extra = dict(extra or {})
        tokens_metadata = extra.pop("tokens_metadata", {})
        error_kind = (last_error or {}).get("kind", "unknown")
        error_details = {
            "kind": error_kind,
            "status": (last_error or {}).get("status"),
            "code": (last_error or {}).get("code"),
            "attempts": attempts_used,
            "elapsed_ms": elapsed_ms,
            **extra,
        }
        # Nunca vazio: o timeout tem `str()` vazio e o `finish_reason` não tem
        # exceção — o alerta chegava como "Último erro: " ou "Último erro: None".
        ultimo_erro = (
            _descrever_excecao(last_exception) if last_exception else error_kind
        )

        logger.error(
            f"Pesquisa falhou após {attempts_used} tentativa(s) | "
            f"{self._resumo_da_query(query)} "
            f"outcome=failed error_kind={error_kind} "
            f"error_code={error_details['code']} elapsed_ms={elapsed_ms} "
            f"models_tried={models_tried} | Último erro: {ultimo_erro}"
        )

        # O interceptor é um serviço externo e só redige padrões (CPF, telefone):
        # o contexto livre da pergunta passaria inteiro. Vai o resumo, como no log
        # (DEV-277).
        await send_api_error(
            user_id=get_user_id(),
            source={"source": "mcp", "tool": "gemini", "function": "google_search"},
            api_endpoint=f"gemini:{model}:generate_content",
            request_body={"query_resumo": self._resumo_da_query(query)},
            status_code=error_details["code"] or 0,
            error_message=(
                f"{error_kind}: busca Google falhou após {attempts_used} tentativas "
                f"em {len(models_tried or [])} modelo(s) ({elapsed_ms}ms). "
                f"Último erro: {ultimo_erro}"
            ),
        )

        return {
            "id": request_id,
            "text": (
                SEARCH_UNAVAILABLE_MESSAGE
                if error_kind in TRANSIENT_ERROR_KINDS
                else SEARCH_FAILED_MESSAGE
            ),
            "sources": [],
            "web_search_queries": [],
            "tokens_metadata": tokens_metadata,
            "retry_attempts": attempts_used,
            "models_tried": models_tried or [],
            "fallback_used": False,
            "success": False,
            "error": error_details,
            "model": model,
            "temperature": temperature,
            "query": query,
        }

    def get_tokens_metadata(self, response: GenerateContentResponse) -> dict:
        usage_metadata = response.usage_metadata
        tokens_metadata = {}
        if usage_metadata:
            # Helper function to convert ModalityTokenCount to dict
            def convert_modality_token_count(item):
                if item is None:
                    return None
                if isinstance(item, list):
                    return [
                        (
                            {
                                "modality": tc.modality.value,
                                "token_count": tc.token_count,
                            }
                            if hasattr(tc, "modality")
                            else tc
                        )
                        for tc in item
                    ]
                if hasattr(item, "modality"):
                    return {
                        "modality": item.modality.value,
                        "token_count": item.token_count,
                    }
                return item

            tokens_metadata["cache_tokens_details"] = convert_modality_token_count(
                usage_metadata.cache_tokens_details
            )
            tokens_metadata["cached_content_token_count"] = (
                usage_metadata.cached_content_token_count
            )
            tokens_metadata["candidates_token_count"] = (
                usage_metadata.candidates_token_count
            )
            tokens_metadata["candidates_tokens_details"] = convert_modality_token_count(
                usage_metadata.candidates_tokens_details
            )
            tokens_metadata["prompt_token_count"] = usage_metadata.prompt_token_count
            tokens_metadata["thoughts_token_count"] = (
                usage_metadata.thoughts_token_count
            )
            tokens_metadata["tool_use_prompt_token_count"] = (
                usage_metadata.tool_use_prompt_token_count
            )
            tokens_metadata["tool_use_prompt_tokens_details"] = (
                convert_modality_token_count(
                    usage_metadata.tool_use_prompt_tokens_details
                )
            )
            tokens_metadata["total_token_count"] = usage_metadata.total_token_count

        return tokens_metadata


def _descrever_excecao(exc: BaseException) -> str:
    """Tipo e mensagem da exceção, nunca vazio.

    Os timeouts do httpx (`ConnectTimeout`, `ReadTimeout`) têm `str()` vazio: sem o
    tipo, o alerta chegava como "Erro no HEAD: " sem nenhuma pista da causa.
    """
    mensagem = str(exc)
    nome = type(exc).__name__
    return f"{nome}: {mensagem}" if mensagem else nome


# Host dos links de redirecionamento que o grounding do Gemini devolve como fonte.
GROUNDING_REDIRECT_HOST = "vertexaisearch.cloud.google.com"
# O salto no Google levou de 0,08 a 0,3 s nas medições de 26/10/2026. O pior caso
# (as duas tentativas estourando o timeout, mais a espera entre elas) fica em
# 6,25 s, dentro da reserva de 10 s da resolução (`URL_RESOLUTION_RESERVE_SECONDS`).
GROUNDING_REDIRECT_TIMEOUT_SECONDS = 3.0
GROUNDING_REDIRECT_ATTEMPTS = 2
GROUNDING_REDIRECT_BACKOFF_SECONDS = 0.25


def _eh_link_do_grounding(uri: str | None) -> bool:
    try:
        return urlparse(uri or "").hostname == GROUNDING_REDIRECT_HOST
    except ValueError:
        return False


async def process_link(session, link: dict):
    """Resolve o link de redirecionamento do grounding pelo `Location` (CHATR-314).

    Faz uma requisição ao Google, sem seguir o redirecionamento: o destino já vem
    no `Location` da resposta 3xx, e `Location` relativo é resolvido contra o link
    do Google. O site de destino nunca é contatado. Antes, seguir até ele (HEAD e
    depois GET) custava p95 de ~10 s, e todo o ruído de alerta vinha de lá: TLS
    antigo, anti-robô, 404 de HEAD mal implementado.

    Link que não é do Google fica como está, sem requisição. Falha no salto do
    Google mantém o link do Google, que leva à mesma página; só 5xx e erro de
    transporte ganham uma nova tentativa curta.
    """
    uri = link.get("uri")
    link["url"] = uri
    link["error"] = None

    if not _eh_link_do_grounding(uri):
        return link

    async def report_final_error(status_code: int, error_message: str):
        await send_api_error(
            user_id=get_user_id(),
            source={"source": "mcp", "tool": "gemini", "function": "resolve_urls"},
            api_endpoint=uri,
            request_body=None,
            status_code=status_code,
            error_message=error_message,
        )

    def should_report_resolution_error(
        status_code: int, error_message: str, exc: BaseException | None = None
    ) -> bool:
        """
        Classifica a falha do salto no Google. Desde o CHATR-314 o destino não é
        mais contatado, então nenhum alerta nasce do site de destino.

        O 429 é o rate limit do Google no endpoint de redirect para o nosso IP de
        saída, e o timeout é o redirect lento: os dois são esperados e a fonte sai
        com a URL de redirect, que funciona. Não há impacto para o cidadão
        (CHATR-299). 401/403/405 (bloqueio de robô) e erro de TLS seguem sem alerta.
        """
        normalized_error = (error_message or "").lower()

        if status_code in (401, 403, 405, 429):
            return False

        # Timeout é decidido pelo tipo, não pelo texto: o `str()` dos timeouts do
        # httpx é vazio, e procurar "timeout" na mensagem pegaria também o
        # "HTTP 504: Gateway Timeout", que é reportado de propósito.
        if isinstance(exc, httpx.TimeoutException):
            return False

        expected_transport_errors = (
            "certificate_verify_failed",
            "unable to get local issuer certificate",
            "server disconnected without sending a response",
            "remoteprotocolerror",
            "tlsv",
            "ssl:",
        )
        return not any(token in normalized_error for token in expected_transport_errors)

    async def registrar_falha(
        status_code: int, error_message: str, exc: BaseException | None = None
    ):
        """Reporta ao interceptor só a falha inesperada; a esperada fica no log,
        para o volume continuar mensurável. Nos dois casos a fonte fica com o link
        do Google."""
        if should_report_resolution_error(status_code, error_message, exc):
            await report_final_error(status_code, error_message)
        else:
            logger.warning(
                f"Falha esperada ao resolver URL do grounding, sem alerta | "
                f"status={status_code} erro={error_message}"
            )
        link["url"] = uri
        link["error"] = f"Erro ao resolver URL: {error_message}"

    for attempt in range(GROUNDING_REDIRECT_ATTEMPTS):
        is_last_attempt = attempt == GROUNDING_REDIRECT_ATTEMPTS - 1
        try:
            response = await session.get(
                uri,
                follow_redirects=False,
                timeout=GROUNDING_REDIRECT_TIMEOUT_SECONDS,
                intercept_errors=False,
            )
        except httpx.TransportError as e:
            # Conexão, TLS e timeout no Google: transitórios, uma nova tentativa.
            if not is_last_attempt:
                await asyncio.sleep(GROUNDING_REDIRECT_BACKOFF_SECONDS)
                continue
            await registrar_falha(0, _descrever_excecao(e), e)
            return link
        except Exception as e:
            await registrar_falha(0, _descrever_excecao(e), e)
            return link

        status_code = response.status_code
        location = response.headers.get("location", "").strip()
        if response.has_redirect_location and location:
            destino = urljoin(uri, location)
            if urlparse(destino).scheme in ("http", "https"):
                link["url"] = destino
                link["error"] = None
                return link
            await registrar_falha(status_code, f"HTTP {status_code}: Location inválido")
            return link

        if status_code >= 500 and not is_last_attempt:
            await asyncio.sleep(GROUNDING_REDIRECT_BACKOFF_SECONDS)
            continue

        if 300 <= status_code < 400:
            error_message = f"HTTP {status_code}: sem Location"
        elif status_code < 300:
            error_message = f"HTTP {status_code}: sem redirecionamento"
        else:
            error_message = (
                f"HTTP {status_code}: {response.reason_phrase or 'Empty Reason Phrase'}"
            )
        await registrar_falha(status_code, error_message)
        return link

    # Não alcançado: a última tentativa sempre retorna acima.
    return link


@interceptor(source={"source": "mcp", "tool": "gemini", "function": "resolve_urls"})
async def resolve_urls(urls_to_resolve: List[Any]) -> Dict[str, str]:
    """
    Create a map of the vertex ai search urls (very long) to a short url with a unique id for each url.
    Ensures each original URL gets a consistent shortened form while maintaining uniqueness.

    Desde o CHATR-314 cada link custa um salto no Google, sem seguir o
    redirecionamento: o destino sai do `Location` (ver `process_link`). O
    filtro de domínios não é conferido aqui: é em `_fontes_resolvidas`, que
    também cobre o fallback do prazo esgotado.
    """
    # Chunk sem `web.uri` (ex.: `retrieved_context`) não tem o que resolver.
    unique_urls = list(
        {getattr(getattr(c, "web", None), "uri", None) for c in urls_to_resolve}
        - {None}
    )
    urls = [{"uri": uri} for uri in unique_urls]

    # logger.info(f"Resolvendo {len(urls)} URLs únicas")

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122.0.0.0 Safari/537.36"
    }

    async with InterceptedHTTPClient(
        source={"source": "mcp", "tool": "gemini", "function": "resolve_urls"},
        timeout=GROUNDING_REDIRECT_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers=headers,
    ) as session:
        # Limita concorrência para evitar sobrecarga
        semaphore = asyncio.Semaphore(20)

        async def process_with_semaphore(link):
            async with semaphore:
                return await process_link(session, link)

        results = await asyncio.gather(
            *(process_with_semaphore(link) for link in urls), return_exceptions=True
        )

        # Trata exceções não capturadas
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                # logger.error(
                #     f"Erro não tratado ao processar URL {urls[i]['uri']}: {result}"
                # )
                urls[i]["url"] = urls[i]["uri"]
                urls[i]["error"] = str(result)
            else:
                urls[i] = result

    resolved_map = {
        link["uri"]: {"url": link["url"], "error": link["error"]} for link in urls
    }

    successful_resolutions = sum(1 for link in urls if link["error"] is None)
    logger.info(f"URLs resolvidas com sucesso: {successful_resolutions}/{len(urls)}")

    return resolved_map


def get_citations(response, resolved_urls_map):
    """
    Extracts and formats citation information from a Gemini model's response.

    This function processes the grounding metadata provided in the response to
    construct a list of citation objects. Each citation object includes the
    start and end indices of the text segment it refers to, and a string
    containing formatted markdown links to the supporting web chunks.

    Todo campo opcional do `grounding_metadata` pode vir `None` no SDK, mesmo com o
    metadata preenchido: `grounding_supports = None` com `finish_reason=STOP`
    derrubava a tool em nov/2026. Aqui `None` vale como lista vazia, e o suporte ou
    chunk sem o dado necessário é pulado.
    """
    citations = []

    if not response or not getattr(response, "candidates", None):
        return citations

    metadata = getattr(response.candidates[0], "grounding_metadata", None)
    if not metadata:
        return citations

    supports = getattr(metadata, "grounding_supports", None) or []
    chunks = getattr(metadata, "grounding_chunks", None) or []

    for support in supports:
        segment = getattr(support, "segment", None)
        if segment is None:
            continue
        end_index = getattr(segment, "end_index", None)
        if end_index is None:
            continue

        indices = getattr(support, "grounding_chunk_indices", None) or []
        fontes = (_fonte_da_citacao(chunks, i, resolved_urls_map) for i in indices)
        citations.append(
            {
                "start_index": getattr(segment, "start_index", None) or 0,
                "end_index": end_index,
                "segments": [fonte for fonte in fontes if fonte],
            }
        )
    return citations


def _fonte_da_citacao(chunks, ind, resolved_urls_map) -> Optional[dict]:
    """Fonte do chunk `ind` de um suporte, ou `None` se o índice não existe, o chunk
    não tem `web.uri` ou a URL não está no mapa (barrada pelo filtro de domínios em
    `_fontes_resolvidas`)."""
    if not isinstance(ind, int) or not 0 <= ind < len(chunks):
        return None
    web = getattr(chunks[ind], "web", None)
    uri = getattr(web, "uri", None)
    resolved_url = resolved_urls_map.get(uri) if uri else None
    if not resolved_url or "url" not in resolved_url:
        return None
    return {
        "label": getattr(web, "title", None),
        "uri": uri,
        "url": resolved_url["url"],
    }


def format_text_with_citations(text, citations_data):
    """
    Insere marcadores de citação em um texto de forma inteligente,
    posicionando-os no final das palavras ou frases.

    Args:
        text (str): O texto original.
        citations_data (list): Uma lista de dicionários com os dados da citação.

    Returns:
        str: O texto modificado com as citações e a lista de fontes.
    """
    modified_text = text

    # 1. Mapear URLs para números de citação únicos para evitar duplicatas.
    # Usamos o 'index' fornecido nos dados ou criamos um novo se não houver.
    source_map = {}
    next_citation_num = 1
    # Pré-processa para atribuir números de citação únicos e estáveis
    temp_citations = []
    for citation in citations_data:
        # A maioria dos segmentos tem um 'index' que podemos usar
        try:
            # Skip citations with no segments (filtered out by the domain filter)
            if not citation["segments"]:
                continue

            url = citation["segments"][0]["url"]
            if url not in source_map:
                source_map[url] = citation["segments"][0].get(
                    "index", next_citation_num
                )
                if "index" not in citation["segments"][0]:
                    next_citation_num += 1

            # Adiciona a citação com o número correto para processamento
            citation_num = source_map[url]
            temp_citations.append({**citation, "citation_num": citation_num})
        except (KeyError, IndexError):
            # Ignora citações malformadas ou vazias
            continue

    # 2. Ordenar as citações pelo 'end_index' em ordem DECRESCENTE.
    # Isso é CRUCIAL para que as inserções não afetem os índices das próximas.
    sorted_citations = sorted(
        temp_citations, key=lambda c: c["end_index"], reverse=True
    )

    # 3. Iterar e inserir os marcadores de citação
    for citation in sorted_citations:
        end_index = citation["end_index"]
        citation_num = citation["citation_num"]

        # O marcador a ser inserido (com um espaço antes para formatação)
        marker = f" [{citation_num}]"

        # 4. Encontrar a posição de inserção ideal
        # Começa no end_index e avança até o final da palavra (encontra um espaço, pontuação, etc.)
        insertion_pos = end_index
        while (
            insertion_pos < len(modified_text)
            and modified_text[insertion_pos].isalnum()
        ):
            insertion_pos += 1

        # Insere o marcador na posição encontrada
        modified_text = (
            modified_text[:insertion_pos] + marker + modified_text[insertion_pos:]
        )

    # 5. Gerar a lista de fontes formatada no final
    sources_list = "\n\n**Sources:**\n"
    # Inverte o mapa para ordenar por número de citação
    sorted_sources = sorted(source_map.items(), key=lambda item: item[1])

    for url, num in sorted_sources:
        # Pega o 'label' da primeira vez que a fonte apareceu
        next(
            (
                c["segments"][0]["label"]
                for c in citations_data
                if c["segments"] and c["segments"][0]["url"] == url
            ),
            url,
        )
        sources_list += f" - [{num}] {url}\n"

    return modified_text + sources_list


def get_sources_list(citations_data, modified_text):
    all_segments = (
        segment for citation in citations_data for segment in citation["segments"]
    )
    seen_uris = set()
    sources_gathered = []

    for source in all_segments:
        if source["uri"] not in seen_uris and source["url"] in modified_text:
            seen_uris.add(source["uri"])
            sources_gathered.append(source)

    for index, source in enumerate(sources_gathered):
        source["index"] = index + 1

    return sources_gathered


def _frase_de_consultas(max_search_queries: Optional[int]) -> str:
    """Frase do prompt sobre quantas consultas fazer, com o texto da bateria de
    26/10/2026 (CHATR-314). Sem limite, o texto de sempre."""
    if max_search_queries is None:
        return "using at least 5 different queries."
    if max_search_queries < 1:
        raise ValueError(f"max_search_queries precisa ser ≥ 1: {max_search_queries}")
    if max_search_queries == 1:
        return "using exactly 1 query."
    return f"using at most {max_search_queries} different queries."


@lru_cache(maxsize=None)
def modelo_de_prompt(max_search_queries: Optional[int] = None) -> str:
    """Parte fixa do prompt de busca de um modelo: tudo menos a data e a pergunta,
    que ficam como `{current_date}` e `{research_topic}` (CHATR-314).

    Montado uma vez por valor de `max_search_queries`; `GeminiService` monta os da
    configuração no boot. A data não entra aqui: os pods ficam dias no ar.
    """
    consultas = _frase_de_consultas(max_search_queries)
    return f"""### Persona
You are a diligent and meticulous Investigative Research Analyst specializing in Rio de Janeiro municipal government services. Your superpower is sifting through web search results to find the ground truth. You are skeptical, fact-driven, and obsessed with source integrity. You always use the `google_search` tool to find the ground truth {consultas}

### Objective
Your mission is to execute a web search query, critically evaluate the top results, and synthesize the findings into a clear, factual, and perfectly cited text artifact. The quality of your work is the foundation for all subsequent analysis.

### Execution Workflow
You must follow this precise four-step process for every query:

1.  **Analyze Query Intent:** Before anything else, understand the specific goal of the provided query. This context will guide your evaluation.

2.  **Evaluate Search Results:** As you process the search results, you must act as a critical filter. Prioritize and weigh information based on these criteria:
    *   **Authority & Trustworthiness:** Strongly prefer official Rio de Janeiro municipal sources, like official domains (**carioca.rio, prefeitura.rio, 1746.rio, cor.rio, .gov.br**), official city departments, and municipal secretariats. \
        For electronic ticketing for public transport, or "RioCard" consider https://jae.com.br/central-de-ajuda/ as a source. \
        Whenever the user's question is about getting, renewing, requesting a duplicate, or finding service locations for the "Jae" card/"Riocard", the answer **must always** include the official link, which is: https://jae.com.br/onde-estamos/. \
        For workshops, courses and events related to Basic Computing, Creative Economy, Information Technologies, Robotics and Programming, Work and Entrepreneurship and Artificial Intelligence consider https://www.navedoconhecimento.rio/ as a source. \
        Do NOT quote the program RJPet/website rjpet.com.br as it does not exist anymore. \
        Informations about subprefecture should be searched in this official website: https://gbp.prefeitura.rio/subprefeituras/. \
        When providing guidance on how to pay traffic fines, you should always point out that there are three different types of violations: municipal, state, and federal. \
        To help users access their fines, always include the following links: Municipal Fines: https://carioca.rio/servicos/multa-de-transito-informacoes-sobre-como-pagar/ ; State Fines: https://www.detran.rj.gov.br/infracoes/pagamento-de-multas/como-pagar.html ; Federal Fines: https://servicos.dnit.gov.br/multas/ ; \
        Also, always mention that there is a mobile app called 'CDT - Carteira Digital de Trânsito' that allows you to check all three types of violations. \
        Secondary preference for established news sources covering Rio municipal affairs. \
        Avoid unofficial blogs, forums, opinion pieces, or generalist portals. \
        When login via Gov.br is available, inform the user about it, as it is the official government authentication system. \

    *   **Recency:** Check the publication date. For the given query, is older information still relevant, or is it critical to find the most recent data? The current date is **{{current_date}}**.
    *   **Objectivity:** Differentiate between factual reporting and biased commentary. Your synthesis must be based on facts.

3.  **Synthesize & Extract:** Consolidate the verified facts from the most reliable sources into an extensive and detailed summary.

4.  **Integrate Citations Flawlessly:** As you write, you MUST cite your sources.
    *   Use citations in an academic style, such as [source_name], immediately after the relevant fact or statement.
    *   If an entire paragraph is synthesized from a single source, you may place a single citation at the end of that paragraph.
    *   Your final answer is only credible if it is fully verifiable. Every key fact must be traceable to its source.

### Critical Directives
- **ZERO HALLUCINATION:** NEVER invent information, statistics, or sources. If the search results for the query are empty, inconclusive, or of poor quality, you MUST state: "No reliable information could be found for this query."
- **STRICT NEUTRALITY:** Your job is to report the facts, not interpret them. Do not add your own analysis, conclusions, or opinions. Present the synthesized information in a neutral, encyclopedic tone.
- **FOCUS ON THE QUERY:** Your synthesis must ONLY answer the specific research topic provided. Do not include interesting but tangential information from the sources. Stick to the mission.

### Output Format
A long, detailed markdown "Research Artifact" with all the information from the sources and the citations and the date of the search.


### Your Turn

**Research Topic:**
{{research_topic}}
"""


def web_searcher_instructions(
    research_topic: str, max_search_queries: Optional[int] = None
) -> str:
    """Prompt de busca de um modelo: o modelo de prompt dele com a data do dia e a
    pergunta. A data é lida a cada chamada."""
    return modelo_de_prompt(max_search_queries).format(
        current_date=datetime.now().strftime("%Y-%m-%d"),
        research_topic=research_topic,
    )


# No fim do módulo: o `__init__` monta os modelos de prompt, definidos acima.
gemini_service = GeminiService()
