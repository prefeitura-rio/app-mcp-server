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

Dependências
------------
O insert e a DLQ entram pelo construtor, e a configuração chega pronta em
`WriterConfig`. Este módulo não importa nada de `src`: evita o ciclo com
`bigquery.py` e deixa a classe testável sem ambiente. O `logger` é o do loguru,
o mesmo que `src/utils/log.py` configura, com a redação de PII.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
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


@dataclass(frozen=True)
class WriterConfig:
    """Limites e prazos da escrita. Os valores vêm de `src/config/env.py`."""

    batch_size: int
    max_buffered_rows: int
    flush_interval_s: float
    max_workers: int
    shutdown_drain_s: float
    shutdown_timeout_s: float


class BigQueryWriter:
    """Agrupa linhas em memória e garante que saiam dela, inclusive em SIGTERM.

    Args:
        config: limites e prazos.
        inserir: `inserir(tabela, linhas, **prazos)`. Grava o lote; em falha, já
            o mandou para a DLQ antes de levantar.
        persistir_dlq: `persistir_dlq(tabela, linhas, erro)`. Recebe o que é
            expulso do buffer pelo teto.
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

        self._flush_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self._executor: Optional[ThreadPoolExecutor] = None
        self._executor_lock = threading.Lock()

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

        Roda *antes* do flush final. Uma escrita em background só entra no buffer
        quando a thread a executa; sem esta espera, o que estava na fila seria
        cancelado sem passar pelo buffer nem pela DLQ (CHATR-103, D17).

        O prazo é obrigatório e curto: isto roda na thread principal, dentro do
        handler de sinal, e esperar sem teto terminaria em SIGKILL com o buffer
        ainda cheio. Quem não escoou no prazo é cancelado em seguida.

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
                "as escritas ainda na fila serão canceladas. As que já entraram no "
                "buffer seguem para o flush final."
            )

    def _descartar_pool(self) -> None:
        """Larga o pool sem esperar escrita pendurada; o próximo acesso cria outro.

        Roda *depois* do flush final: aqui só restam threads presas em chamada
        que não voltou, e esperar por elas atrasaria o encerramento sem salvar
        nada.
        """
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    # -- buffer ------------------------------------------------------------

    def enqueue(
        self, tabela: str, linha: dict, batch_size: Optional[int] = None
    ) -> None:
        """Põe uma linha no buffer; ao completar o lote, grava na própria thread."""
        limite = batch_size if batch_size is not None else self._config.batch_size
        teto = self._config.max_buffered_rows

        lote = None
        expulsas: list[tuple[str, list[dict]]] = []
        if not self._buffer_lock.acquire(timeout=BUFFER_LOCK_TIMEOUT_SECONDS):
            # Não segurar a thread do pool esperando um lock que não vem: mandar
            # a linha direto preserva o dado, e perder o agrupamento é o menor
            # dos males neste caminho (que não deve ocorrer).
            logger.warning(
                f"Buffer de lote indisponível para {tabela}; escrevendo a linha direto."
            )
            self._inserir(tabela, [linha])
            return
        try:
            self._buffer.setdefault(tabela, []).append(linha)
            self.bump("rows_enqueued")

            if len(self._buffer[tabela]) >= limite:
                lote = self._buffer[tabela]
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
                expulsas.append((nome, linhas[:corte]))
                self._buffer[nome] = linhas[corte:]
                excedente -= corte
        finally:
            self._buffer_lock.release()

        for nome, linhas in expulsas:
            self.bump("rows_evicted", len(linhas))
            logger.critical(
                f"Buffer de escrita do BigQuery estourou o teto de {teto} linhas: "
                f"{len(linhas)} linha(s) de {nome} foram desviadas para a DLQ."
            )
            self._persistir_dlq(
                nome, linhas, "buffer de lote excedeu o teto configurado"
            )

        if lote:
            self._inserir(tabela, lote)

    def flush(self, tabela: Optional[str] = None, **prazos: Any) -> None:
        """Esvazia o buffer de uma tabela, ou de todas, gravando no BigQuery.

        `prazos` segue para `inserir`: é como o encerramento troca insistência
        por prazo, ver `stop`.
        """
        if not self._buffer_lock.acquire(timeout=BUFFER_LOCK_TIMEOUT_SECONDS):
            logger.error(
                "Não foi possível adquirir o lock do buffer para descarregar em lote; "
                "as linhas seguem em memória até a próxima tentativa."
            )
            return
        try:
            alvos = [tabela] if tabela else list(self._buffer)
            lotes = {
                nome: linhas
                for nome in alvos
                if (linhas := self._buffer.pop(nome, None))
            }
        finally:
            self._buffer_lock.release()

        if not lotes:
            return

        self.bump("flush_calls")
        for nome, linhas in lotes.items():
            try:
                self._inserir(nome, linhas, **prazos)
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
        self._flush_thread = threading.Thread(
            target=self._flush_loop, name="bq-batch-flusher", daemon=True
        )
        self._flush_thread.start()

    def stop(self) -> None:
        """Encerra a escrita: escoa o pool, faz o flush final e larga o pool.

        `max_retries=1` com `requisicao_unica=True` (que desliga também o retry
        da lib do BigQuery) é deliberado: aqui o orçamento não é "conseguir
        escrever", é "não estourar o `terminationGracePeriod`". Uma tentativa que
        falha cai imediatamente na DLQ, que é recuperável; insistir arriscaria o
        SIGKILL no meio do caminho e aí não sobraria nem a DLQ.

        A ordem dos passos é o que faz o encerramento não perder linha: primeiro
        o pool escoa (o que estava na fila entra no buffer), depois o buffer é
        esvaziado, e só então se cancela o que sobrou. Invertida, cada etapa
        descartaria o trabalho da anterior.
        """
        self._stop_event.set()
        self._drenar_pool(self._config.shutdown_drain_s)
        try:
            self.flush(
                max_retries=1,
                initial_delay=0.0,
                timeout=self._config.shutdown_timeout_s,
                requisicao_unica=True,
            )
        except Exception:
            pass
        self._descartar_pool()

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
        """Drena o buffer e devolve o controle ao handler anterior."""
        try:
            self.stop()
        except Exception:
            pass  # nunca deixar o encerramento falhar por causa do flush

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
