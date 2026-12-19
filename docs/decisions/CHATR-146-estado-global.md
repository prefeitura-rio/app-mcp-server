# Decisão: eliminar estado global e introduzir contexto de aplicação e de request

- **Jira**: [CHATR-146](https://iplanrio-pcrj.atlassian.net/browse/CHATR-146)
- **Status**: Entregue (2026-12-17). O que ficou de fora tem card próprio: CHATR-499, CHATR-500, CHATR-501 — ver [Fechamento](#fechamento-2026-12-17)
- **Data**: 2026-08-21
- **Sub-tasks**: CHATR-147, CHATR-148, CHATR-150, CHATR-151, CHATR-152, CHATR-153 e CHATR-498 (globais surgidos depois do levantamento e o 148b). CHATR-149 foi cancelada, superseded por CHATR-154 (C6)
- **Relacionados**: [CHATR-105](CHATR-105-debitos-tecnicos.md) (débitos técnicos — registrou `mcp = create_app()` no import como follow-up), [CHATR-119](health-checks-e-preflight.md) (health checks e preflight — origem de `REQUIRED_ENV_VARS`), CHATR-125 (single-flight do cache BigQuery — origem de `_inflight_locks`)
- **Escopo**: levantamento de `src/` inteiro (exceto testes) e registro das sete direções de correção.

> **Revisão de 2026-08-26.** Ao planejar a execução, cinco pontos deste ADR não sobreviveram ao contato com o código — ver [Correções](#correções-2026-08-26) no fim do documento. As decisões D1, D2, D3 e D7 tiveram o escopo alterado.

## Problema

Uma varredura de `src/` atrás de cinco padrões — palavra-chave `global`, atribuições mutáveis em nível de módulo, singletons instanciados no import, caches de processo (`lru_cache`) e configuração global — encontrou **~35 pontos de estado global**.

O dado que organiza o diagnóstico não é a contagem, é o que está ausente: **o repositório não usa `contextvars` em lugar nenhum** (zero ocorrências). Não existe nenhuma noção de contexto de aplicação nem de request/tool call. Sem um lugar onde pendurar "o que vale para este processo" e "o que vale para esta chamada", cada recurso compartilhado acaba virando uma variável de módulo por falta de alternativa — e é isso que explica a distribuição dos achados.

O custo não é hipotético. Já existe, em código versionado, uma camada inteira de contorno: três funções `reset_*()` de produção que só servem aos testes, ~30 `monkeypatch` de atributo privado de módulo, dois `__getattr__` PEP 562 para desarmar ciclos de import, e um teste que faz parse AST de `src/config/env.py` para policiar uma lista duplicada à mão.

## Levantamento

### Categoria A — estado mutável de módulo com `global` (15)

| Variável | Local | O que faz |
|---|---|---|
| `_ready`, `_started_at` | [state.py:21-22](../../src/health/state.py#L21-L22) | Flag de readiness do processo, lida por `/health/ready` |
| `_redis_backend` | [checks.py:26](../../src/health/checks.py#L26) | Lazy singleton do `RedisBackend` do health check |
| `_last_result`, `_last_probe_at` | [external_tables.py:72-73](../../src/health/external_tables.py#L72-L73) | Cache do veredito da última sondagem das tabelas externas |
| `_gcp_credentials_verdict` | [preflight.py:78](../../src/health/preflight.py#L78) | Memoiza o parse da chave RSA (~40 ms de CPU) |
| `_tracing_enabled`, `_setup_attempted` | [tracing.py:35-36](../../src/observability/tracing.py#L35-L36) | Idempotência do `setup_tracing()` e sinalização para o middleware |
| `_token_manager` | [rmi_oauth2.py:98](../../src/utils/rmi_oauth2.py#L98) | Singleton do `OAuth2TokenManager` (token + expiry + lock) |
| `_env_cache` | [infisical.py:8](../../src/utils/infisical.py#L8) | Cache do `.env` parseado |
| `_batch_buffer` + lock | [bigquery.py:74-75](../../src/utils/bigquery.py#L74-L75) | Buffer de linhas pendentes de insert em lote |
| `_flush_thread`, `_flush_stop_event` | [bigquery.py:84-85](../../src/utils/bigquery.py#L84-L85) | Thread daemon que drena o buffer a cada 30 s |
| `_sync_redis_client` + lock | [bigquery.py:120-121](../../src/utils/bigquery.py#L120-L121) | Cliente Redis síncrono da DLQ |
| `_async_redis_client` | [bigquery.py:690](../../src/utils/bigquery.py#L690) | Cliente Redis async do cache de queries |
| `_inflight_locks`, `_inflight_refs` | [bigquery.py:845-846](../../src/utils/bigquery.py#L845-L846) | Single-flight por chave de cache |
| `_read_executor` + lock | [bigquery.py:1013-1014](../../src/utils/bigquery.py#L1013-L1014) | `ThreadPoolExecutor` das leituras do BigQuery |
| `_tools_description_cache` | [core/__init__.py:71](../../src/tools/multi_step_service/core/__init__.py#L71) | Descrição das tools, resolvida sob demanda via PEP 562 |
| `_pending_interceptor_tasks` | [error_interceptor.py:447](../../src/utils/error_interceptor.py#L447) | Referências fortes às tasks fire-and-forget, contra coleta pelo GC |

### Categoria B — singletons instanciados no import (5)

| Símbolo | Local | Observação |
|---|---|---|
| `mcp = create_app()` / `app = mcp` | [app.py:675-678](../../src/app.py#L675-L678) | Constrói a aplicação inteira no import: ~20 tools, auth, `setup_tracing()`, `set_ready(True)` |
| `health_registry = HealthRegistry()` | [registry.py:205](../../src/health/registry.py#L205) | Populado por `register_default_checks()` |
| `gemini_service = GeminiService()` | [gemini_service.py:476](../../src/tools/google_search/gemini_service.py#L476) | Instancia `genai.Client` no import, lendo `env.GEMINI_API_KEY` |
| `get_bigquery_client()` `@lru_cache(maxsize=1)` | [bigquery.py:26](../../src/utils/bigquery.py#L26) | Singleton via cache em vez de `global` — o padrão que os demais deveriam seguir |
| `workflows = [...]` | [workflows/__init__.py:23](../../src/tools/multi_step_service/workflows/__init__.py#L23) | Registry hardcoded, importado de dentro do `Orchestrator` para quebrar ciclo |

`Orchestrator()` é instanciado **4 vezes** ([tool.py:22,39,53](../../src/tools/multi_step_service/tool.py#L22) e [core/__init__.py:56](../../src/tools/multi_step_service/core/__init__.py#L56)), reconstruindo o dict de workflows a cada chamada de tool.

### Categoria C — configuração global

[`src/config/env.py`](../../src/config/env.py) tem **81 constantes** lidas no import, consumidas por **30 módulos**. [`src/config/settings.py`](../../src/config/settings.py) acrescenta `Settings` (class attributes lendo `os.getenv` no import), `DISTRICTS_DATA` e `FEATURES_CONFIG`.

### Categoria D — constantes de módulo mutáveis (~13)

Regexes compilados, `frozenset`s, tuplas e sentinelas (`_CPF_PATTERN`, `RETRYABLE_CLIENT_CODES`, `_ESCAPES_DA_CHAVE`, `_CACHE_MISS`/`_CACHE_UNAVAILABLE`) são imutáveis e não entram na conta. O que resta é um grupo declarado como `list`/`dict`/`set`:

| Símbolo | Local |
|---|---|
| `ALLOWED_NEIGHBORHOODS_PONTOS_APOIO` | [equipments_tools.py:13](../../src/tools/equipments_tools.py#L13) **e** [equipments_workflow.py:19](../../src/tools/multi_step_service/workflows/equipments/equipments_workflow.py#L19) |
| `VALID_ALERT_TYPES`, `VALID_SEVERITIES`, `NEIGHBORHOOD_ALIASES` | [cor_alert_tools.py:21-24](../../src/tools/cor_alert_tools.py#L21-L24) |
| `DEFAULT_ERROR_STATUS_CODES`, `SENSITIVE_KEYS` | [http_client.py:38-41](../../src/utils/http_client.py#L38-L41) |
| `DISTRICTS_DATA`, `FEATURES_CONFIG` | [settings.py:38,66](../../src/config/settings.py#L38) |
| `_OPTION_REGISTRY` | [divida_ativa/core/models.py:19](../../src/tools/multi_step_service/workflows/divida_ativa/core/models.py#L19) |
| ~~`PAIR_RESOLUTIONS_`~~ | ~~[openlocationcode.py:104](../../src/tools/equipments/openlocationcode.py#L104)~~ — ver C5 |

## Evidência do custo já pago

Três sintomas já versionados, todos consequência direta do padrão:

1. **Três `reset_*()` de produção que só servem aos testes** — `checks.reset_redis_backend()`, `external_tables.reset_state()`, `preflight.reset_gcp_credentials_cache()`. *(Os três saíram: D1, D4 e D6. Restam dois fora deste épico, ver [Fechamento](#fechamento-2026-12-17).)*
2. **Testes manipulando privados de módulo** — `module._async_redis_client = None`, `module._sync_redis_client = None`, `get_bigquery_client.cache_clear()`, e ~30 `monkeypatch.setattr(module, "get_bigquery_client", ...)` distribuídos por 10 arquivos.
3. **Dois `__getattr__` PEP 562** ([src/__init__.py:25](../../src/__init__.py#L25), [core/__init__.py:74](../../src/tools/multi_step_service/core/__init__.py#L74)) escritos para contornar ciclos de import e inicialização ansiosa, cada um com docstring longa explicando o ciclo que desarma.

## Decisões

Sete direções, ordenadas por relação custo/benefício e não por gravidade teórica.

### D1 — `AppContext` com escopo de lifespan (CHATR-147)

**Cobre 8 dos 15 globais da categoria A**: `_redis_backend`, `_token_manager`, `_batch_buffer`, `_flush_thread`, `_sync_redis_client`, `_async_redis_client`, `_inflight_locks`/`_inflight_refs`, `_read_executor`.

Esses oito são todos a mesma coisa: recurso caro que precisa nascer uma vez e morrer no shutdown. Variável de módulo é a forma errada de expressar isso porque atrela o ciclo de vida do recurso ao ciclo de vida do `import`, que ninguém controla — nem para ordenar a criação, nem para garantir a destruição.

```python
@dataclass
class AppContext:
    bq: bigquery.Client
    redis_async: Redis | None
    redis_sync: Redis | None
    read_executor: ThreadPoolExecutor
    token_manager: OAuth2TokenManager
```

**Ganho lateral:** `_shutdown_read_executor()` já existe, mas depende de alguém lembrar de chamá-lo. Num lifespan passa a ser o caminho normal de saída.

> **Corrigido (C1).** A redação original incluía `_stop_batch_flush_thread()` nesta frase e os globais do caminho de escrita na tabela acima. Está errado: o teardown do lifespan não roda em SIGTERM, e o caminho de escrita já tem encerramento determinístico por outro mecanismo. `_batch_buffer`, `_flush_thread`, `_flush_stop_event`, `_write_executor` e os signal handlers **saem do escopo do D1**.

**Entregue (CHATR-147: 147a no #267, 147b no #272).** O `AppContext` ([context.py](../../src/context.py)) guarda `read_executor`, `redis_async`, `redis_sync`, `token_manager`, `redis_backend`, o single-flight (`inflight_locks`/`inflight_refs`) e `started_at`. Os acessores mantiveram nome e assinatura e só trocaram o corpo, e saíram os `global` correspondentes e o `reset_redis_backend()`. O lifespan instala o contexto antes da primeira sondagem e, no `finally`, chama `aclose()`, que fecha o pool de leituras, o Redis async do cache e o backend do health check. O Redis síncrono da DLQ fica aberto de propósito, porque o caminho de escrita sobrevive ao lifespan (C1). No 147b, os testes passaram a injetar recursos pela fixture `app_context` em vez de `monkeypatch` nos acessores. Desvio do texto acima: o contexto não recebe o cliente do BigQuery, que segue em `get_bigquery_client()` com `@lru_cache` (categoria B), e os campos são preguiçosos (`Optional`), criados na primeira chamada.

**Globais surgidos depois do levantamento — entregue (CHATR-498, 147c).** O inventário da categoria A não alcançou o Rock in Rio nem o `background.py`. Dos dois, só o primeiro saiu do escopo de módulo.

- **`RockInRioState`** ([estado.py](../../src/tools/rock_in_rio/estado.py)) reúne o que eram `_config_cache`, `_memoria` e `_lock`/`_lock_loop` de [cache.py](../../src/tools/rock_in_rio/cache.py) e o `_ultimo` do próprio `estado.py`. Mora no `AppContext`, criado na primeira chamada por `AppContext.get_rock_in_rio()` (mesmo padrão de `get_readiness()`), e o contexto novo de um teste ou do lifespan começa vazio. Nenhum `global` sobra nos dois módulos.
- **A trava é uma por event loop**, devolvida por `RockInRioState.lock_do_loop()`. O código antigo guardava uma `asyncio.Lock` e o loop a que ela pertencia, e a recriava quando o loop mudava; um único slot serve a um loop só, e dois loops vivos ao mesmo tempo se atropelariam. Agora é um `dict` de loop para `Lock`, e **não** um `WeakKeyDictionary`: a `Lock` guarda o loop em que disputou a vez (`_loop`), então o valor referenciaria a própria chave e a entrada nunca morreria. A limpeza é explícita, dos loops já fechados, a cada pedido; um `threading.Lock` protege só o `dict`, para o caso de loops em threads distintas. Sem disputa, a `Lock` nem chega a tocar o loop, por isso o teste dos dois loops em sequência faz duas corrotinas disputarem a trava; sem isso ele passaria com uma trava única.
- **A API pública não mudou** (`obter_lineup`, `aquecer_lineup`, `run_refresh_loop`, `resetar_cache`, `registrar_sucesso`/`registrar_falha`/`ultimo_resultado`/`resetar`): só os corpos passaram a resolver o contexto **na chamada**, como em D4/D5, porque `create_app()` roda no import e o lifespan troca o holder depois. O lifespan segue disparando o aquecimento e o laço com a mesma condição de antes (`not IS_LOCAL` e a tool fora de `EXCLUDED_TOOLS`), e o estado que eles gravam é o do contexto dele. `aclose()` não toca no estado: é só dado em memória, sem conexão nem thread a fechar.
- **`_tarefas_vivas` de [background.py](../../src/utils/background.py) permanece** como variável de módulo, pelo mesmo motivo de `_pending_interceptor_tasks` (ver "O que fica como está"). O conjunto existe para segurar referência forte a tasks fire-and-forget, e só cumpre o papel se sobreviver a quem as criou. Pendurado num `AppContext`, trocar o holder (o lifespan, um teste) o soltaria com tasks ainda em voo, e elas voltariam à mercê do GC: a perda silenciosa de escrita de log que o módulo existe para evitar. Ele é mutado, nunca reatribuído, então também não tem `global`.

### D2 — `ContextVar` para escopo de request (CHATR-148)

É o "contexto" que falta. Hoje `user_id` aparece em **22 assinaturas de função** e em 210 linhas, passado à mão camada por camada; e [tracing.py:125](../../src/observability/tracing.py#L125) tem um `_extract_user_id()` que faz *best-effort* fuçando os argumentos da tool porque não tem de onde ler. Um `ContextVar` setado no `ToolCallTracingMiddleware` / `CheckTokenMiddleware` cobre `user_id`, `request_id` e correlação de traces, e apaga os dois problemas.

**Ressalva que precisa ser tratada explicitamente.** `ContextVar` propaga por `await`, mas **não atravessa `loop.run_in_executor()`** sem `contextvars.copy_context()`. Sem tratar essas fronteiras, o contexto some justamente no caminho onde seria mais útil: correlacionar uma query lenta com o usuário que a disparou.

> **Corrigido (C3, C4).** Metade da ressalva já está resolvida: `run_in_executor_with_context()` ([tracing.py:160](../../src/observability/tracing.py#L160)) já faz o `copy_context()`, e as leituras do BigQuery já passam por ele. Falta rotear os sites que ainda usam `loop.run_in_executor` cru — `checks.py:82`, `external_tables.py:124`, `pluscode_service.py:45`, `llms.py:51` e quatro pontos de `bigquery.py`.
>
> Em compensação, dois outros pontos do D2 estavam errados: **não existe middleware sempre-ligado** onde pendurar o `ContextVar` (o de tracing é condicional; `CheckTokenMiddleware` é código morto), e **`user_id` não sai das assinaturas das tools** — é argumento de entrada do cliente MCP, não da autenticação.

**148a, o núcleo — entregue.**

- **`RequestContextMiddleware`** ([request_context.py](../../src/middleware/request_context.py)) seta dois `ContextVar`s por chamada de tool, com `set()` e reset por token no `finally` (inclusive em exceção), e expõe `get_user_id()` (`"unknown"` se ausente, a mesma convenção do tracing e do error interceptor) e `get_request_id()`. O `user_id` vem dos argumentos da tool, pela mesma extração best-effort que o `_extract_user_id()` fazia, que **saiu** do `tracing.py`; o `request_id` é o do FastMCP e, sem sessão MCP (chamada em processo), um UUID gerado. Atenção: o `request_id` do FastMCP é o id JSON-RPC, que o cliente escolhe e só é único **dentro de uma sessão**; serve para casar com a requisição do cliente, não como chave global. Nunca é logado o valor do `user_id`.
- **Sempre anexado, à frente do tracing.** `create_app()` põe o middleware em `mcp_middleware` incondicionalmente, fora do `if (tracing_enabled or metrics_enabled) and not IS_LOCAL`, e antes do `ToolCallTracingMiddleware` (o primeiro da lista é o mais externo), de modo que o span `mcp.tool_call` já nasce vendo o contexto. O span lê `get_user_id()` para `mcp.tool.user_id`; o atributo não mudou. O `CheckTokenMiddleware` já havia sido removido no #257.
- **Executor.** `run_in_executor_with_context()` mudou-se para [src/utils/executor.py](../../src/utils/executor.py), já que agora leva o contexto de request além do OTel, e todos os `loop.run_in_executor` crus de produção passaram por ele: `checks.py` (2), `external_tables.py` (1, em `ExternalTablesProbe.probe`), `pluscode_service.py`, `llms.py` e os quatro pontos da DLQ em `bigquery.py` (só a chamada do executor mudou; o pool de escrita, os signal handlers e o caminho de escrita ficaram como estavam).
- **Execução local (`IS_LOCAL=true`) — resolvida no CHATR-498.** O `FastMCP` de `mcp.server.fastmcp` não tem middleware (o construtor não aceita `middleware=`), então o `create_app()` não passa o `RequestContextMiddleware` e, no 148a, os `ContextVar`s ficavam sem valor em local. O 148b não podia assumir o contexto populado sem resolver isso, e o CHATR-498 resolveu: o miolo do middleware virou o gerenciador `contexto_de_request()`, e `com_contexto_de_request()` embrulha cada tool em `conditional_mcp_tool` **só quando `IS_LOCAL`**, extraindo o `user_id` dos argumentos ligados pela assinatura. O wrapper preserva nome, docstring e assinatura (`functools.wraps`), então o `tools/list` é idêntico ao da tool sem ele (há teste que compara). A diferença para produção é o `request_id`: o SDK local não expõe o id JSON-RPC, então o wrapper gera um UUID por chamada. Em produção o wrapper não entra e nada muda.

**148b, o corte do repasse — entregue (CHATR-498, grupos 1, 2, 3 e 5).** O `user_id` deixou de descer por parâmetro nos caminhos que só o encaminhavam até o error interceptor. As assinaturas das tools não mudam (C4).

- **`InterceptedHTTPClient` (grupo 1).** O `user_id` é opcional (`None`) e, sem ele, o report usa `get_user_id()` **no momento do envio do erro**, nunca na construção: o cliente do `OAuth2TokenManager`, por exemplo, mora no `AppContext` e atravessa requests, e resolver no construtor congelaria o usuário da primeira. `source` passou a ser só por nome (trocar `(user_id, source)` de posição em silêncio seria o pior desfecho de tornar o `user_id` opcional). Saiu o repasse em `memory.py` (2), `cor_alert_tools.py` (2, eram `"unknown"` fixo), `short_url.py`, `iptu_pagamento/api/api_service.py` (3) e `poda_de_arvore/api/api_service.py` (3, eram `"unknown"` fixo).
- **Fixos `"unknown"` (grupo 2).** Os seis sites seguem o contexto: os quatro `InterceptedHTTPClient` (`equipments/utils.py` 2, `gemini_service.py` o de `resolve_urls`, `tools/utils.py`) ficaram sem `user_id`, e os dois `send_api_error` do `gemini_service.py` leem `get_user_id()`. O destino é só o `customer_whatsapp_number` do error interceptor (mascarado nos quatro últimos dígitos), que já recebe o `user_id` real dos reports do `@interceptor`; nenhum desses sites o põe em log ou em span. O efeito é só onde o contexto tem usuário: dentro de `get_user_memory`, `upsert_user_memory`, `report_incident` e `multi_step_service` (as quatro tools com `user_id`), o `internal_request`, a geocodificação do COR e os workflows passam de `"unknown"` para o usuário real. Em `google_search` e `equipments_by_address`, que não recebem `user_id`, o valor continua `"unknown"`.
- **`get_short_url` (grupo 3).** Sem o parâmetro `user_id`; os dois chamadores (`api_service.py` do IPTU e `pix_page_service.py`) deixaram de passá-lo.
- **`@interceptor` (grupo 5).** O padrão é `get_user_id()`, lido no report. A precedência é `extract_user_id` explícito, depois `self.user_id` e o argumento `user_id` nomeado da função decorada (como já era), depois o contexto. Saíram as lambdas equivalentes de `memory.py` (2), `cor_alert_tools.py`, `orchestrator.py` (`execute_workflow`) e `bigquery.py` (`save_cor_alert_in_bq`): as cinco funções só rodam dentro de uma tool call (o app as chama pelas tools; o `save_cor_alert_in_bq` roda na thread de escrita via `run_in_executor_with_context`, que leva o contexto).
- **Efeito colateral.** Todo `@interceptor` sem `extract_user_id` (`search`, `typesense`, `divida_ativa`, `equipments`, `gemini_service`…) passa a reportar o usuário da request, em vez de `"unknown"`, quando roda dentro de uma tool call. O refresh do token (`OAuth2TokenManager._request_token`) é do processo, mas o seu `@interceptor` reporta o usuário da request que o provocou.
- **Mantido de propósito.** `rmi_oauth2.py` (`"system"`) e `rock_in_rio/scraper.py` (`"sistema"`): rótulos de processo, não o usuário da request. No `rmi_oauth2.py` o rótulo saiu no CHATR-495: com um alerta só por falha, ele é o do `@interceptor` de `_request_token`, com o usuário da request. Um teste (`test_user_id_do_contexto_chatr498.py`) falha se um `InterceptedHTTPClient` voltar a receber `user_id` que não seja um desses dois rótulos.

**Fora do 148b, com o motivo.**

- **Grupo 4 — entregue (CHATR-502).** `DividaAtivaAPIService`, `IPTUAPIService`, `IPTUAPIServiceFake` e `IPTUPixPageService` não recebem `user_id` nem guardam `self.user_id`; os workflows (e o `IPTUAPIService`, para o `IPTUPixPageService`) os constroem sem argumento, e o report segue o contexto de request, lido no envio. O atributo era o que o `@interceptor` lê antes do contexto (`args[0].user_id`): nenhum método desses serviços é decorado hoje, mas bastaria decorar um para um serviço construído sem usuário (`"unknown"`) vencer o contexto. O contexto chega aos serviços sem tratamento extra, porque os nós são `async` e o LangGraph os roda em task criada com cópia do contexto (`asyncio.create_task(..., context=)`), sem thread nem executor. Um guard AST em `test_user_id_do_contexto_chatr498.py` e testes de ponta a ponta pelo workflow (`test_api_service_user_id_do_contexto_chatr502.py`) travam o desenho; o `_user_id` do `BaseWorkflow` e o `StateManager` ficam, por serem chave de estado.
- **Onde o `user_id` é dado, não repasse.** `StateManager` (chave de estado), colunas do BigQuery, os `*_background`, `langgraph_workflows.py` e `multi_step_service/tool.py`; a URL do RMI em `memory.py` (`/v1/memory/{user_id}`); e a fronteira das tools em `app.py`. O caminho de escrita do BigQuery não foi tocado.

### D3 — `Settings` validado no lugar das 81 constantes de env (CHATR-149) — **superseded**

> **Corrigido (C6).** Esta decisão foi re-planejada com muito mais profundidade em [CHATR-154](https://iplanrio-pcrj.atlassian.net/browse/CHATR-154), cuja decisão está registrada no próprio card e, conforme as fases são entregues, em [CHATR-154-config-pydantic-settings.md](CHATR-154-config-pydantic-settings.md), com 8 sub-tasks e um destino registrado para cada uma das 89 variáveis do serviço. **CHATR-149 é fechada como superseded** e o épico passa a ter seis sub-tasks. O texto abaixo fica como registro do diagnóstico que originou o CHATR-154.

Mudança de maior impacto e de maior raio. Não é cosmética — resolve três coisas de uma vez:

| Problema atual | Como o `BaseSettings` resolve |
|---|---|
| `env.py` aborta na **primeira** variável faltante, o que obrigou a duplicar 27 nomes em `preflight.REQUIRED_ENV_VARS` | Pydantic reporta todas de uma vez — exatamente o que o preflight foi escrito à mão para fazer |
| `test_required_env_sync.py` faz parse AST de `env.py` só para policiar a duplicação | A duplicação deixa de existir, e o teste junto |
| Coerção espalhada: `int(...)`, `float(...)`, `getenv_bool`, `Path(...)` | Validação de tipo na borda, uma vez |

**Cuidado de ordem de boot:** [`src/main.py`](../../src/main.py) hoje roda `run_startup_preflight()` **antes** de importar `src.app`, justamente porque `env.py` aborta na primeira faltante. Essa ordenação precisa ser repensada junto, não depois.

### D4 — módulos-com-estado viram instâncias (CHATR-150)

Para [state.py](../../src/health/state.py), [external_tables.py](../../src/health/external_tables.py) e [tracing.py](../../src/observability/tracing.py), o estado é pequeno mas a forma é a que mais atrapalha o teste. Viram `ReadinessState`, `ExternalTablesProbe` e um objeto `Tracing` com `.enabled`, guardados no `AppContext` ou no `health_registry`.

**Bug embutido a corrigir de passagem:** `_started_at = time.monotonic()` em [state.py:22](../../src/health/state.py#L22) é avaliado no import, então `uptime_seconds()` mede o tempo desde o *import do módulo*, não desde o start do servidor. A diferença é pequena hoje, mas os imports pesados deste projeto (langgraph, geopandas, pandas, crawl4ai) não são instantâneos — e CHATR-119 já registrou que eles são o motivo do `startupProbe`.

**Entregue.** Três objetos, cada um onde o ciclo de vida dele manda:

- **`ReadinessState`** ([state.py](../../src/health/state.py)) e **`ExternalTablesProbe`** ([external_tables.py](../../src/health/external_tables.py)) moram no `AppContext`, criados na primeira chamada por `get_readiness()` e `get_external_tables_probe()` (mesmo padrão de `get_redis_backend()`, D5). `set_ready`/`is_ready`/`uptime_seconds` continuam como API pública e resolvem o contexto a cada chamada. O check de tabelas externas ganhou a closure `make_external_tables_check()` (e `check_external_tables(probe)` recebe a sonda por parâmetro, como `check_redis(backend)`), e o lifespan dispara `app_context.get_external_tables_probe().run_loop()`. `reset_state()` saiu: nos testes, o `AppContext` novo de cada teste (ou `ExternalTablesProbe()`) já começa vazio.
- **`Tracing`** ([tracing.py](../../src/observability/tracing.py)) **não** foi para o `AppContext`, e é um desvio do texto acima: o `TracerProvider` do OTel é global ao processo e só aceita ser definido uma vez, e `create_app()` o configura no import, antes de o lifespan existir e de trocar o contexto. A instância do processo (`get_tracing()`) acompanha o provider; `setup_tracing()` e `is_tracing_enabled()` viraram wrappers finos dela, e o `ToolCallTracingMiddleware` recebe a instância no construtor em vez de ler a variável de módulo. Os testes constroem `Tracing()` (ou `Tracing(enabled=True)`) próprios.

O bug do uptime foi corrigido: `uptime_seconds()` lê o `started_at` do `AppContext`, e o lifespan cria um contexto novo na entrada, então a medida parte do start efetivo do servidor, não do import. Sem lifespan (`mcp.run()` local, scripts, testes) parte da criação do contexto de processo por `get_app_context()`. Efeito colateral aceito: o contexto do lifespan nasce **não pronto** e só vira pronto no `set_ready(True)` dele (depois da sondagem inicial), em vez de herdar o `True` que o `create_app()` dá no import; como a uvicorn só abre o socket depois do startup do lifespan, nenhuma probe enxerga a diferença.

**Entregue no [CHATR-501](https://iplanrio-pcrj.atlassian.net/browse/CHATR-501).** `src/observability/metrics.py` segue o molde do `Tracing`: a classe `Metrics` tem `.enabled`, `.setup()` idempotente e os cinco instrumentos como atributos de instância, e a instância do processo (`get_metrics()`) fica **fora** do `AppContext`, pelo mesmo motivo (o `MeterProvider` é global e `create_app()` o configura no import, antes do lifespan). `setup_metrics()`, `is_metrics_enabled()`, `record_tool_call()`, `track_active_tool_call()` e `record_dependency_call()` viraram wrappers finos dela. O `ToolCallTracingMiddleware(tracing, metrics)` recebe as duas instâncias no construtor; os pontos de `mcp.dependency.*` (`check_redis` e o ciclo do Rock in Rio) são funções de módulo, sem onde receber a instância, e seguem chamando o wrapper, que a resolve a cada chamada. `reset_for_tests()` e `configure_for_test()` saíram: o teste constrói `Metrics(provider=MeterProvider(metric_readers=[leitor]))`. Nomes, unidades, descrições e atributos das séries não mudaram, e um teste de contrato os trava.

**Entregue no [CHATR-499](https://iplanrio-pcrj.atlassian.net/browse/CHATR-499), para o caminho de escrita do BigQuery.** O `BigQueryWriter` ([bq_writer.py](../../src/utils/bq_writer.py)) é o dono do buffer, da thread de flush, do pool, das métricas e dos handlers de sinal. O insert e a DLQ entram pelo construtor, e o módulo não importa nada de `src`. A instância do processo é `_writer`, em [bigquery.py](../../src/utils/bigquery.py), atribuída uma única vez e obtida por `get_bigquery_writer()`; `enqueue_bigquery_row()`, `flush_bigquery_batch_buffer()` e `get_bigquery_write_metrics()` continuam como API pública e só delegam. Fica **fora** do `AppContext` por causa da C1. Os sinais, o `atexit` e a thread seguem iniciados no import de `bigquery.py`, porque o handler precisa existir antes de a uvicorn capturar os sinais. `reset_bigquery_write_metrics()` saiu: nenhum teste a usava. Por que `_writer` segue como variável de módulo, ver "O que fica como está". O encerramento em cinco etapas (invariante, orçamento e riscos aceitos) é a D22 do [CHATR-103](CHATR-103-batch-e-dlq-do-bigquery.md#d22--o-encerramento-não-perde-linha-aceita).

### D5 — health checks por closure (CHATR-151)

`HealthRegistry.register()` já aceita um callable. Registrar closures que capturam o contexto elimina `_redis_backend` e `reset_redis_backend()` sem tocar na arquitetura do registry:

```python
health_registry.register("redis", lambda: check_redis(ctx.redis_backend))
```

**Entregue.** `check_redis(backend)` recebe o backend por parâmetro, e `make_redis_check()` devolve a closure que o registry e a readiness (`state.py`) chamam sem argumentos. Um desvio do trecho acima, deliberado: a closure **não captura** o `AppContext` no registro, e sim o resolve a cada chamada (`get_app_context().get_redis_backend()`). `create_app()` registra os checks no import, antes de o lifespan instalar o `AppContext` do processo; capturar ali deixaria o check com um contexto que o lifespan nunca fecha. A criação preguiçosa do backend virou método do contexto (`AppContext.get_redis_backend()`), junto do `aclose()` que o fecha. `_get_redis_backend()` saiu de `checks.py`.

### D6 — `@lru_cache` no lugar de `global` para memoização pura (CHATR-152)

`_gcp_credentials_verdict`, `_env_cache` e `_tools_description_cache` são memoização pura: mesma entrada, mesma saída. `@lru_cache` expressa isso melhor, é thread-safe e já traz `.cache_clear()` para os testes. O padrão já existe no repositório em `get_bigquery_client()`; é uniformizar.

**Entregue (#266).** Os nomes abaixo são os atuais. `_env_cache` e `_tools_description_cache` deixaram de existir.

- [preflight.py](../../src/health/preflight.py): `_gcp_credentials_verdict(raw)` com `@lru_cache`, que memoiza por valor da chave. `reset_gcp_credentials_cache()` saiu, e os testes usam `.cache_clear()`.
- [infisical.py](../../src/utils/infisical.py): `_read_dotenv()` com `@lru_cache`. O `.env` ausente não é memoizado, para que um arquivo criado depois ainda seja lido.
- [core/\_\_init\_\_.py](../../src/tools/multi_step_service/core/__init__.py): `_get_workflow_descriptions()` com `@lru_cache`, atrás do mesmo `__getattr__` PEP 562.

### D7 — congelar constantes e desduplicar (CHATR-153)

`tuple`/`frozenset`/`MappingProxyType` para o que é constante. O item que também corrige risco real de bug é `ALLOWED_NEIGHBORHOODS_PONTOS_APOIO`: hoje é o mesmo literal em dois arquivos, e a divergência (quando alguém editar só um) seria silenciosa — a tool e o workflow passariam a aceitar listas de bairros diferentes.

**Entregue em 2026-08-26.** `ALLOWED_NEIGHBORHOODS_PONTOS_APOIO` passou a ter origem única em [equipments_tools.py:17](../../src/tools/equipments_tools.py#L17) (`frozenset`), importada pelo workflow — que já importava três outros símbolos do mesmo módulo, então não houve aresta de import nova. `VALID_ALERT_TYPES`/`VALID_SEVERITIES` viraram `tuple` e não `frozenset` porque a ordem chega ao cidadão via `", ".join(...)` na mensagem de erro. `NEIGHBORHOOD_ALIASES` e `_OPTION_REGISTRY` viraram `MappingProxyType` (congelamento raso: os dicts internos do registry seguem mutáveis). `DEFAULT_ERROR_STATUS_CODES` e `SENSITIVE_KEYS` viraram `frozenset`, com as anotações dos parâmetros que os recebem relaxadas para `AbstractSet`.

Dois desvios do escopo original, ambos deliberados:

- **`PAIR_RESOLUTIONS_` ficou de fora** — ver C5.
- **`DISTRICTS_DATA` e `FEATURES_CONFIG` ficaram de fora.** A fase 7 do CHATR-154 (CHATR-161) dissolve `settings.py` inteiro; congelá-los agora só geraria conflito. `FEATURES_CONFIG`, aliás, é uma das decisões em aberto daquele ADR (tem uso real ou é resíduo do template?).

**Sobras, entregues no #265.** Também ficaram congelados `_MENSAGENS`, `APP_OFICIAL` (a resposta devolve `dict(APP_OFICIAL)`), `FRASE_POR_CONTEXTO`, `_MENSAGEM_POR_MOTIVO`, `MARCADORES_QUERY`, `REQUIRED_ENV_VARS_BY_AUTH_MODE` e `SOURCE_V2` (`MappingProxyType`), além de `KEYCLOAK_TRUSTED_CLIENTS` e `EXCLUDED_TOOLS` (`frozenset`). O `ERROR_SOURCE` do IPTU **segue `dict`**: o encoder do error interceptor serializaria um `MappingProxyType` como a string `"mappingproxy"`, sem erro. Ensinar o interceptor a aceitar `Mapping` e congelar o que sobrou (`ERROR_SOURCE`, `API_STATUS_TRANSITORIOS`/`API_STATUS_ALERTA`, `VERSION_PLACEHOLDER`) ficou para [CHATR-500](https://iplanrio-pcrj.atlassian.net/browse/CHATR-500).

**Entregue no [CHATR-500](https://iplanrio-pcrj.atlassian.net/browse/CHATR-500).** O `_InterceptorJSONEncoder` converte `Mapping` em `dict`, e o `input_body` e o `serialize_source` também aceitam `Mapping`. O `CustomJSONEncoder` compartilhado não mudou, então a DLQ e o BigQuery seguem falhando alto. Viraram `MappingProxyType` os três `ERROR_SOURCE` (IPTU `api_service` e `pix_page_service`, e o da Dívida Ativa, atributo de classe sem uso) e o `VERSION_PLACEHOLDER`. As funções de `tool_versioning.py` devolvem `dict(VERSION_PLACEHOLDER)`, porque o retorno entra na resposta das tools. `API_STATUS_TRANSITORIOS`/`API_STATUS_ALERTA` viraram `frozenset`.

Correção de passagem, na mesma linha do problema que o D7 ataca: `_SENSITIVE_QUERY_RE` era compilado a partir de `'|'.join(SENSITIVE_KEYS)` sobre um `set`, cuja ordem de iteração de strings varia entre processos (hash randomization) — o padrão compilado mudava a cada boot. O resultado da redação é o mesmo, mas o `sorted()` torna o comportamento reproduzível entre um pod e outro.

## O que fica como está

Decisão explícita, para não ser reaberta a cada leitura do código:

**`_pending_interceptor_tasks`** ([error_interceptor.py:447](../../src/utils/error_interceptor.py#L447)) permanece. Um `set` de módulo guardando referência forte a tasks fire-and-forget é o idiom recomendado para o problema conhecido do asyncio — a event loop só guarda referência fraca, e sem isso o GC pode coletar a task no meio da execução. Movê-lo para o `AppContext` é aceitável se o resto for junto, mas não é dívida por si só. O mesmo vale para `_tarefas_vivas` de [background.py](../../src/utils/background.py#L37), o outro conjunto desse tipo (decisão do 147c, em D1).

**`_writer`** ([bigquery.py](../../src/utils/bigquery.py)) permanece como variável de módulo: é a instância do `BigQueryWriter` **do processo**, não de um lifespan. O writer é dono do handler de SIGTERM/SIGINT e do `atexit`, que são do processo, e o encerramento dele não passa pelo lifespan, cujo teardown não roda no SIGTERM (C1). Num `AppContext`, trocar o holder (o lifespan, um teste) largaria o buffer e os lotes em voo com linhas ainda neles: a perda silenciosa que a classe existe para evitar, o mesmo argumento de `_tarefas_vivas`. É o molde de `Tracing` e `Metrics` (D4): atribuída uma vez, no import, nunca reatribuída, sem `global`, e os testes constroem a própria instância de `BigQueryWriter`. O handler tem de existir antes de a uvicorn capturar os sinais, por isso a criação e o `start()` ficam no import de `bigquery.py`.

**`_redacao_instalada`** ([log.py](../../src/utils/log.py)) permanece. É a idempotência da barreira de redação de PII sobre o `logger` do loguru, que é global ao processo. A flag precisa ter o mesmo escopo do objeto que protege. Num `AppContext`, cada contexto novo (o do lifespan, o de um teste) acharia a barreira "não instalada" e daria `logger.remove()` nos sinks de pé.

**`_google_adc_verdict`** ([preflight.py](../../src/health/preflight.py)) permanece, por ora. Memoiza para toda a vida do processo a descoberta de credencial do `google.auth.default()`, que pode ir ao metadata server. É o mesmo caso do D6, mas sem argumento: um `@lru_cache` numa função sem parâmetro esconderia o estado sem eliminá-lo, e o retorno antecipado fora do modo ADC não pode ser memoizado. Se o preflight for mexido, vira `@lru_cache` com o modo como argumento.

**`mcp = create_app()`** ([app.py:675](../../src/app.py#L675)) permanece como símbolo global: `uvicorn`/`fastmcp` precisam de algo importável. CHATR-105 já havia registrado isso como follow-up. O que dá para melhorar não é o símbolo, são os efeitos colaterais dentro do factory — `setup_tracing()` e `set_ready(True)` acontecendo em tempo de import é o que obriga `test_main.py` a stubar o módulo inteiro.

## Ordem de execução

| # | Card | Entrega | Depende de |
|---|---|---|---|
| 1 | CHATR-153 (D7) | Constantes congeladas e desduplicadas | — |
| 2 | CHATR-152 (D6) | `@lru_cache` nas memoizações puras | — |
| 3 | CHATR-147 (D1) | `AppContext` + holder + lifespan | — |
| 4 | CHATR-151 (D5) | Health checks por closure | 3 |
| 5 | CHATR-150 (D4) | Módulos-com-estado viram instâncias | 3 |
| 6 | CHATR-148 (D2) | `ContextVar` de request | 3 |
| — | CHATR-149 (D3) | Superseded → [CHATR-154](https://iplanrio-pcrj.atlassian.net/browse/CHATR-154) | — |
| 7 | CHATR-498 | 147c (globais novos), wrapper `IS_LOCAL` e 148b (corte do repasse de `user_id`) | 3, 6 |

Cada PR deixa a suíte verde por si só. 1 e 2 podem sair em paralelo; 4, 5 e 6 também, depois do 3.

---

## Como o `AppContext` chega aos call sites

Decisão que este ADR tinha deixado em aberto, fechada em 2026-08-26.

O contexto é alcançado por um **holder único** (`src/context.py`) preenchido pelo lifespan. Os acessores que já existem — `_get_read_executor()`, `_get_redis_backend()`, … — mantêm nome e assinatura e passam a ler dele; muda só o corpo.

O holder é uma variável de módulo **com dono**, não um `ContextVar`: o escopo é o processo inteiro, e `ContextVar.set()` dentro de um `@asynccontextmanager` tem propagação sutil demais para o ganho. A troca é oito globais sem ciclo de vida por **um** com ciclo de vida explícito, criado num ponto e destruído noutro — e com ponto de substituição único nos testes.

`get_app_context()` constrói um contexto de processo se ninguém setou. Não é preguiça: `mcp.run()` local, testes e uso embarcado não entram no lifespan, e é o mesmo motivo do `set_ready(True)` de [app.py:698](../../src/app.py#L698).

O caminho canônico do FastMCP (`ctx.request_context.lifespan_context`) fica **aberto** — o lifespan devolve `{"app": ctx}` — mas não é o mecanismo de acesso: exigiria mudar ~20 assinaturas de tool e propagar contexto por todas as 3.075 linhas de `bigquery.py`.

---

## Correções (2026-08-26)

Cinco pontos do levantamento original não sobreviveram ao contato com o código na hora de planejar a execução.

### C1 — mover o flush do BigQuery para o lifespan seria uma regressão

O D1 justificava-se dizendo que `_stop_batch_flush_thread()` "passa a ser o caminho normal de saída" num lifespan. Não passa: [app.py:265-277](../../src/app.py#L265-L277) documenta que **o teardown do lifespan NÃO roda em SIGTERM** — a uvicorn restaura o handler original e faz `signal.raise_signal()` ao sair de `serve()`, matando o processo antes do desenrolar. Por isso o `BigQueryWriter` instala o **próprio** handler (`install_signal_handlers()` em [bq_writer.py](../../src/utils/bq_writer.py), chamado no import de `bigquery.py`), deliberadamente, para ser o "handler anterior" que a uvicorn re-levanta.

Todo o caminho de escrita do BigQuery sai do escopo do D1. Já tem encerramento determinístico, por um caminho que o lifespan não alcança. O redesenho tem card próprio: [CHATR-499](https://iplanrio-pcrj.atlassian.net/browse/CHATR-499).

**Reconfirmado em 2026-12-17 com o fastmcp 3.4.11.** [test_bq_sigterm.py](../../src/tests/unit/utils/test_bq_sigterm.py) sobe um servidor de verdade, envia SIGTERM e confere as duas metades: o teardown do lifespan não roda, e a linha que estava no buffer chega ao BigQuery. Se uma versão futura mudar isso, o teste acusa. O que o handler faz depois (invariante, cinco etapas e orçamento) está na D22 do [CHATR-103](CHATR-103-batch-e-dlq-do-bigquery.md#d22--o-encerramento-não-perde-linha-aceita).

### C2 — o inventário da categoria A está incompleto e com linhas defasadas

`bigquery.py` cresceu desde 2026-08-21 e **todas** as linhas citadas para esse arquivo estão erradas (`_read_executor` está em 1675, não 1013; `_sync_redis_client` em 428, não 120; `_async_redis_client` em 1352, não 690; `_inflight_locks` em 1507, não 845). Faltam ainda no inventário:

| Variável | Local |
|---|---|
| `_write_executor` + lock | [bigquery.py:179-180](../../src/utils/bigquery.py#L179-L180) |
| `_previous_signal_handlers`, `_signal_handlers_installed` | [bigquery.py:369-370](../../src/utils/bigquery.py#L369-L370) |
| `_write_metrics` + `_metrics_lock` | [bigquery.py:97-98](../../src/utils/bigquery.py#L97-L98) |

O último traz uma **quarta** função `reset_*()` de produção que só serve aos testes — `reset_bigquery_write_metrics()` ([bigquery.py:157](../../src/utils/bigquery.py#L157)) — que o "Evidência do custo já pago" acima não contabilizou.

### C3 — o D2 não tem middleware onde pendurar o `ContextVar`

O ADR mandava setar o contexto no `ToolCallTracingMiddleware` / `CheckTokenMiddleware`. Nenhum dos dois serve: o de tracing só é registrado se `setup_tracing()` retornar True **e** `not IS_LOCAL` ([app.py:134](../../src/app.py#L134)); e `CheckTokenMiddleware` é **código morto** — definido em [check_token.py:7](../../src/middleware/check_token.py#L7) e não referenciado fora dos testes (`app.py` usa `HybridTokenVerifier` como `auth` provider, não como middleware). O D2 precisa de um middleware novo, incondicional.

### C4 — `user_id` não sai das assinaturas das tools

O critério "`user_id` deixa de ser parâmetro obrigatório nas assinaturas" não é atingível: `user_id` é **argumento de entrada da tool**, vindo do cliente MCP (`store_user_feedback(user_id: str, feedback: str)`), não da autenticação. O que o `ContextVar` elimina é o repasse manual **abaixo** da fronteira da tool, e o `_extract_user_id()` de best-effort do tracing.

### C5 — `PAIR_RESOLUTIONS_` não deve ser tocado

[openlocationcode.py](../../src/tools/equipments/openlocationcode.py) é a implementação de referência do Google (Apache-2.0) vendorizada. Congelar `PAIR_RESOLUTIONS_` diverge do upstream e complica qualquer atualização futura, em troca de nada. Sai da lista do D7.

### C6 — D3 vira CHATR-154

Ver a nota na própria seção D3.

---

## Fechamento (2026-12-17)

Todas as decisões estão entregues: D1 (#267, #272, #274), D2 (#270, #271, #273), D4 (#269), D5 (#268), D6 (#266) e D7 (#165, #265). A D3 foi para o CHATR-154. Um `git grep -nP "^\s*global "` em `src/` (fora dos testes) mostra o que sobrou, cada item com dono:

| O que sobra | Onde | Destino |
|---|---|---|
| `_app_context` | [context.py](../../src/context.py) | O próprio holder ("Como o `AppContext` chega aos call sites") |
| ~~Caminho de escrita do BigQuery (`_write_executor`, `_flush_thread`, signal handlers) e `reset_bigquery_write_metrics()`~~ | [bq_writer.py](../../src/utils/bq_writer.py) | Entregue no [CHATR-499](https://iplanrio-pcrj.atlassian.net/browse/CHATR-499) (D4, C1): #279 (teto do insert), #280 (`BigQueryWriter`) e o PR do encerramento sem perda (D22 do CHATR-103) |
| ~~`_metrics_enabled`, `_setup_attempted`, instrumentos e `reset_for_tests()`~~ | [metrics.py](../../src/observability/metrics.py) | Entregue no [CHATR-501](https://iplanrio-pcrj.atlassian.net/browse/CHATR-501) (D4) |
| ~~`ERROR_SOURCE`, `API_STATUS_*`, `VERSION_PLACEHOLDER`~~ | IPTU, `tool_versioning.py` | Entregue no [CHATR-500](https://iplanrio-pcrj.atlassian.net/browse/CHATR-500) (D7) |
| `_redacao_instalada`, `_google_adc_verdict` | `log.py`, `preflight.py` | Aceitos, ver "O que fica como está" |
| ~~Grupo 4 do 148b (`self.user_id` dos `api_service`)~~ | workflows | Entregue no [CHATR-502](https://iplanrio-pcrj.atlassian.net/browse/CHATR-502) (D2) |
