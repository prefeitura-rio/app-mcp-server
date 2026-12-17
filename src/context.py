"""Contexto de aplicação: recursos compartilhados com ciclo de vida explícito.

Clientes e pools caros (Redis, executor de leitura do BigQuery, gerenciador de
token OAuth2, estado do single-flight) precisam nascer uma vez por processo e
morrer no shutdown. Variável de módulo com `global` expressa isso mal, porque
atrela o ciclo de vida do recurso ao do `import`, que ninguém controla — nem
para ordenar a criação, nem para garantir a destruição (CHATR-147, decisão D1
de `docs/decisions/CHATR-146-estado-global.md`).

Como o contexto chega aos call sites
------------------------------------
Um **holder único** (`_app_context`, neste módulo) guarda o `AppContext` do
processo. O lifespan do servidor o preenche na entrada (`set_app_context`) e o
fecha na saída (`AppContext.aclose`). Os acessores que já existiam
(`_get_read_executor()`, `get_async_redis_client()`, ...) mantêm nome e
assinatura e passam a ler dele; só o corpo mudou. A exceção é o backend Redis
do health check: o acessor virou método do próprio contexto
(`AppContext.get_redis_backend()`), e o check o obtém no momento da chamada,
por closure (CHATR-151, decisão D5). O mesmo vale para o estado de prontidão
(`get_readiness()`) e para a sonda das tabelas externas
(`get_external_tables_probe()`), que antes eram variáveis de módulo
(CHATR-150, decisão D4). O estado do line-up do Rock in Rio (cache de processo,
veredito do último ciclo, configuração resolvida e a trava da carga fria, uma
por event loop) é o `RockInRioState` de `AppContext.get_rock_in_rio()`
(CHATR-498, 147c).

O que fica de fora do contexto de propósito é o `Tracing`
(`src/observability/tracing.py`): o `TracerProvider` do OTel é global ao
processo e `create_app()` o configura no import, antes de o lifespan trocar o
contexto — a instância dele acompanha o provider, não o lifespan.

O holder é uma variável de módulo **com dono**, não um `ContextVar`: o escopo é
o processo inteiro, e `ContextVar.set()` dentro de um `@asynccontextmanager`
tem propagação sutil demais para o ganho.

`get_app_context()` constrói um contexto de processo se ninguém preencheu o
holder. Não é preguiça: `mcp.run()` local, scripts, testes e uso embarcado não
entram no lifespan, e `create_app()` roda no import — nada aqui faz I/O, então
um `AppContext()` vazio é barato e seguro de criar a qualquer momento. Os
recursos em si continuam sendo criados sob demanda, pelos acessores, na
primeira vez que alguém os pede.

O que NÃO mora aqui
-------------------
O caminho de escrita do BigQuery (buffer de lote, thread de flush, executor de
escrita, handlers de SIGTERM/SIGINT e métricas de escrita) fica de fora de
propósito: o dono dele é o `BigQueryWriter` (`src/utils/bq_writer.py`,
CHATR-499). O teardown do lifespan **não roda em SIGTERM** (ver o comentário em
`src/app.py`): a uvicorn restaura o handler original e re-levanta o sinal ao
sair de `serve()`. O `BigQueryWriter` tem encerramento próprio justamente por
isso — mover esse bloco para cá trocaria um encerramento que funciona por um
que não roda (CHATR-146, C1).

No topo, este módulo só importa a biblioteca padrão e o `loguru`: é importado
por `checks.py`, `rmi_oauth2.py` e `bigquery.py`, e qualquer dependência de
`src` a mais viraria ciclo. `get_redis_backend()` importa `env` e `RedisBackend`
dentro do corpo, na primeira chamada, justamente por isso — e
`get_readiness()`/`get_external_tables_probe()` fazem o mesmo com
`ReadinessState` e `ExternalTablesProbe` (`src/health/state.py` importa este
módulo); `get_rock_in_rio()`, com `RockInRioState`
(`src/tools/rock_in_rio/estado.py` também importa este módulo).
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from loguru import logger

if TYPE_CHECKING:  # pragma: no cover - só para anotações
    from redis import Redis
    from redis.asyncio import Redis as AsyncRedis

    from src.health.external_tables import ExternalTablesProbe
    from src.health.state import ReadinessState
    from src.tools.rock_in_rio.estado import RockInRioState
    from src.utils.rmi_oauth2 import OAuth2TokenManager


@dataclass
class AppContext:
    """Recursos compartilhados do processo, de leitura e de uso geral.

    Todo campo de recurso começa em `None` e é preenchido pelo acessor que o
    usa, na primeira chamada. `None` significa "ainda não criado" ou, para os
    clientes Redis, "indisponível" (sem `REDIS_URL` ou falha ao construir) — o
    acessor tenta de novo na chamada seguinte, como sempre fez.
    """

    #: `time.monotonic()` da criação do contexto: o ponto de partida do uptime
    #: (`src.health.state.uptime_seconds`). O lifespan cria um contexto novo na
    #: entrada, então, com lifespan, é o start efetivo do servidor; sem ele
    #: (`mcp.run()` local, testes), é o momento em que o contexto de processo
    #: foi criado por `get_app_context()`.
    started_at: float = field(default_factory=time.monotonic)

    #: Pool de threads das leituras do BigQuery (`_get_read_executor`).
    read_executor: Optional[ThreadPoolExecutor] = None

    #: Cliente Redis async do cache de queries (`get_async_redis_client`).
    redis_async: Optional[AsyncRedis] = None

    #: Cliente Redis síncrono da DLQ do BigQuery (`_get_sync_redis_client`).
    #: Serve ao caminho de escrita, que sobrevive ao lifespan: por isso
    #: `aclose()` não o fecha (ver lá).
    redis_sync: Optional[Redis] = None

    #: Gerenciador do token OAuth2 da API RMI (`get_rmi_access_token`).
    token_manager: Optional[OAuth2TokenManager] = None

    #: `RedisBackend` do health check (`get_redis_backend`).
    redis_backend: Optional[Any] = None

    #: Flag de prontidão do processo, lida por `/health/ready`
    #: (`get_readiness`).
    readiness: Optional[ReadinessState] = None

    #: Sonda das tabelas externas e o veredito da última rodada
    #: (`get_external_tables_probe`).
    external_tables_probe: Optional[ExternalTablesProbe] = None

    #: Estado do line-up do Rock in Rio: cache de processo, veredito do último
    #: ciclo, configuração resolvida e trava por event loop
    #: (`get_rock_in_rio`). Não guarda recurso a fechar: `aclose()` não o toca.
    rock_in_rio: Optional[RockInRioState] = None

    #: Single-flight do cache BigQuery: um `asyncio.Lock` por chave, e a
    #: contagem de quem o disputa. Os dois andam juntos — ver `_single_flight`.
    inflight_locks: dict = field(default_factory=dict)
    inflight_refs: dict = field(default_factory=dict)

    #: Serializa a criação preguiçosa dos recursos acessados de threads
    #: (`redis_sync` e `read_executor`). Os demais são criados no event loop.
    lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def get_redis_backend(self) -> Any:
        """Backend Redis dedicado ao health check, criado uma única vez.

        O cliente mantém um pool de conexões, e recriá-lo a cada probe vazaria
        conexões. Por isso mora aqui, e não numa variável de módulo: o
        lifespan o fecha em `aclose()`, e um contexto novo (um teste, um
        `set_app_context`) começa sem ele.

        Chamado só do event loop (o check e a readiness são `async`), então
        dispensa o `lock` — não há `await` entre ler e preencher o campo.
        """
        if self.redis_backend is None:
            from src.config import env
            from src.tools.multi_step_service.core.state import RedisBackend

            self.redis_backend = RedisBackend(
                redis_url=env.REDIS_URL, ttl_seconds=env.REDIS_TTL_SECONDS
            )
        return self.redis_backend

    def get_readiness(self) -> ReadinessState:
        """Estado de prontidão deste contexto, criado na primeira chamada.

        Começa **não pronto**: quem diz que o startup terminou é o lifespan
        (`set_ready(True)`). Um contexto novo — o do lifespan, o de um teste —
        nasce limpo, sem herdar a prontidão do anterior.

        Pode ser chamado de threads diferentes (o `create_app()` do import, o
        event loop), então a criação é serializada pelo `lock`: duas instâncias
        perderiam o `set_ready(True)` dada à primeira.
        """
        with self.lock:
            if self.readiness is None:
                from src.health.state import ReadinessState

                self.readiness = ReadinessState()
            return self.readiness

    def get_external_tables_probe(self) -> ExternalTablesProbe:
        """Sonda das tabelas externas deste contexto, criada na primeira chamada.

        Quem dispara o laço (o lifespan) e quem lê o veredito (o check de
        `/health/detail`) precisam da mesma instância; ambos a pedem ao
        contexto. Não faz I/O: só `run_loop()` sonda.
        """
        with self.lock:
            if self.external_tables_probe is None:
                from src.health.external_tables import ExternalTablesProbe

                self.external_tables_probe = ExternalTablesProbe()
            return self.external_tables_probe

    def get_rock_in_rio(self) -> RockInRioState:
        """Estado do line-up do Rock in Rio deste contexto, criado na primeira chamada.

        Quem escreve (o ciclo de busca, o laço de atualização) e quem lê (a
        tool, o check de `/health/detail`) precisam da mesma instância; todos a
        pedem ao contexto, na hora da chamada. Não faz I/O.

        Pode ser chamado de threads diferentes, então a criação é serializada
        pelo `lock`, como em `get_readiness`.
        """
        with self.lock:
            if self.rock_in_rio is None:
                from src.tools.rock_in_rio.estado import RockInRioState

                self.rock_in_rio = RockInRioState()
            return self.rock_in_rio

    def shutdown_read_executor(self) -> None:
        """Encerra o pool de leituras sem esperar query pendurada.

        Idempotente: o `atexit` de `src/utils/bigquery.py` pode disparar junto
        com o encerramento pelo lifespan. Depois daqui o próximo
        `_get_read_executor()` cria um pool novo, em vez de entregar um já
        encerrado.
        """
        with self.lock:
            executor, self.read_executor = self.read_executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    async def aclose(self) -> None:
        """Fecha os recursos de leitura, do que depende para o que é dependido.

        Ordem: pool de leituras (para de aceitar queries), cliente Redis do
        cache (que as leituras usam), `RedisBackend` do health check e, por
        fim, o gerenciador de token (que não segura conexão — só é largado).
        Cada passo é isolado: falha em um é logada e não impede os seguintes,
        porque o shutdown tem de chegar ao fim.

        Os campos voltam a `None`, então um acessor chamado depois (um
        `atexit`, um teste) recria o recurso em vez de usar um já fechado.

        O cliente Redis **síncrono** fica de fora, de propósito: ele serve à
        DLQ do caminho de escrita do BigQuery, cujo flush final roda *depois*
        do lifespan (e, em SIGTERM, sem lifespan nenhum). Fechar a conexão sob
        uma thread de escrita em andamento trocaria o registro na DLQ por uma
        queda para arquivo local, em pod efêmero.

        Os dicionários do single-flight também não são tocados: uma chamada
        em voo ainda os usa para liberar a própria chave. O estado do Rock in
        Rio também não: é só dado em memória (cache, veredito, travas), sem
        conexão nem thread a encerrar, e a trava de um loop fechado é
        descartada pelo próprio estado.
        """
        try:
            self.shutdown_read_executor()
        except Exception:
            logger.warning("Falha ao encerrar o pool de leituras do BigQuery")

        redis_async, self.redis_async = self.redis_async, None
        if redis_async is not None:
            try:
                await redis_async.aclose()
            except Exception:
                logger.warning("Falha ao fechar o cliente Redis async do cache")

        backend, self.redis_backend = self.redis_backend, None
        close = getattr(backend, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:
                logger.warning("Falha ao fechar o backend Redis do health check")

        self.token_manager = None


# Holder único do contexto do processo. Escrito só por `set_app_context` e,
# na falta de quem o preencha, por `get_app_context`.
_app_context: Optional[AppContext] = None
_holder_lock = threading.Lock()


def get_app_context() -> AppContext:
    """Devolve o contexto do processo, criando um vazio se ninguém o preencheu.

    Seguro para chamar de qualquer thread: `_get_sync_redis_client()`, por
    exemplo, roda em thread do executor de escrita.
    """
    global _app_context
    ctx = _app_context
    if ctx is not None:
        return ctx
    with _holder_lock:
        if _app_context is None:
            _app_context = AppContext()
        return _app_context


def set_app_context(ctx: Optional[AppContext]) -> Optional[AppContext]:
    """Troca o contexto do processo e devolve o anterior (`None` se não havia).

    Usado pelo lifespan, na entrada, e pelas fixtures de teste. `None` limpa o
    holder: o próximo `get_app_context()` volta a criar um contexto vazio.

    Quem já capturou o contexto anterior (uma chamada em voo) segue usando o
    mesmo objeto até terminar; só as chamadas novas enxergam o novo.
    """
    global _app_context
    with _holder_lock:
        anterior, _app_context = _app_context, ctx
    return anterior
