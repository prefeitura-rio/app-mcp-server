"""Checks de dependência em runtime, reportados por `/health/detail`.

Nenhum deles gateia tráfego — ver `src/health/state.py` para o porquê.
Cobrem só as dependências que a maioria das tools compartilha: as APIs
específicas de um workflow (Dívida Ativa, IPTU, SGRC, Maps, Gemini, ...) ficam
de fora de propósito, porque sondar uma dúzia de APIs a cada probe custa mais
do que informa — a falha delas já aparece no error interceptor e no OTel.

`src.config.env` é importado dentro das funções, e não no topo: mantém o
módulo importável em testes unitários sem exigir o ambiente completo, e segue
o padrão já usado em `src/utils/bigquery.py`.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from src.context import get_app_context
from src.health import preflight
from src.health.models import CheckStatus, HealthCheckError
from src.health.registry import HealthRegistry, health_registry
from src.observability import metrics
from src.utils.executor import run_in_executor_with_context
from src.utils.log import logger

if TYPE_CHECKING:  # pragma: no cover - só para anotações
    from src.health.external_tables import ExternalTablesProbe


async def check_redis(backend: Any) -> CheckStatus:
    """`PING` no Redis, reusando o `health_check()` do backend de workflows.

    Recebe o backend por parâmetro (CHATR-151): quem o obtém é a closure de
    `make_redis_check`, no momento da chamada.

    Em produção o `StateManager` roda em `StateMode.REDIS` sem fallback para
    JSON, então Redis fora do ar quebra a tool `multi_step_service` inteira —
    e apenas ela.

    Chamado tanto por `/health/detail` (via `health_registry`) quanto por
    `/health/ready` (via `src/health/state.py::evaluate_readiness`), sempre pela
    closure de `make_redis_check`, então a métrica de dependência gravada aqui
    (`mcp.dependency.*`, ver `src/observability/metrics.py`) cobre os dois
    caminhos sem duplicação.
    Também é registrada como falha quando a chamada é cancelada por
    `asyncio.wait_for` (timeout do chamador): `BaseException` inclui
    `asyncio.CancelledError`, que não herda de `Exception`.
    """
    started = time.monotonic()
    try:
        healthy = await backend.health_check()
    except BaseException:
        metrics.record_dependency_call(
            "redis", success=False, duration_s=time.monotonic() - started
        )
        raise

    duration_s = time.monotonic() - started
    if healthy:
        metrics.record_dependency_call("redis", success=True, duration_s=duration_s)
        return CheckStatus.UP

    metrics.record_dependency_call("redis", success=False, duration_s=duration_s)
    raise HealthCheckError("ping sem resposta")


def make_redis_check():
    """Cria o check de Redis, que obtém o backend do `AppContext` ao ser chamado.

    O contexto é resolvido a cada chamada, e não capturado aqui: `create_app()`
    roda no import e registra os checks antes de o lifespan instalar o
    `AppContext` do processo (`set_app_context`). Capturar o contexto no
    registro deixaria o check com um contexto que o lifespan nunca fecha.
    Também por isso nada aqui lê `env` nem cria cliente no import.

    O backend é criado uma única vez por contexto (`AppContext.get_redis_backend`)
    e reaproveitado pelos probes seguintes: recriá-lo a cada um vazaria
    conexões do pool.
    """

    async def check_redis_do_contexto() -> CheckStatus:
        return await check_redis(get_app_context().get_redis_backend())

    return check_redis_do_contexto


async def check_bigquery() -> CheckStatus:
    """Valida credencial e alcance da API do BigQuery com um `dry_run`.

    `dry_run` faz o planejamento da query no servidor e volta sem executar
    nada: custo zero, sem consumo de quota de slots, mas exercitando o mesmo
    caminho de autenticação das queries reais.
    """
    from google.cloud import bigquery

    from src.utils.bigquery import get_bigquery_client

    def _probe() -> None:
        client = get_bigquery_client()
        client.query(
            "SELECT 1",
            job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False),
        )

    # O cliente do BigQuery é síncrono; vai para o executor para não bloquear
    # o event loop. Um `wait_for` que estoure cancela a espera, não a thread —
    # aceitável, já que o próprio cliente tem timeout interno.
    loop = asyncio.get_running_loop()
    await run_in_executor_with_context(loop, None, _probe)
    return CheckStatus.UP


#: Abaixo do `timeout_s` de `keycloak_jwks` em `register_default_checks`.
JWKS_PROBE_TIMEOUT_S = 1.5


async def check_keycloak_jwks() -> CheckStatus:
    """Confirma que o JWKS do Keycloak está acessível.

    Inacessível ⇒ só a autenticação via JWT para; o `HybridTokenVerifier` cai
    para os tokens estáticos de `VALID_TOKENS`.
    """
    from src.config import env
    from src.middleware.keycloak_verifier import parse_keycloak_realms

    try:
        realms = parse_keycloak_realms(env.KEYCLOAK_ISSUER, env.KEYCLOAK_JWKS_URI)
    except ValueError as exc:
        # Com a configuração inválida o JWT fica desligado para todos os realms
        # (`src/app.py`): é um 401 para todo cliente OAuth, então aparece como
        # DOWN, não como SKIPPED. A mensagem só cita contagens.
        raise HealthCheckError(f"configuração inválida: {exc}") from None
    if not realms:
        return CheckStatus.SKIPPED

    # httpx puro em vez do `InterceptedHTTPClient`: um probe que falha a cada
    # 30s não deve inundar o error interceptor.
    import httpx

    # Um JWKS por realm (CHATR-497), em paralelo. O timeout do httpx fica
    # abaixo dos 2s do check no registro: assim um realm pendurado vira falha
    # com o host, em vez de o `wait_for` do registro cortar tudo como timeout.
    async with httpx.AsyncClient(timeout=JWKS_PROBE_TIMEOUT_S) as client:
        respostas = await asyncio.gather(
            *(client.get(realm.jwks_uri) for realm in realms),
            return_exceptions=True,
        )

    falhas = []
    for realm, resposta in zip(realms, respostas):
        host = urlsplit(realm.jwks_uri).netloc
        if isinstance(resposta, Exception):
            falhas.append(f"{host}: {type(resposta).__name__}")
        elif resposta.status_code != 200:
            falhas.append(f"{host}: HTTP {resposta.status_code}")
    if falhas:
        raise HealthCheckError("jwks indisponível (" + "; ".join(falhas) + ")")
    return CheckStatus.UP


async def check_gcp_credentials() -> CheckStatus:
    """Revalida a service account localmente (sem rede)."""
    if preflight.check_gcp_credentials():
        raise HealthCheckError("service account inválida")
    return CheckStatus.UP


async def check_gcp_adc() -> CheckStatus:
    """Reporta se `google.auth.default()` encontrou credencial (modo `adc`).

    Substitui `check_gcp_credentials` com `GOOGLE_AUTH_MODE=adc`; o nome do
    check no `/health/detail` é o que diz em que modo o pod está. O veredito
    vem memoizado do preflight; o executor só cobre o caso de ainda não haver
    um, já que a descoberta pode ir ao metadata server.
    """
    loop = asyncio.get_running_loop()
    if await run_in_executor_with_context(loop, None, preflight.check_google_adc):
        raise HealthCheckError("credenciais ADC não encontradas")
    return CheckStatus.UP


async def check_data_files() -> CheckStatus:
    """Confirma que os arquivos geográficos seguem presentes e legíveis."""
    errors = preflight.check_data_files()
    if errors:
        raise HealthCheckError(f"{len(errors)} arquivo(s) de dados indisponível(is)")
    return CheckStatus.UP


async def check_external_tables(probe: ExternalTablesProbe) -> CheckStatus:
    """Reporta o veredito da sonda de tabelas externas — sem sondar aqui.

    Recebe a sonda por parâmetro (CHATR-150, como `check_redis` com o backend):
    quem a obtém é a closure de `make_external_tables_check`, no momento da
    chamada.

    A sondagem roda num laço de background (`src/health/external_tables.py`)
    porque exige query real (o `dry_run` de `check_bigquery` não detecta
    "Spreadsheet not found") e custa ~2s, acima do que a rodada de
    `/health/detail` comporta.
    """
    results = probe.last_result()
    if results is None:
        return CheckStatus.SKIPPED  # sonda ainda não completou o primeiro ciclo

    failed = [table for table, error in results.items() if error is not None]
    if failed:
        # Só o nome curto da tabela: o texto do BigQuery embute o ID da
        # planilha, que não é para os clientes do `/health/detail` (rota que
        # exige token desde o CHATR-311).
        names = ", ".join(table.rsplit(".", 1)[-1] for table in sorted(failed))
        raise HealthCheckError(f"tabela(s) externa(s) indisponível(is): {names}")
    return CheckStatus.UP


def make_external_tables_check():
    """Cria o check de tabelas externas, que obtém a sonda do `AppContext` na chamada.

    Mesmo desenho e mesma razão de `make_redis_check`: `create_app()` registra
    os checks no import, antes de o lifespan instalar o contexto do processo, e
    o laço que alimenta a sonda é o do contexto do lifespan. Resolver o
    contexto na chamada garante que o check lê o veredito desse laço.
    """

    async def check_external_tables_do_contexto() -> CheckStatus:
        return await check_external_tables(
            get_app_context().get_external_tables_probe()
        )

    return check_external_tables_do_contexto


async def check_bigquery_dlq() -> CheckStatus:
    """Reporta se há escrita parada na dead-letter queue do BigQuery.

    Até existir este check, a DLQ só aparecia numa linha de log no instante da
    falha — que ninguém revisita. Sem visibilidade, "o payload está guardado"
    não se distingue na prática de "o payload se perdeu": o dado fica lá e
    ninguém reprocessa.

    Degradado, e não `critical`, de propósito. Item na DLQ significa escrita de
    log/alerta atrasada, não servidor incapaz de atender: derrubar o pod por
    causa disso trocaria perda de log por indisponibilidade da aplicação
    inteira. O worker de drain (`drain_bigquery_dlq_loop`) tende a zerar isto
    sozinho assim que o BigQuery volta; o que este check pega é justamente o
    caso em que ele não zera.

    Item em poison degrada a partir do primeiro, e isso é deliberado — mas só
    passou a ser defensável depois que o poison ganhou saída operacional. Antes,
    "degradado" significava esperar o TTL de sete dias, e um único payload
    malformado mascarava toda outra degradação no agregado por uma semana; um
    check permanentemente vermelho é um check que ninguém lê. Agora significa
    "rode `python -m src.utils.bq_dlq_replay --poison`", e some quando alguém
    reprocessa ou descarta. A mensagem carrega tabela e prazo justamente para
    que a ação seja possível sem investigação prévia.
    """
    from src.utils.bigquery import formatar_duracao, get_dlq_depth_async

    profundidade = await get_dlq_depth_async()

    if profundidade["poison"]:
        tabelas = ", ".join(profundidade.get("poison_tabelas") or []) or "?"
        prazo = formatar_duracao(profundidade.get("poison_expira_em_s"))
        raise HealthCheckError(
            f"{profundidade['poison']} item(ns) recusado(s) definitivamente pelo "
            f"BigQuery aguardam ação em {tabelas} (o mais próximo expira em "
            f"{prazo}); use `bq_dlq_replay --poison` para inspecionar, "
            f"`--requeue-poison` após corrigir a causa ou `--purge-poison` para "
            f"descartar. {profundidade['total']} na DLQ ao todo"
        )
    if profundidade["total"]:
        raise HealthCheckError(
            f"{profundidade['total']} item(ns) aguardando reprocessamento na DLQ"
        )
    return CheckStatus.UP


async def check_rock_in_rio_lineup() -> CheckStatus:
    """Reporta se a última ida ao site do Rock in Rio deu certo — sem ir lá.

    Segue `check_external_tables`: quem sonda é o laço de atualização que já
    roda em background (`src/tools/rock_in_rio/cache.py`), e este check só lê o
    veredito. Baixar as sete páginas aqui não caberia no orçamento de 1s da
    rodada, e sondar de novo duplicaria a carga sobre um site de terceiro.

    Isso também é o que concilia o check com a regra do docstring deste módulo:
    ele não acrescenta sondagem nenhuma por probe, só publica um resultado que
    já existia e não era visível.

    Reporta a **fonte**, não o cache: um ciclo falho vira `DOWN` na hora, mesmo
    com o cidadão ainda sendo atendido pelo cache dentro do teto de 60 min. A
    janela em que o cache ainda cobre é justamente a janela em que dá para
    consertar antes de alguém sentir — avisar só no fim dela desperdiçaria a
    única folga que o desenho oferece.
    """
    from src.tools.rock_in_rio import estado

    resultado = estado.ultimo_resultado()
    if resultado is None:
        # Ainda não houve ciclo: pod recém-subido, ou laço desligado. Não é
        # falha — e `SKIPPED` não degrada o agregado.
        return CheckStatus.SKIPPED

    if resultado.sucesso:
        return CheckStatus.UP

    if resultado.falha == estado.FALHA_FORMATO:
        raise HealthCheckError(
            "o site mudou de estrutura e o parser não reconhece mais a página "
            f"({resultado.detalhe}); exige correção de código"
        )

    raise HealthCheckError(f"fonte do line-up inacessível ({resultado.detalhe})")


def make_tool_registry_check(mcp: Any):
    """Cria o check que confirma haver tools registradas.

    Pega o caso em que `EXCLUDED_TOOLS` é configurado errado e esvazia o
    servidor: ele sobe, responde 200 em tudo, e não expõe nenhuma tool.
    """

    async def check_tool_registry() -> CheckStatus:
        if hasattr(mcp, "get_tools"):  # fastmcp
            tools = await mcp.get_tools()
        else:  # mcp.server.fastmcp, usado quando IS_LOCAL
            tools = await mcp.list_tools()

        if not tools:
            raise HealthCheckError("nenhuma tool registrada")
        return CheckStatus.UP

    return check_tool_registry


def register_default_checks(
    mcp: Any, registry: HealthRegistry = health_registry
) -> None:
    """Registra os checks conforme o ambiente."""
    from src.config import env

    # Um check ou outro conforme `GOOGLE_AUTH_MODE` (INFRAVPIA-927): o nome que
    # aparece no `/health/detail` é o modo de autenticação do pod.
    if getattr(env, "GOOGLE_AUTH_MODE", "key") == "adc":
        registry.register("gcp_adc", check_gcp_adc, timeout_s=1.0)
    else:
        registry.register("gcp_credentials", check_gcp_credentials, timeout_s=1.0)
    registry.register("data_files", check_data_files, timeout_s=1.0)
    registry.register("tool_registry", make_tool_registry_check(mcp), timeout_s=1.0)

    if not env.IS_LOCAL:
        # Redis só é usado como backend de estado fora do ambiente local
        # (ver src/tools/langgraph_workflows.py).
        registry.register("redis", make_redis_check(), timeout_s=2.0, critical=True)
        registry.register("bigquery", check_bigquery, timeout_s=2.0, critical=True)
        registry.register("keycloak_jwks", check_keycloak_jwks, timeout_s=2.0)
        # Lê o veredito da sonda de background; não faz I/O, daí o timeout
        # curto. Não é `critical`: a queda afeta só `equipments_instructions`,
        # que degrada graciosamente.
        registry.register(
            "external_tables", make_external_tables_check(), timeout_s=1.0
        )
        # Consulta o Redis síncrono numa thread do pool de escrita, daí o
        # timeout maior que o dos checks que só leem estado em memória.
        registry.register("bigquery_dlq", check_bigquery_dlq, timeout_s=3.0)
        # A guarda espelha a de `src/app.py`, que só liga o laço de atualização
        # se a tool estiver no catálogo. Sem ela, excluir a tool desligaria o
        # laço e deixaria este check `DOWN` para sempre, por ninguém.
        # `getattr` com padrão, e não `env.EXCLUDED_TOOLS` direto, pelo mesmo
        # motivo que `src/app.py` usa a forma em `BIGQUERY_DLQ_DRAIN_ENABLED`:
        # os stubs de `env` dos testes são mínimos de propósito, e exigir mais
        # um atributo deles acoplaria este registro a testes que não têm nada a
        # ver com o line-up.
        if "rock_in_rio_lineup" not in getattr(env, "EXCLUDED_TOOLS", ()):
            registry.register(
                "rock_in_rio_lineup", check_rock_in_rio_lineup, timeout_s=1.0
            )

    logger.info(f"Health checks registrados: {', '.join(registry.names)}")
