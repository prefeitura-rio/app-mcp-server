"""Dono do estado de escrita do BigQuery: buffer, thread de flush, pool e sinais.

O `BigQueryWriter` guarda num objeto o que antes eram variáveis de módulo com
`global` em `src/utils/bigquery.py` (CHATR-499). Segue o molde de `Metrics` e
`Tracing`: a instância do processo é criada uma vez, em `bigquery.py`, e os
testes constroem as suas.

Por que não mora no `AppContext`
--------------------------------
O `AppContext` é fechado no teardown do lifespan, e esse teardown **não roda em
SIGTERM**: a uvicorn restaura o handler original e re-levanta o sinal ao sair de
`serve()`, antes de o lifespan do FastMCP desenrolar (ADR CHATR-146, C1). O
encerramento da escrita é o handler que esta classe instala.

Invariante do encerramento
--------------------------
Desde que um job de escrita é aceito, a linha está sempre em pelo menos um lugar:
job pendente, buffer, lote em voo, BigQuery ou DLQ. Cada passagem registra no
destino *antes* de tirar da origem, e o lote em voo só sai do registro depois de
confirmado no BigQuery ou gravado na DLQ. Linha em dois lugares vira duplicata,
que a entrega ao menos uma vez aceita (ADR CHATR-103, D4 e D22); linha em nenhum
é a perda que este módulo existe para impedir.

Os registros (`_jobs` e `_em_voo`) não têm lock próprio: só usam operações de
`dict` que o CPython executa de forma atômica, com chaves inteiras, e quem os
percorre percorre uma cópia. Assim o handler de sinal nunca espera por eles.

Dependências
------------
O insert e a DLQ entram pelo construtor, e a configuração chega pronta em
`WriterConfig`. Este módulo não importa nada de `src`: evita o ciclo com
`bigquery.py` e deixa a classe testável sem ambiente. O `logger` é o do loguru,
o mesmo que `src/utils/log.py` configura, com a redação de PII.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import signal
import threading
import time
from concurrent.futures import Executor, Future, InvalidStateError, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

from loguru import logger

# O lock do buffer é adquirido com prazo, nunca indefinidamente. O motivo é o
# encerramento: o flush final roda dentro de um handler de sinal, ou seja, na
# thread principal, entre bytecodes de qualquer coisa que estivesse rodando. Um
# `acquire()` sem teto ali converteria contenção momentânea em pod que não
# termina, e o Kubernetes resolveria isso com SIGKILL, que é o cenário de perda
# que este módulo existe para eliminar.
BUFFER_LOCK_TIMEOUT_SECONDS = 5.0

# Prazo bem mais curto para as métricas, lidas na event loop (`/health/detail`).
# O buffer nunca é segurado durante I/O, então a seção crítica é só CPU e 250ms
# já é folgado. O teto garante que a rota de diagnóstico não segure a event loop
# por mais que isso.
METRICS_LOCK_TIMEOUT_SECONDS = 0.25

# No encerramento, quanto esperar por um job que um worker já assumiu mas cuja
# linha ainda não chegou ao buffer nem ao registro em voo. Entre os dois pontos
# só há CPU (serializar a linha), então o normal é não esperar nada. Passado o
# prazo, o encerramento executa o job de novo (ver `_executar_pendentes`).
ENTREGA_TIMEOUT_SECONDS = 1.0

# Teto de linhas por insert final e por item da DLQ. O normal são poucas dezenas;
# o teto evita que um acúmulo vire uma requisição acima dos 10 MB que o BigQuery
# aceita, recusada também no replay. Com a média de 28 KB por linha, dá ~5,6 MB.
MAX_LINHAS_POR_BLOCO = 200


@dataclass(frozen=True)
class WriterConfig:
    """Limites e prazos da escrita. Os valores vêm de `src/config/env.py`."""

    batch_size: int
    max_buffered_rows: int
    flush_interval_s: float
    max_workers: int
    shutdown_drain_s: float
    shutdown_timeout_s: float


@dataclass
class _Lote:
    """Linhas que saíram do buffer e ainda não têm destino confirmado."""

    tabela: str
    linhas: list
    erro: Optional[str] = None


class _Job:
    """Uma escrita aceita e ainda não entregue, com o futuro de quem a pediu."""

    def __init__(self, funcao: Callable[[], Any]) -> None:
        self._funcao = funcao
        self._dono = threading.Lock()
        self.futuro: Future = Future()
        # Já nasce "em execução" para não ser cancelável: a task que desiste de
        # esperar (`wait_for`, request cancelado) não pode levar a linha junto.
        self.futuro.set_running_or_notify_cancel()

    def assumir(self) -> bool:
        """Reivindica o job, de forma atômica. Só a primeira chamada ganha."""
        return self._dono.acquire(blocking=False)

    def executar(self) -> None:
        # O encerramento pode executar de novo um job que o worker não entregou
        # a tempo. Quem terminar primeiro responde a quem pediu.
        try:
            resultado = self._funcao()
        except BaseException as e:
            with contextlib.suppress(InvalidStateError):
                self.futuro.set_exception(e)
        else:
            with contextlib.suppress(InvalidStateError):
                self.futuro.set_result(resultado)


class _ExecutorDeJobs(Executor):
    """Fachada de `Executor` que registra cada job no writer.

    Existe para que `run_in_executor_with_context` siga sendo o único caminho de
    código assíncrono para uma thread (`src/utils/executor.py`).
    """

    def __init__(self, writer: BigQueryWriter) -> None:
        self._writer = writer

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future:
        return self._writer.submeter(functools.partial(fn, *args, **kwargs))


class BigQueryWriter:
    """Agrupa linhas em memória e garante que saiam dela, inclusive em SIGTERM.

    Args:
        config: limites e prazos.
        inserir: `inserir(tabela, linhas, **prazos)`. Grava o lote ou levanta,
            sem tocar a DLQ: quem a grava é o writer, pelo registro em voo, para
            que o mesmo lote não chegue a ela duas vezes.
        persistir_dlq: `persistir_dlq(tabela, linhas, erro)`. Recebe o que falhou
            no insert, o que é expulso do buffer pelo teto e o que sobra sem
            confirmação no encerramento. Levanta se não gravou em lugar nenhum.
    """

    def __init__(
        self,
        *,
        config: WriterConfig,
        inserir: Callable[..., None],
        persistir_dlq: Callable[[str, list, str], None],
    ) -> None:
        self._config = config
        self._inserir = inserir
        self._persistir_dlq = persistir_dlq

        self._buffer: dict[str, list[dict]] = {}
        self._buffer_lock = threading.Lock()

        # Ver "Invariante do encerramento" no topo do módulo.
        self._ids = itertools.count()
        self._jobs: dict[int, _Job] = {}
        self._em_voo: dict[int, _Lote] = {}
        # O job que a thread está executando e cuja linha ainda não entregou.
        self._local = threading.local()

        self._flush_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        # Separado do `_stop_event`, que só para a thread de flush: com este
        # ligado, escrita nova não toca a rede e o backoff é interrompido.
        self._encerrando = threading.Event()
        self._stop_lock = threading.Lock()
        self._por_sinal = False

        self._executor: Optional[ThreadPoolExecutor] = None
        self._executor_lock = threading.Lock()
        self.executor_de_jobs: Executor = _ExecutorDeJobs(self)

        self._previous_handlers: dict[int, Any] = {}
        self._handlers_installed = False

        # O critério de aceite do CHATR-118 é que o volume de inserts caia "de
        # forma mensurável", o que exige medir: buffer que não escoa também
        # reduz inserts, e sem isto o ganho seria indistinguível da regressão.
        self._counters = {
            "rows_enqueued": 0,  # linhas que entraram no buffer
            "rows_written": 0,  # linhas confirmadas no BigQuery
            "insert_calls": 0,  # chamadas de insert_rows_json efetivamente feitas
            "flush_calls": 0,  # flushes periódicos, manuais ou de encerramento
            "rows_to_dlq": 0,  # linhas que caíram na DLQ após esgotar o retry
            "rows_evicted": 0,  # linhas expulsas do buffer por estouro de teto
            "rows_replayed": 0,  # linhas devolvidas ao BigQuery a partir da DLQ
            "dlq_items_dropped": 0,  # itens expulsos da DLQ/poison pelo teto
        }
        self._counters_lock = threading.Lock()

    # -- métricas ----------------------------------------------------------

    def bump(self, nome: str, quantidade: int = 1) -> None:
        """Incrementa um contador. Chamado de várias threads, por isso o lock.

        Com prazo, como o do buffer: um sinal pode interromper a thread principal
        enquanto ela segura este lock, e o flush final também passa por aqui.
        Perder uma contagem é melhor que travar o encerramento.
        """
        if not self._counters_lock.acquire(timeout=METRICS_LOCK_TIMEOUT_SECONDS):
            return
        try:
            self._counters[nome] = self._counters.get(nome, 0) + quantidade
        finally:
            self._counters_lock.release()

    def metrics(self) -> dict:
        """Fotografia dos contadores, incluindo o que ainda está em memória.

        Servida por `/health/detail`, na event loop. Se o buffer não for liberado
        no prazo, devolve o resto e sinaliza a ausência com `None`, em vez de
        mentir um zero.

        `taxa_agrupamento` é o critério do CHATR-118 em um número: quantas
        linhas, em média, cada chamada de insert levou. Antes do agrupamento
        valia 1,0 por construção.
        """
        snapshot = dict(self._counters)

        if self._buffer_lock.acquire(timeout=METRICS_LOCK_TIMEOUT_SECONDS):
            try:
                lotes = [len(linhas) for linhas in self._buffer.values()]
            finally:
                self._buffer_lock.release()
            snapshot["rows_buffered"] = sum(lotes)
            snapshot["tables_buffered"] = sum(1 for n in lotes if n)
        else:
            snapshot["rows_buffered"] = None
            snapshot["tables_buffered"] = None

        chamadas = snapshot["insert_calls"]
        snapshot["taxa_agrupamento"] = (
            round(snapshot["rows_written"] / chamadas, 2) if chamadas else 0.0
        )
        return snapshot

    # -- pool de escrita ---------------------------------------------------

    @property
    def executor(self) -> ThreadPoolExecutor:
        """Pool de threads das escritas, criado no primeiro acesso.

        Direto, serve à manutenção da DLQ (replay, profundidade, expiração), que
        pode ser cancelada no encerramento sem perder nada. Quem grava linha
        passa por `executor_de_jobs`, que não deixa a escrita se perder na fila.

        Separado do executor default do loop porque o insert dorme entre as
        tentativas: uma indisponibilidade do BigQuery seguraria as mesmas threads
        que atendem qualquer outra chamada bloqueante do app. Pequeno de
        propósito: escrita de log é assíncrona ao usuário, e um teto baixo mantém
        a fila visível em vez de espalhar a espera.
        """
        executor = self._executor
        if executor is not None:
            return executor
        with self._executor_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._config.max_workers,
                    thread_name_prefix="bq-write",
                )
            return self._executor

    def _drenar_pool(self, prazo: float) -> None:
        """Espera, com prazo, o que já foi submetido ao pool chegar ao buffer.

        Roda *antes* do flush final, para que o máximo de linhas saia por ele. O
        que não escoar a tempo não se perde: job não iniciado é executado por
        `_executar_pendentes`, e lote preso num insert vai à DLQ pelo registro em
        voo (CHATR-103, D17 e D22).

        O prazo é obrigatório e curto: isto roda na thread principal, dentro do
        handler de sinal, e esperar sem teto terminaria em SIGKILL com o buffer
        ainda cheio.

        `shutdown(wait=True)` não aceita teto, por isso a espera vai para uma
        thread auxiliar. Fechar o pool para novas submissões é o desejado aqui.
        """
        executor = self._executor
        if executor is None or prazo <= 0:
            return

        drenado = threading.Event()

        def _esperar() -> None:
            try:
                executor.shutdown(wait=True)
            except Exception:
                pass
            finally:
                drenado.set()

        threading.Thread(target=_esperar, name="bq-write-drain", daemon=True).start()

        if not drenado.wait(prazo):
            logger.warning(
                f"Pool de escrita do BigQuery não escoou em {prazo}s no encerramento; "
                "as escritas ainda na fila serão executadas agora, e as presas num "
                "insert irão para a DLQ."
            )

    def _descartar_pool(self) -> None:
        """Larga o pool sem esperar escrita pendurada; o próximo acesso cria outro.

        Roda por último: aqui só restam threads presas em chamada que não voltou,
        com o lote já na DLQ, e manutenção da DLQ, que o próximo pod refaz.
        """
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    # -- jobs de escrita ---------------------------------------------------

    def submeter(self, funcao: Callable[[], Any]) -> Future:
        """Aceita uma escrita e a entrega ao pool, guardando-a até ser assumida.

        O registro vem antes da submissão: a partir daqui o encerramento enxerga
        o job, mesmo que nenhum worker chegue a ele.
        """
        chave = next(self._ids)
        job = self._jobs[chave] = _Job(funcao)
        try:
            self.executor.submit(self._executar_job, chave)
        except RuntimeError:
            # Pool já fechado pelo encerramento: executar aqui é barato, porque
            # nesse modo a escrita só vai ao buffer.
            self._executar_job(chave)
        return job.futuro

    def _executar_job(self, chave: int) -> None:
        """Assume o job e o executa; não faz nada se outra thread já o assumiu."""
        job = self._jobs.get(chave)
        if job is not None and job.assumir():
            self._rodar(chave, job)

    def _rodar(self, chave: int, job: _Job) -> None:
        """Executa o job, que fica no registro até a linha chegar a outro lugar.

        A saída normal é por `_entregue`, quando a linha entra no buffer ou no
        registro em voo. O `finally` cobre o job que termina sem entregar nada.
        """
        anterior = getattr(self._local, "job", None)
        self._local.job = chave
        try:
            job.executar()
        finally:
            self._local.job = anterior
            self._jobs.pop(chave, None)

    def _entregue(self) -> None:
        """A linha do job desta thread chegou ao buffer ou ao registro em voo."""
        chave = getattr(self._local, "job", None)
        if chave is not None:
            self._local.job = None
            self._jobs.pop(chave, None)

    # -- lotes em voo ------------------------------------------------------

    def _registrar(self, tabela: str, linhas: list) -> int:
        """Põe o lote no registro em voo. Chamar antes de tirá-lo da origem."""
        chave = next(self._ids)
        self._em_voo[chave] = _Lote(tabela, linhas)
        self._entregue()
        return chave

    def _gravar(self, chave: int, **prazos: Any) -> None:
        """Grava um lote em voo e o tira do registro; na falha, vai para a DLQ.

        A DLQ passa pelo registro, e não fica a cargo do insert, porque o
        encerramento pode ter levado o lote a ela enquanto o insert corria: aí
        `_desviar` não acha o lote e não grava de novo. Se a DLQ também falhar,
        o lote fica no registro para a última etapa do encerramento. O que não é
        `Exception` não passa por aqui, e o lote também fica.
        """
        lote = self._em_voo.get(chave)
        if lote is None:
            return  # o encerramento já o mandou para a DLQ
        try:
            self._inserir(lote.tabela, lote.linhas, **prazos)
        except Exception as e:
            with contextlib.suppress(Exception):
                self._desviar([chave], str(e))
            raise
        self._em_voo.pop(chave, None)

    def _desviar(self, chaves: list[int], erro: str) -> None:
        """Grava na DLQ, num item só, lotes em voo da mesma tabela.

        Se a gravação levantar, os lotes ficam no registro: o encerramento tenta
        de novo e, se falhar outra vez, conta as linhas como perdidas no resumo.
        """
        lotes = [lote for chave in chaves if (lote := self._em_voo.get(chave))]
        if not lotes:
            return
        linhas = [linha for lote in lotes for linha in lote.linhas]
        self._persistir_dlq(lotes[0].tabela, linhas, erro)
        for chave in chaves:
            self._em_voo.pop(chave, None)

    # -- buffer ------------------------------------------------------------

    def enqueue(
        self, tabela: str, linha: dict, batch_size: Optional[int] = None
    ) -> None:
        """Põe uma linha no buffer; ao completar o lote, grava na própria thread."""
        limite = batch_size if batch_size is not None else self._config.batch_size
        teto = self._config.max_buffered_rows

        lote: Optional[int] = None
        expulsas: list[tuple[int, str, int]] = []
        if not self._buffer_lock.acquire(timeout=BUFFER_LOCK_TIMEOUT_SECONDS):
            # Não segurar a thread do pool esperando um lock que não vem: mandar
            # a linha direto preserva o dado, e perder o agrupamento é o menor
            # dos males neste caminho (que não deve ocorrer).
            chave = self._registrar(tabela, [linha])
            if self._encerrando.is_set():
                self._desviar([chave], "buffer de lote indisponível no encerramento")
                return
            logger.warning(
                f"Buffer de lote indisponível para {tabela}; escrevendo a linha direto."
            )
            self._gravar(chave)
            return
        try:
            self._buffer.setdefault(tabela, []).append(linha)
            self._entregue()
            self.bump("rows_enqueued")

            # No encerramento, quem grava é o flush final: uma thread que
            # começasse um insert agora não teria tempo de terminá-lo.
            if self._encerrando.is_set():
                return

            if len(self._buffer[tabela]) >= limite:
                lote = self._registrar(tabela, self._buffer[tabela])
                self._buffer[tabela] = []

            # Teto global: se o escoamento parou, o buffer não pode crescer até
            # derrubar o pod por memória. As linhas mais antigas saem para a
            # DLQ, de onde são recuperáveis; nunca são simplesmente descartadas.
            excedente = sum(len(linhas) for linhas in self._buffer.values()) - teto
            for nome in list(self._buffer):
                if excedente <= 0:
                    break
                linhas = self._buffer[nome]
                if not linhas:
                    continue
                corte = min(excedente, len(linhas))
                chave = self._registrar(nome, linhas[:corte])
                expulsas.append((chave, nome, corte))
                self._buffer[nome] = linhas[corte:]
                excedente -= corte
        finally:
            self._buffer_lock.release()

        for chave, nome, quantas in expulsas:
            self.bump("rows_evicted", quantas)
            logger.critical(
                f"Buffer de escrita do BigQuery estourou o teto de {teto} linhas: "
                f"{quantas} linha(s) de {nome} foram desviadas para a DLQ."
            )
            self._desviar([chave], "buffer de lote excedeu o teto configurado")

        if lote is not None:
            self._gravar(lote)

    def gravar_direto(self, tabela: str, linha: dict) -> bool:
        """Grava uma linha sem passar pelo lote. Diz se ela foi confirmada.

        `False` só no encerramento, em que a linha vai ao buffer e sai pelo flush
        final. Nos demais casos, ou volta confirmada ou levanta.
        """
        if self._encerrando.is_set():
            self.enqueue(tabela, linha)
            return False
        self._gravar(self._registrar(tabela, [linha]))
        return True

    def flush(self, tabela: Optional[str] = None, **prazos: Any) -> None:
        """Esvazia o buffer de uma tabela, ou de todas, gravando no BigQuery.

        `prazos` segue para `inserir`. O encerramento não passa por aqui: tem um
        flush próprio, ver `stop`.
        """
        if not self._buffer_lock.acquire(timeout=BUFFER_LOCK_TIMEOUT_SECONDS):
            logger.error(
                "Não foi possível adquirir o lock do buffer para descarregar em lote; "
                "as linhas seguem em memória até a próxima tentativa."
            )
            return
        try:
            alvos = [tabela] if tabela else list(self._buffer)
            # Todos registrados de uma vez: o lote que espera a vez neste laço
            # já saiu do buffer e precisa continuar visível ao encerramento.
            lotes = [
                (nome, self._registrar(nome, linhas))
                for nome in alvos
                if (linhas := self._buffer.get(nome))
            ]
            for nome in alvos:
                self._buffer.pop(nome, None)
        finally:
            self._buffer_lock.release()

        if not lotes:
            return

        self.bump("flush_calls")
        for nome, chave in lotes:
            try:
                self._gravar(chave, **prazos)
            except Exception as e:
                logger.error(f"Erro ao descarregar buffer em lote para {nome}: {e}")

    # -- ciclo de vida -----------------------------------------------------

    def _flush_loop(self) -> None:
        """Corpo da thread: um flush por intervalo, até `stop()`."""
        while not self._stop_event.wait(timeout=self._config.flush_interval_s):
            try:
                self.flush()
            except Exception:
                pass  # o erro já foi logado em `flush`

    def start(self) -> None:
        """Sobe a thread de flush periódico (idempotente).

        Sem ela, linha de horário de pouco tráfego ficaria presa em memória até
        o lote completar.
        """
        if self._flush_thread is not None and self._flush_thread.is_alive():
            return
        self._stop_event.clear()
        self._encerrando.clear()
        self._flush_thread = threading.Thread(
            target=self._flush_loop, name="bq-batch-flusher", daemon=True
        )
        self._flush_thread.start()

    def esperar_backoff(self, segundos: float) -> bool:
        """Dorme entre tentativas de insert. `True` se o encerramento começou.

        No lugar de `time.sleep` para que uma thread em backoff não gaste o
        orçamento do encerramento: quem a chama desiste e manda o lote à DLQ.
        """
        return self._encerrando.wait(segundos)

    def stop(self) -> None:
        """Encerra a escrita sem deixar linha para trás, com prazo em cada etapa.

        1. Modo de encerramento: escrita nova só vai ao buffer, e o backoff para.
        2. Espera o pool e a thread de flush, `shutdown_drain_s` no total.
        3. Executa aqui os jobs que nenhum worker começou, e de novo os que um
           worker assumiu e não entregou no prazo.
        4. Flush final, uma requisição por lote e `shutdown_timeout_s` no total.
        5. O que sobrou sem confirmação, no buffer ou em voo, vai para a DLQ.

        A ordem importa: cada etapa alimenta a seguinte, e a DLQ fica por último
        para receber só o que o BigQuery não confirmou. As etapas são isoladas:
        uma exceção não impede a próxima de salvar o que puder.

        Aqui o orçamento não é "conseguir escrever", é "não estourar o
        `terminationGracePeriod`": por isso uma tentativa só, e o resto na DLQ.

        Pode ser chamado mais de uma vez em sequência. Chamado de novo *durante*
        a execução (um segundo sinal interrompe a thread principal no meio desta
        função), volta na hora e deixa a primeira chamada terminar.
        """
        if not self._stop_lock.acquire(blocking=False):
            return
        try:
            inicio = time.monotonic()
            antes = dict(self._counters)
            self._encerrando.set()
            self._stop_event.set()

            self._etapa("espera das threads", self._esperar_threads)
            self._etapa("jobs pendentes", self._executar_pendentes)
            self._etapa("flush final", self._flush_final)
            self._etapa("DLQ", self._desviar_restante)
            self._etapa("descarte do pool", self._descartar_pool)
            self._etapa("resumo", lambda: self._resumir(inicio, antes))
        finally:
            self._stop_lock.release()

    def _etapa(self, nome: str, funcao: Callable[[], None]) -> None:
        """Roda uma etapa do encerramento sem deixar a falha passar adiante."""
        try:
            funcao()
        except Exception as e:
            # O próprio log pode falhar: o loguru recusa reentrância quando o
            # sinal interrompe a thread principal no meio de uma mensagem.
            with contextlib.suppress(Exception):
                logger.error(
                    f"Encerramento da escrita do BigQuery: a etapa '{nome}' falhou "
                    f"({type(e).__name__}); as seguintes continuam."
                )

    def _esperar_threads(self) -> None:
        """Espera o pool e a thread de flush, com um prazo só para os dois."""
        fim = time.monotonic() + self._config.shutdown_drain_s
        with contextlib.suppress(Exception):
            self._drenar_pool(self._config.shutdown_drain_s)
        if self._flush_thread is not None:
            self._flush_thread.join(max(0.0, fim - time.monotonic()))

    def _executar_pendentes(self) -> None:
        """Executa os jobs que nenhum worker assumiu e garante os já assumidos.

        Um job assumido sai do registro quando a linha dele chega ao buffer ou
        ao registro em voo. O que não chegar em `ENTREGA_TIMEOUT_SECONDS` (worker
        sem CPU, parado num lock) é executado de novo aqui. A linha pode sair
        duas vezes, o que a entrega ao menos uma vez aceita; sem destino, não.
        """
        fim = time.monotonic() + ENTREGA_TIMEOUT_SECONDS
        while self._jobs:
            for chave, job in list(self._jobs.copy().items()):
                if job.assumir():
                    self._rodar(chave, job)
            if not self._jobs or time.monotonic() >= fim:
                break
            time.sleep(0.005)

        for chave, job in list(self._jobs.copy().items()):
            self._rodar(chave, job)

    def _retirar_buffer(self, *, exigir_lock: bool) -> list[int]:
        """Passa o buffer inteiro ao registro em voo, em blocos, e os devolve.

        Com `exigir_lock=False` segue mesmo sem o lock: na última etapa, ler o
        buffer sem exclusão é melhor que abandonar as linhas.
        """
        com_lock = self._buffer_lock.acquire(timeout=ENTREGA_TIMEOUT_SECONDS)
        if not com_lock and exigir_lock:
            return []
        try:
            chaves = []
            for nome in list(self._buffer):
                linhas = self._buffer[nome]
                chaves += [
                    self._registrar(nome, linhas[i : i + MAX_LINHAS_POR_BLOCO])
                    for i in range(0, len(linhas), MAX_LINHAS_POR_BLOCO)
                ]
                self._buffer.pop(nome, None)
            return chaves
        finally:
            if com_lock:
                self._buffer_lock.release()

    def _flush_final(self) -> None:
        """Grava o buffer com as tabelas em paralelo e um prazo para todas.

        Em threads porque o `timeout` do insert não é teto (vale por operação de
        socket, e a renovação da credencial fica de fora). São daemon: a que não
        voltar morre com o processo, e o lote dela segue em voo até a DLQ.
        """
        por_tabela: dict[str, list[int]] = {}
        for chave in self._retirar_buffer(exigir_lock=True):
            por_tabela.setdefault(self._em_voo[chave].tabela, []).append(chave)
        if not por_tabela:
            return

        self.bump("flush_calls")
        fim = time.monotonic() + self._config.shutdown_timeout_s
        threads = []
        for chaves in por_tabela.values():
            thread = threading.Thread(
                target=self._gravar_final,
                args=(chaves,),
                name="bq-final-flush",
                daemon=True,
            )
            # Sem thread nova (limite do SO), o lote segue em voo até a DLQ.
            with contextlib.suppress(RuntimeError):
                thread.start()
                threads.append(thread)
        for thread in threads:
            thread.join(max(0.0, fim - time.monotonic()))

    def _gravar_final(self, chaves: list[int]) -> None:
        """Uma requisição por lote. A falha fica anotada para a etapa da DLQ.

        Não grava a DLQ daqui: um insert que estoura o prazo falha junto com o
        prazo da thread principal, e as duas gravariam o mesmo lote.
        """
        for chave in chaves:
            lote = self._em_voo.get(chave)
            if lote is None:
                continue
            try:
                self._inserir(
                    lote.tabela,
                    lote.linhas,
                    max_retries=1,
                    initial_delay=0.0,
                    timeout=self._config.shutdown_timeout_s,
                    requisicao_unica=True,
                )
            except Exception as e:
                lote.erro = str(e)
            else:
                self._em_voo.pop(chave, None)

    def _desviar_restante(self) -> None:
        """Manda à DLQ tudo que não foi confirmado: buffer e lotes em voo.

        Agrupa por tabela, em itens de até `MAX_LINHAS_POR_BLOCO` linhas, porque
        com o Redis mudo cada item custa um timeout antes de cair no arquivo.
        """
        self._retirar_buffer(exigir_lock=False)

        blocos: list[tuple[str, list[int]]] = []
        abertos: dict[str, tuple[list[int], int]] = {}
        for chave, lote in list(self._em_voo.copy().items()):
            bloco, linhas = abertos.get(lote.tabela, ([], 0))
            if not bloco or linhas + len(lote.linhas) > MAX_LINHAS_POR_BLOCO:
                bloco, linhas = [], 0
                blocos.append((lote.tabela, bloco))
            bloco.append(chave)
            abertos[lote.tabela] = (bloco, linhas + len(lote.linhas))

        for _, bloco in blocos:
            erros = [
                lote.erro
                for chave in bloco
                if (lote := self._em_voo.get(chave)) and lote.erro
            ]
            motivo = erros[0] if erros else "encerramento antes da confirmação"
            self._etapa("DLQ", functools.partial(self._desviar, bloco, motivo))

    def _resumir(self, inicio: float, antes: dict) -> None:
        """Uma linha por encerramento, só com contagens e duração.

        O que ficou no registro em voo depois da etapa 5 é o que a DLQ não
        aceitou (Redis e arquivo falharam): perda, e sai como `critical`.
        """
        gravadas = self._counters["rows_written"] - antes["rows_written"]
        na_dlq = self._counters["rows_to_dlq"] - antes["rows_to_dlq"]
        perdidas = sum(len(lote.linhas) for lote in self._em_voo.copy().values())
        if perdidas:
            logger.critical(
                f"Encerramento da escrita do BigQuery: {perdidas} linha(s) sem "
                "destino, porque a DLQ não as aceitou (nem Redis nem arquivo)."
            )
        # Num sinal a linha sai sempre: é a prova, no log do rollout, de que o
        # encerramento rodou. Pelo `atexit` (CLI, testes), só com novidade.
        if not (self._por_sinal or gravadas or na_dlq):
            return
        logger.info(
            f"Escrita do BigQuery encerrada em {time.monotonic() - inicio:.1f}s: "
            f"{gravadas} linha(s) gravada(s), {na_dlq} linha(s) na DLQ."
        )

    # -- encerramento por sinal --------------------------------------------
    #
    # `atexit` sozinho não cobre o caso real. A uvicorn instala o próprio handler
    # de SIGTERM e, ao sair de `serve()`, restaura o anterior e faz
    # `signal.raise_signal()`. Se o anterior for o default, o processo morre ali,
    # sem passar por `atexit`, e o buffer some em silêncio a cada rollout.
    #
    # A saída é instalar o nosso *antes* da uvicorn: é ele que ela guarda como
    # "anterior", restaura e re-levanta. O flush acontece no caminho que de fato
    # executa, e em seguida delegamos ao handler que estava lá antes de nós.

    def _on_signal(self, signum: int, frame: Any) -> None:
        """Drena o buffer e devolve o controle ao handler anterior.

        Um segundo sinal durante o encerramento é ignorado. Delegá-lo mataria o
        processo com linhas ainda em memória; o primeiro já vai delegar ao fim.
        """
        if self._stop_lock.locked():
            return
        self._por_sinal = True
        try:
            self.stop()
        except Exception:
            pass  # nunca deixar o encerramento falhar por causa do flush
        finally:
            self._por_sinal = False

        anterior = self._previous_handlers.get(signum, signal.SIG_DFL)
        if callable(anterior):
            anterior(signum, frame)
            return
        if anterior == signal.SIG_IGN:
            return
        # SIG_DFL (ou None, que o CPython usa para "handler default"): restaura o
        # comportamento padrão e re-levanta, para o processo morrer com o mesmo
        # código de saída que teria sem a nossa interposição.
        with contextlib.suppress(Exception):
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)

    # Marca na função, lida através do método ligado. Serve para reconhecer um
    # handler nosso quando há mais de uma instância no processo (os testes
    # recarregam `bigquery.py` sob outro nome): sem ela, cada instância se
    # encadearia sobre a anterior, e o encerramento passaria por uma pilha de
    # flushes de instâncias-fantasma.
    _on_signal._bq_flush_handler = True  # type: ignore[attr-defined]

    def install_signal_handlers(self) -> None:
        """Instala o flush em SIGTERM/SIGINT (idempotente e best-effort).

        `signal.signal` só funciona na thread principal. Fora dela (worker, uso
        embarcado) nada é instalado, e o `atexit` volta a ser a única rede.
        """
        if self._handlers_installed:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                atual = signal.getsignal(sig)
                if getattr(atual, "_bq_flush_handler", False):
                    continue
                self._previous_handlers[sig] = signal.signal(sig, self._on_signal)
            except (ValueError, OSError, RuntimeError) as e:
                logger.warning(f"Não foi possível instalar handler para {sig!r}: {e}")
        self._handlers_installed = True


__all__ = ["BigQueryWriter", "WriterConfig"]
