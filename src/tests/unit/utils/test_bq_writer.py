"""`BigQueryWriter`: agrupamento, flush, encerramento e sinais (CHATR-499).

A classe é só mecânica de escrita: não sabe falar com o BigQuery nem com a DLQ.
Recebe `inserir` e `persistir_dlq` por injeção, e é por isso que estes testes
rodam sem client, sem Redis e sem tocar o módulo `bigquery`.

O que estes testes prendem, em ordem de gravidade:

1. Nenhuma linha some em silêncio. O teto do buffer desvia as mais antigas para
   a DLQ, o flush não perde o lote que está fora do lock e o encerramento
   drena o pool antes de esvaziar o buffer. Job na fila e lote preso num insert
   também têm destino: o flush final ou a DLQ.
2. Nenhuma I/O acontece com o lock do buffer tomado. Um insert lento que o
   segurasse travaria `enqueue`, o flush periódico e `/health/detail`.
3. Falha de escrita nunca derruba quem não tem culpa: a exceção de uma tabela
   não impede as outras, e `stop()` e o handler de sinal não propagam nada, ou
   o processo terminaria de um jeito que o Kubernetes lê como crash.
4. O handler de sinal encadeia no anterior sem empilhar flushes e sem nunca
   enviar sinal de verdade ao processo do pytest.

Convenções: cada teste cria instâncias novas (nada de estado de módulo), a
sincronização é por `Event` e não por `sleep`, e só há dados sintéticos.
"""

import contextlib
import dataclasses
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from loguru import logger

from src.utils import bq_writer as modulo_bq_writer
from src.utils.bq_writer import BigQueryWriter, WriterConfig


TABELA = "proj.ds.tbl"
TABELA_A = "proj.ds.a"
TABELA_B = "proj.ds.b"

SINAIS = (signal.SIGTERM, signal.SIGINT)

CHAVES_DE_METRICAS = {
    "rows_enqueued",
    "rows_written",
    "insert_calls",
    "flush_calls",
    "rows_to_dlq",
    "rows_evicted",
    "rows_replayed",
    "dlq_items_dropped",
    "rows_buffered",
    "tables_buffered",
    "taxa_agrupamento",
}

ESPERA_MAXIMA = 5.0


# ---------------------------------------------------------------------------
# Dublês e fixtures
# ---------------------------------------------------------------------------


class _Insercoes:
    """Dublê de `inserir`: registra cada chamada e falha sob demanda.

    `gancho(tabela, linhas, prazos)` roda depois do registro e antes da falha,
    para o teste bloquear ou sinalizar a chamada sem usar `sleep`.
    """

    def __init__(self):
        self.chamadas: list[tuple[str, list, dict]] = []
        self.erros: dict[str, Exception] = {}
        self.gancho = None
        self._lock = threading.Lock()

    def __call__(self, tabela, linhas, **prazos):
        with self._lock:
            self.chamadas.append((tabela, list(linhas), prazos))
        if self.gancho is not None:
            self.gancho(tabela, list(linhas), prazos)
        erro = self.erros.get(tabela)
        if erro is not None:
            raise erro

    def linhas_gravadas(self) -> list:
        return [linha for _, linhas, _ in self.chamadas for linha in linhas]


class _Dlq:
    """Dublê de `persistir_dlq`."""

    def __init__(self):
        self.chamadas: list[tuple[str, list, object]] = []
        self._lock = threading.Lock()

    def __call__(self, tabela, linhas, erro):
        with self._lock:
            self.chamadas.append((tabela, list(linhas), erro))

    def linhas_desviadas(self) -> list:
        return [linha for _, linhas, _ in self.chamadas for linha in linhas]


def _config(**sobrescritas) -> WriterConfig:
    """Config sintética: intervalo alto, para o flush ser sempre explícito."""
    padrao = {
        "batch_size": 5,
        "max_buffered_rows": 1000,
        "flush_interval_s": 3600.0,
        "max_workers": 2,
        "shutdown_drain_s": 0.5,
        "shutdown_timeout_s": 2.0,
    }
    padrao.update(sobrescritas)
    return WriterConfig(**padrao)


@pytest.fixture(autouse=True)
def _restaurar_sinais():
    """Parte de handlers neutros e devolve os que havia ao fim do teste.

    O ponto de partida é fixo porque outros módulos de teste carregam o
    `bigquery.py` inteiro e deixam no processo um handler de `BigQueryWriter`;
    com ele instalado, `install_signal_handlers` (corretamente) não se encadeia
    e os testes de instalação dependeriam da ordem da suíte.

    É autouse e é a primeira a ser montada, logo a última a ser desmontada:
    quando ela roda, `criar_writer` já chamou `stop()` e o `monkeypatch` já
    desfez qualquer troca de `signal.signal`.
    """
    originais = {sig: signal.getsignal(sig) for sig in SINAIS}
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    if threading.current_thread() is not threading.main_thread():
        return
    for sig, handler in originais.items():
        # `None` é um handler instalado fora do Python: não há como restaurar.
        if handler is not None:
            signal.signal(sig, handler)


@pytest.fixture
def criar_writer():
    """Fábrica de `(writer, inserir, dlq)`; todo writer criado leva `stop()` no fim."""
    criados: list[BigQueryWriter] = []

    def _criar(**config):
        inserir = _Insercoes()
        dlq = _Dlq()
        writer = BigQueryWriter(
            config=_config(**config),
            inserir=inserir,
            persistir_dlq=dlq,
        )
        criados.append(writer)
        return writer, inserir, dlq

    yield _criar

    for writer in criados:
        with contextlib.suppress(Exception):
            writer.stop()


@pytest.fixture
def logs():
    """Registros que o loguru emitiu durante o teste, em qualquer nível."""
    registros = []
    sink_id = logger.add(lambda mensagem: registros.append(mensagem.record), level=0)
    yield registros
    logger.remove(sink_id)


@pytest.fixture
def sinais_interceptados(monkeypatch):
    """Troca tudo o que poderia atingir o processo por um registro de chamadas.

    Cobre `signal.signal`, `signal.raise_signal` e `os.kill`: o teste que
    exercita o caminho de SIG_DFL nunca pode mandar SIGTERM de verdade ao
    pytest.
    """
    chamadas: list[tuple] = []
    monkeypatch.setattr(
        signal,
        "signal",
        lambda signum, handler: chamadas.append(("signal", signum, handler)),
    )
    monkeypatch.setattr(
        signal, "raise_signal", lambda signum: chamadas.append(("raise_signal", signum))
    )
    monkeypatch.setattr(
        os, "kill", lambda pid, sig: chamadas.append(("kill", pid, sig))
    )
    return chamadas


@contextlib.contextmanager
def _lock_tomado_por_outra_thread(lock):
    """Mantém `lock` tomado numa thread auxiliar até o fim do bloco.

    Outra thread, e não a do teste, porque um `Lock` comum tomado pela própria
    thread que o pede também expira, mas um `RLock` deixaria passar e o teste
    não provaria nada.
    """
    tomado = threading.Event()
    liberar = threading.Event()

    def _segurar():
        with lock:
            tomado.set()
            liberar.wait(timeout=10)

    thread = threading.Thread(target=_segurar, daemon=True)
    thread.start()
    assert tomado.wait(timeout=ESPERA_MAXIMA)
    try:
        yield
    finally:
        liberar.set()
        thread.join(timeout=ESPERA_MAXIMA)


def _threads_do_flusher() -> list:
    return [t for t in threading.enumerate() if t.name == "bq-batch-flusher"]


# ---------------------------------------------------------------------------
# Configuração e isolamento
# ---------------------------------------------------------------------------


def test_writer_config_e_imutavel():
    """A config é lida na criação e congelada: ninguém a muda pelo caminho."""
    config = _config()

    with pytest.raises(dataclasses.FrozenInstanceError):
        config.batch_size = 1


def test_duas_instancias_nao_dividem_estado(criar_writer):
    """Sem estado de módulo: o que uma instância acumula, a outra não vê."""
    a, inserir_a, _ = criar_writer(batch_size=100)
    b, inserir_b, _ = criar_writer(batch_size=100)

    a.enqueue(TABELA, {"i": 1})
    a.bump("rows_to_dlq")

    metricas_b = b.metrics()
    assert metricas_b["rows_enqueued"] == 0
    assert metricas_b["rows_to_dlq"] == 0
    assert metricas_b["rows_buffered"] == 0
    assert not any(b._buffer.values())
    assert a._buffer_lock is not b._buffer_lock
    assert a.executor is not b.executor

    b.flush()
    assert inserir_b.chamadas == []

    a.flush()
    assert len(inserir_a.chamadas) == 1
    assert inserir_b.chamadas == []


# ---------------------------------------------------------------------------
# enqueue: agrupamento, teto e lock
# ---------------------------------------------------------------------------


def test_linhas_abaixo_do_limiar_ficam_no_buffer(criar_writer):
    """O ganho do agrupamento é exatamente este: não chamar `inserir` por linha."""
    writer, inserir, _ = criar_writer(batch_size=5)

    for i in range(4):
        writer.enqueue(TABELA, {"i": i})

    assert inserir.chamadas == []
    metricas = writer.metrics()
    assert metricas["rows_enqueued"] == 4
    assert metricas["rows_buffered"] == 4


def test_ao_atingir_o_limiar_o_lote_vai_numa_chamada_so_e_sem_kwargs(criar_writer):
    """Cinco linhas, uma chamada, sem prazos: o caminho normal usa os defaults."""
    writer, inserir, _ = criar_writer(batch_size=5)

    for i in range(5):
        writer.enqueue(TABELA, {"i": i})

    assert inserir.chamadas == [(TABELA, [{"i": i} for i in range(5)], {})]
    metricas = writer.metrics()
    assert metricas["rows_enqueued"] == 5
    assert metricas["rows_buffered"] == 0


def test_batch_size_do_argumento_vale_mais_que_o_da_config(criar_writer):
    writer, inserir, _ = criar_writer(batch_size=100)

    writer.enqueue(TABELA, {"i": 1}, batch_size=2)
    assert inserir.chamadas == []
    writer.enqueue(TABELA, {"i": 2}, batch_size=2)

    assert inserir.chamadas == [(TABELA, [{"i": 1}, {"i": 2}], {})]


def test_o_limiar_vale_por_tabela(criar_writer):
    """Linhas de tabelas diferentes não se somam para fechar um lote."""
    writer, inserir, _ = criar_writer(batch_size=3)

    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_A, {"i": 2})
    writer.enqueue(TABELA_B, {"i": 3})
    writer.enqueue(TABELA_B, {"i": 4})

    assert inserir.chamadas == []
    assert writer.metrics()["tables_buffered"] == 2


def test_lote_e_gravado_na_thread_do_chamador(criar_writer):
    """Sem pool no meio: o chamador só volta depois de o lote ter sido gravado."""
    writer, inserir, _ = criar_writer(batch_size=1)
    threads = []
    inserir.gancho = lambda *_: threads.append(threading.get_ident())

    writer.enqueue(TABELA, {"i": 1})

    assert threads == [threading.get_ident()]


def test_excecao_do_inserir_propaga_no_enqueue_que_fecha_o_lote(criar_writer):
    """Quem fecha o lote vê a falha: o `inserir` já mandou o lote para a DLQ."""
    writer, inserir, _ = criar_writer(batch_size=2)
    inserir.erros[TABELA] = RuntimeError("falha sintética")

    writer.enqueue(TABELA, {"i": 1})
    with pytest.raises(RuntimeError, match="falha sintética"):
        writer.enqueue(TABELA, {"i": 2})


def test_teto_do_buffer_desvia_as_mais_antigas_para_a_dlq(criar_writer):
    """O buffer não pode crescer até derrubar o pod, e o excedente não se perde."""
    writer, inserir, dlq = criar_writer(batch_size=1000, max_buffered_rows=3)

    for i in range(5):
        writer.enqueue(TABELA, {"i": i})

    assert dlq.linhas_desviadas() == [{"i": 0}, {"i": 1}]
    assert all(tabela == TABELA and erro for tabela, _, erro in dlq.chamadas)
    assert inserir.chamadas == []
    metricas = writer.metrics()
    assert metricas["rows_buffered"] == 3
    assert metricas["rows_evicted"] == 2

    writer.flush()
    assert inserir.linhas_gravadas() == [{"i": 2}, {"i": 3}, {"i": 4}]


def test_teto_do_buffer_vale_para_o_total_de_todas_as_tabelas(criar_writer):
    """O teto protege a memória do processo, não de cada tabela."""
    writer, _, dlq = criar_writer(batch_size=1000, max_buffered_rows=3)

    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_A, {"i": 2})
    writer.enqueue(TABELA_B, {"i": 3})
    writer.enqueue(TABELA_B, {"i": 4})

    assert len(dlq.linhas_desviadas()) == 1
    metricas = writer.metrics()
    assert metricas["rows_buffered"] == 3
    assert metricas["rows_evicted"] == 1


def test_enqueue_sem_lock_no_prazo_grava_a_linha_direto(criar_writer, monkeypatch):
    """Não segura a thread esperando um lock que não vem: o dado é preservado."""
    monkeypatch.setattr(modulo_bq_writer, "BUFFER_LOCK_TIMEOUT_SECONDS", 0.05)
    writer, inserir, _ = criar_writer(batch_size=100)

    with _lock_tomado_por_outra_thread(writer._buffer_lock):
        writer.enqueue(TABELA, {"i": 1})

    assert inserir.chamadas == [(TABELA, [{"i": 1}], {})]
    assert writer.metrics()["rows_buffered"] == 0


@pytest.mark.parametrize("gatilho", ["enqueue", "flush"])
def test_inserir_roda_fora_do_lock_do_buffer(criar_writer, monkeypatch, gatilho):
    """Insert lento numa tabela não pode travar o buffer das outras.

    Com o lock tomado durante a I/O, o `enqueue` da tabela B expiraria e iria
    direto ao `inserir`, e `metrics()` devolveria `None` em vez de contar.
    """
    monkeypatch.setattr(modulo_bq_writer, "BUFFER_LOCK_TIMEOUT_SECONDS", 0.05)
    writer, inserir, _ = criar_writer(batch_size=2)
    em_andamento = threading.Event()
    liberar = threading.Event()

    def _bloquear_a_tabela_a(tabela, linhas, prazos):
        if tabela == TABELA_A:
            em_andamento.set()
            liberar.wait(timeout=10)

    inserir.gancho = _bloquear_a_tabela_a

    if gatilho == "flush":
        writer.enqueue(TABELA_A, {"i": 1})

    def _disparar_a_gravacao():
        if gatilho == "enqueue":
            writer.enqueue(TABELA_A, {"i": 1})
            writer.enqueue(TABELA_A, {"i": 2})
        else:
            writer.flush(TABELA_A)

    thread = threading.Thread(target=_disparar_a_gravacao, daemon=True)
    thread.start()
    try:
        assert em_andamento.wait(timeout=ESPERA_MAXIMA)

        writer.enqueue(TABELA_B, {"i": 3})

        assert writer.metrics()["rows_buffered"] == 1
        assert [t for t, _, _ in inserir.chamadas if t == TABELA_B] == []
    finally:
        liberar.set()
        thread.join(timeout=ESPERA_MAXIMA)


def test_enqueue_concorrente_nao_perde_nem_duplica_linhas(criar_writer):
    """Várias threads produzindo ao mesmo tempo: cada linha sai uma vez só."""
    writer, inserir, _ = criar_writer(batch_size=10, max_buffered_rows=100_000)
    produtores, por_produtor = 8, 100
    largada = threading.Barrier(produtores)

    def _produzir(produtor):
        largada.wait(timeout=ESPERA_MAXIMA)
        for i in range(por_produtor):
            writer.enqueue(TABELA, {"p": produtor, "i": i})

    threads = [
        threading.Thread(target=_produzir, args=(p,), daemon=True)
        for p in range(produtores)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=ESPERA_MAXIMA)
        assert not thread.is_alive()

    writer.flush()

    gravadas = [(linha["p"], linha["i"]) for linha in inserir.linhas_gravadas()]
    assert len(gravadas) == produtores * por_produtor
    assert set(gravadas) == {
        (p, i) for p in range(produtores) for i in range(por_produtor)
    }


# ---------------------------------------------------------------------------
# flush
# ---------------------------------------------------------------------------


def test_flush_sem_tabela_esvazia_todas_com_uma_chamada_por_tabela(criar_writer):
    """Volume baixo não pode deixar linha presa em memória para sempre."""
    writer, inserir, _ = criar_writer(batch_size=100)
    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_A, {"i": 2})
    writer.enqueue(TABELA_B, {"i": 3})

    writer.flush()

    assert sorted(inserir.chamadas, key=lambda chamada: chamada[0]) == [
        (TABELA_A, [{"i": 1}, {"i": 2}], {}),
        (TABELA_B, [{"i": 3}], {}),
    ]
    metricas = writer.metrics()
    assert metricas["rows_buffered"] == 0
    assert metricas["tables_buffered"] == 0


def test_flush_por_tabela_nao_toca_nas_outras(criar_writer):
    writer, inserir, _ = criar_writer(batch_size=100)
    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_B, {"i": 2})

    writer.flush(TABELA_A)

    assert [tabela for tabela, _, _ in inserir.chamadas] == [TABELA_A]
    metricas = writer.metrics()
    assert metricas["rows_buffered"] == 1
    assert metricas["tables_buffered"] == 1


def test_flush_repassa_os_prazos_ao_inserir(criar_writer):
    writer, inserir, _ = criar_writer(batch_size=100)
    writer.enqueue(TABELA, {"i": 1})
    prazos = {
        "max_retries": 1,
        "initial_delay": 0.0,
        "timeout": 2.0,
        "requisicao_unica": True,
    }

    writer.flush(**prazos)

    assert inserir.chamadas == [(TABELA, [{"i": 1}], prazos)]


def test_flush_so_conta_chamada_quando_ha_o_que_gravar(criar_writer):
    writer, inserir, _ = criar_writer(batch_size=100)

    writer.flush()
    writer.flush(TABELA_A)
    assert writer.metrics()["flush_calls"] == 0
    assert inserir.chamadas == []

    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_B, {"i": 2})
    writer.flush()

    assert writer.metrics()["flush_calls"] == 1


def test_falha_numa_tabela_nao_impede_as_outras_nem_propaga(criar_writer, logs):
    """Uma tabela com problema não pode segurar as linhas das demais."""
    writer, inserir, _ = criar_writer(batch_size=100)
    inserir.erros[TABELA_A] = RuntimeError("falha sintética")
    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_B, {"i": 2})

    writer.flush()

    assert sorted(tabela for tabela, _, _ in inserir.chamadas) == [TABELA_A, TABELA_B]
    assert any(registro["level"].no >= 30 for registro in logs), (
        "a falha não foi logada"
    )
    # O `inserir` já mandou o lote que falhou para a DLQ: mantê-lo no buffer o
    # duplicaria no flush seguinte.
    assert writer.metrics()["rows_buffered"] == 0


def test_flush_sem_lock_no_prazo_loga_erro_e_mantem_as_linhas(
    criar_writer, monkeypatch, logs
):
    """Sem o lock não há o que descarregar: as linhas seguem para a próxima volta."""
    monkeypatch.setattr(modulo_bq_writer, "BUFFER_LOCK_TIMEOUT_SECONDS", 0.05)
    writer, inserir, _ = criar_writer(batch_size=100)
    writer.enqueue(TABELA, {"i": 1})

    with _lock_tomado_por_outra_thread(writer._buffer_lock):
        writer.flush()

    assert inserir.chamadas == []
    assert any(registro["level"].no >= 40 for registro in logs), "sem log de erro"
    assert writer.metrics()["rows_buffered"] == 1

    writer.flush()
    assert inserir.linhas_gravadas() == [{"i": 1}]


# ---------------------------------------------------------------------------
# executor
# ---------------------------------------------------------------------------


def test_executor_e_um_pool_unico_com_o_prefixo_e_o_tamanho_da_config(criar_writer):
    """O pool de escrita é dedicado: o nome da thread o distingue no dump."""
    writer, *_ = criar_writer(max_workers=3)

    pool = writer.executor

    assert isinstance(pool, ThreadPoolExecutor)
    assert writer.executor is pool
    # `_max_workers` não é API pública do CPython, mas é o único jeito de ler o
    # tamanho sem montar um teste temporizado.
    assert pool._max_workers == 3
    nome = pool.submit(lambda: threading.current_thread().name).result(
        timeout=ESPERA_MAXIMA
    )
    assert nome.startswith("bq-write")


def test_executor_depois_do_stop_cria_um_pool_novo(criar_writer):
    """O pool antigo fica descartado, mas o writer continua utilizável."""
    writer, *_ = criar_writer()
    antigo = writer.executor

    writer.stop()
    novo = writer.executor

    assert novo is not antigo
    assert novo.submit(lambda: 7).result(timeout=ESPERA_MAXIMA) == 7
    with pytest.raises(RuntimeError):
        antigo.submit(lambda: 1)


# ---------------------------------------------------------------------------
# start e a thread de flush
# ---------------------------------------------------------------------------


def test_start_sobe_uma_unica_thread_daemon_mesmo_chamado_duas_vezes(criar_writer):
    antes = set(_threads_do_flusher())
    writer, *_ = criar_writer()

    writer.start()
    writer.start()

    novas = [t for t in _threads_do_flusher() if t not in antes]
    assert len(novas) == 1
    assert novas[0].daemon is True
    assert novas[0].is_alive()


def test_thread_de_flush_descarrega_o_buffer_a_cada_intervalo(criar_writer):
    """Sem isso, o que não bate o limiar ficaria parado até o encerramento."""
    writer, inserir, _ = criar_writer(batch_size=100, flush_interval_s=0.01)
    gravou = threading.Event()
    inserir.gancho = lambda *_: gravou.set()
    writer.enqueue(TABELA, {"i": 1})

    writer.start()

    assert gravou.wait(timeout=ESPERA_MAXIMA)
    assert inserir.chamadas[0][:2] == (TABELA, [{"i": 1}])


def test_excecao_no_flush_nao_mata_a_thread(criar_writer, monkeypatch):
    """Uma volta que falha não pode deixar o buffer sem flush periódico."""
    antes = set(_threads_do_flusher())
    writer, *_ = criar_writer(flush_interval_s=0.01)
    chamadas = []
    segunda_volta = threading.Event()

    def _flush_que_falha_na_primeira(*_args, **_kwargs):
        chamadas.append(1)
        if len(chamadas) == 1:
            raise RuntimeError("falha sintética")
        segunda_volta.set()

    monkeypatch.setattr(writer, "flush", _flush_que_falha_na_primeira)

    writer.start()

    assert segunda_volta.wait(timeout=ESPERA_MAXIMA), (
        "a thread morreu na primeira falha"
    )
    novas = [t for t in _threads_do_flusher() if t not in antes]
    assert len(novas) == 1 and novas[0].is_alive()


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


def test_stop_para_a_thread_de_flush(criar_writer):
    antes = set(_threads_do_flusher())
    writer, *_ = criar_writer()
    writer.start()
    (thread,) = [t for t in _threads_do_flusher() if t not in antes]

    writer.stop()

    thread.join(timeout=ESPERA_MAXIMA)
    assert not thread.is_alive()


def test_stop_faz_o_flush_final_com_prazos_de_encerramento(criar_writer):
    """No encerramento o orçamento é o `terminationGracePeriod`, não a insistência.

    Uma tentativa só, sem retry da lib e com teto de tempo: o que falhar cai na
    DLQ, que é recuperável; insistir arriscaria o SIGKILL no meio do caminho.
    """
    writer, inserir, _ = criar_writer(batch_size=100, shutdown_timeout_s=2.5)
    writer.enqueue(TABELA, {"i": 1})

    writer.stop()

    assert inserir.chamadas == [
        (
            TABELA,
            [{"i": 1}],
            {
                "max_retries": 1,
                "initial_delay": 0.0,
                "timeout": 2.5,
                "requisicao_unica": True,
            },
        )
    ]


def test_stop_espera_o_pool_escoar_antes_do_flush_final(criar_writer):
    """O que ainda estava no pool precisa entrar no buffer antes de ele ser drenado.

    Invertida a ordem, a linha que a tarefa enfileira depois do flush ficaria
    para trás.
    """
    writer, inserir, _ = criar_writer(batch_size=100, shutdown_drain_s=5.0)
    iniciada = threading.Event()
    liberar = threading.Event()

    def _tarefa_lenta():
        iniciada.set()
        liberar.wait(timeout=ESPERA_MAXIMA)
        writer.enqueue(TABELA, {"i": 1})

    writer.executor.submit(_tarefa_lenta)
    assert iniciada.wait(timeout=ESPERA_MAXIMA)
    # A tarefa só termina depois de `stop()` já estar esperando o pool.
    threading.Timer(0.05, liberar.set).start()

    writer.stop()

    assert inserir.linhas_gravadas() == [{"i": 1}]


def test_stop_nao_espera_alem_do_prazo_de_dreno_e_cancela_a_fila(criar_writer):
    """Pool travado não segura o encerramento: o que não começou é cancelado."""
    writer, *_ = criar_writer(max_workers=1, shutdown_drain_s=0.1)
    pool = writer.executor
    iniciada = threading.Event()
    liberar = threading.Event()
    pool.submit(lambda: (iniciada.set(), liberar.wait(timeout=10)))
    assert iniciada.wait(timeout=ESPERA_MAXIMA)
    pendente = pool.submit(lambda: None)

    inicio = time.monotonic()
    try:
        writer.stop()
        duracao = time.monotonic() - inicio
    finally:
        liberar.set()

    assert duracao < ESPERA_MAXIMA
    assert pendente.cancelled()


def test_stop_e_idempotente(criar_writer):
    writer, inserir, _ = criar_writer(batch_size=100)
    writer.start()
    writer.enqueue(TABELA, {"i": 1})

    writer.stop()
    writer.stop()

    assert len(inserir.chamadas) == 1


@pytest.mark.parametrize(
    "etapa", ["_esperar_threads", "_executar_pendentes", "_flush_final"]
)
def test_etapa_que_falha_nao_impede_a_dlq(criar_writer, monkeypatch, etapa):
    """Cada etapa é isolada: a última rede funciona mesmo se as outras quebrarem."""
    writer, inserir, dlq = criar_writer(batch_size=100)
    writer.enqueue(TABELA, {"i": 1})

    def _explodir(*_args, **_kwargs):
        raise RuntimeError("falha sintética")

    monkeypatch.setattr(writer, etapa, _explodir)

    writer.stop()

    assert {"i": 1} in inserir.linhas_gravadas() + dlq.linhas_desviadas()


def test_dlq_de_uma_tabela_que_falha_nao_impede_a_das_outras(criar_writer):
    writer, inserir, _ = criar_writer(batch_size=100)
    inserir.erros = {TABELA_A: RuntimeError("fora"), TABELA_B: RuntimeError("fora")}
    salvas = []

    def _persistir(tabela, linhas, erro):
        if tabela == TABELA_A:
            raise RuntimeError("DLQ sintética fora")
        salvas.extend(linhas)

    writer._persistir_dlq = _persistir
    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_B, {"i": 2})

    writer.stop()

    assert salvas == [{"i": 2}]


# ---------------------------------------------------------------------------
# Encerramento sem perda: a linha está sempre em pelo menos um lugar
# ---------------------------------------------------------------------------


@pytest.fixture
def insert_preso():
    """Gancho de `_Insercoes` que prende o insert até o fim do teste.

    Devolve `(gancho, entrou)`. Só prende o insert da operação normal: o do
    flush final chega com prazos, e nele o teste quer ver o caminho seguir.
    """
    entrou = threading.Event()
    liberar = threading.Event()

    def _gancho(_tabela, _linhas, prazos):
        if not prazos:
            entrou.set()
            liberar.wait(timeout=ESPERA_MAXIMA * 2)

    yield _gancho, entrou
    liberar.set()


def test_lote_preso_na_thread_de_flush_vai_para_a_dlq(criar_writer, insert_preso):
    """P2: o lote já saiu do buffer e o insert não voltou a tempo."""
    writer, inserir, dlq = criar_writer(
        batch_size=100, flush_interval_s=0.01, shutdown_drain_s=0.1
    )
    inserir.gancho, entrou = insert_preso
    writer.enqueue(TABELA, {"i": 1})
    writer.start()
    assert entrou.wait(timeout=ESPERA_MAXIMA)

    writer.stop()

    assert dlq.linhas_desviadas() == [{"i": 1}]


def test_lotes_seguintes_do_mesmo_flush_tambem_vao_para_a_dlq(
    criar_writer, insert_preso
):
    """O flush tira todas as tabelas do buffer e grava uma por vez.

    Enquanto a primeira não volta, as outras só existem na pilha da thread.
    """
    writer, inserir, dlq = criar_writer(
        batch_size=100, flush_interval_s=0.01, shutdown_drain_s=0.1
    )
    inserir.gancho, entrou = insert_preso
    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_B, {"i": 2})
    writer.start()
    assert entrou.wait(timeout=ESPERA_MAXIMA)

    writer.stop()

    assert sorted(linha["i"] for linha in dlq.linhas_desviadas()) == [1, 2]


def test_lote_preso_no_pool_vai_para_a_dlq(criar_writer, insert_preso):
    """P3: o lote completou numa thread do pool, que ficou presa no insert."""
    writer, inserir, dlq = criar_writer(batch_size=3, shutdown_drain_s=0.1)
    inserir.gancho, entrou = insert_preso
    for i in range(3):
        writer.executor_de_jobs.submit(writer.enqueue, TABELA, {"i": i})
    assert entrou.wait(timeout=ESPERA_MAXIMA)

    writer.stop()

    assert sorted(linha["i"] for linha in dlq.linhas_desviadas()) == [0, 1, 2]


def test_escrita_direta_presa_vai_para_a_dlq(criar_writer, insert_preso):
    """O alerta do COR grave não passa pelo buffer, mas passa pelo registro."""
    writer, inserir, dlq = criar_writer(shutdown_drain_s=0.1)
    inserir.gancho, entrou = insert_preso
    writer.executor_de_jobs.submit(writer.gravar_direto, TABELA, {"i": 1})
    assert entrou.wait(timeout=ESPERA_MAXIMA)

    writer.stop()

    assert dlq.linhas_desviadas() == [{"i": 1}]


def test_jobs_que_nenhum_worker_comecou_sao_gravados(criar_writer, insert_preso):
    """P4: o pool inteiro preso, e a fila atrás dele."""
    writer, inserir, dlq = criar_writer(
        batch_size=100, max_workers=1, shutdown_drain_s=0.1
    )
    inserir.gancho, entrou = insert_preso
    writer.executor_de_jobs.submit(writer.gravar_direto, TABELA, {"i": 0})
    assert entrou.wait(timeout=ESPERA_MAXIMA)
    futuros = [
        writer.executor_de_jobs.submit(writer.enqueue, TABELA, {"i": i})
        for i in range(1, 11)
    ]

    writer.stop()

    finais = [linhas for _, linhas, prazos in inserir.chamadas if prazos]
    assert finais == [[{"i": i} for i in range(1, 11)]]
    assert dlq.linhas_desviadas() == [{"i": 0}]
    assert all(futuro.done() for futuro in futuros)


def test_stop_espera_o_job_que_um_worker_acabou_de_assumir(criar_writer):
    """Entre assumir o job e entregar a linha, ela só existe na pilha do worker."""
    writer, inserir, dlq = criar_writer(batch_size=100, shutdown_drain_s=0.01)
    assumido = threading.Event()

    def _job_serializando():
        assumido.set()
        # Passa do prazo do pool, mas não do da entrega.
        time.sleep(0.2)
        writer.enqueue(TABELA, {"i": 1})

    writer.executor_de_jobs.submit(_job_serializando)
    assert assumido.wait(timeout=ESPERA_MAXIMA)

    writer.stop()

    assert {"i": 1} in inserir.linhas_gravadas() + dlq.linhas_desviadas()


def test_insert_que_termina_no_prazo_nao_vai_para_a_dlq(criar_writer):
    """Esperar a thread de flush evita duplicar o que ela estava por confirmar."""
    writer, inserir, dlq = criar_writer(
        batch_size=100, flush_interval_s=0.01, shutdown_drain_s=ESPERA_MAXIMA
    )
    entrou = threading.Event()
    encerrando = writer._encerrando

    def _gancho(*_):
        entrou.set()
        # Só termina depois de o encerramento já ter começado.
        encerrando.wait(timeout=ESPERA_MAXIMA)
        time.sleep(0.1)

    inserir.gancho = _gancho
    writer.enqueue(TABELA, {"i": 1})
    writer.start()
    assert entrou.wait(timeout=ESPERA_MAXIMA)

    writer.stop()

    assert inserir.linhas_gravadas() == [{"i": 1}]
    assert dlq.chamadas == []


def test_flush_final_grava_as_tabelas_em_paralelo(criar_writer):
    """Em sequência, a barreira nunca completaria."""
    writer, inserir, dlq = criar_writer(batch_size=100)
    barreira = threading.Barrier(3)
    inserir.gancho = lambda *_: barreira.wait(timeout=ESPERA_MAXIMA)
    for tabela in (TABELA, TABELA_A, TABELA_B):
        writer.enqueue(tabela, {"t": tabela})

    writer.stop()

    assert len(inserir.chamadas) == 3
    assert not barreira.broken
    assert dlq.chamadas == []


def test_flush_final_mudo_respeita_um_prazo_so_e_cai_na_dlq(criar_writer):
    """O prazo é do conjunto, não por tabela, e não depende do `timeout` HTTP."""
    writer, inserir, dlq = criar_writer(batch_size=100, shutdown_timeout_s=0.3)
    liberar = threading.Event()
    inserir.gancho = lambda *_: liberar.wait(timeout=ESPERA_MAXIMA)
    for i, tabela in enumerate((TABELA, TABELA_A, TABELA_B)):
        writer.enqueue(tabela, {"i": i})

    inicio = time.monotonic()
    writer.stop()
    duracao = time.monotonic() - inicio
    liberar.set()

    assert duracao < 0.3 * 3
    assert sorted(linha["i"] for linha in dlq.linhas_desviadas()) == [0, 1, 2]


def test_falha_no_flush_final_vai_uma_vez_para_a_dlq_com_o_motivo(criar_writer):
    writer, inserir, dlq = criar_writer(batch_size=100)
    inserir.erros[TABELA] = RuntimeError("BigQuery sintético fora")
    writer.enqueue(TABELA, {"i": 1})
    writer.enqueue(TABELA, {"i": 2})

    writer.stop()

    assert dlq.chamadas == [(TABELA, [{"i": 1}, {"i": 2}], "BigQuery sintético fora")]


def test_dlq_do_encerramento_agrupa_os_lotes_por_tabela(criar_writer, insert_preso):
    """Com o Redis mudo, cada item custa um timeout: um por bloco da tabela, não por lote."""
    writer, inserir, dlq = criar_writer(
        batch_size=100, max_workers=3, shutdown_drain_s=0.1
    )
    inserir.gancho, _ = insert_preso
    inserir.erros[TABELA] = RuntimeError("fora")
    for i in range(3):
        writer.executor_de_jobs.submit(writer.gravar_direto, TABELA, {"i": i})
    writer.enqueue(TABELA, {"i": 3})

    writer.stop()

    assert len(dlq.chamadas) == 1
    assert sorted(linha["i"] for linha in dlq.linhas_desviadas()) == [0, 1, 2, 3]


def test_acumulo_grande_sai_em_blocos(criar_writer, monkeypatch):
    """Uma requisição única passaria do teto do BigQuery e seria recusada sempre."""
    monkeypatch.setattr(modulo_bq_writer, "MAX_LINHAS_POR_BLOCO", 4)
    writer, inserir, dlq = criar_writer(batch_size=100)
    inserir.erros[TABELA] = RuntimeError("fora")
    for i in range(10):
        writer.enqueue(TABELA, {"i": i})

    writer.stop()

    assert [len(linhas) for _, linhas, _ in inserir.chamadas] == [4, 4, 2]
    assert [len(linhas) for _, linhas, _ in dlq.chamadas] == [4, 4, 2]
    assert [linha["i"] for linha in dlq.linhas_desviadas()] == list(range(10))


def test_no_encerramento_a_escrita_nova_so_vai_ao_buffer(criar_writer):
    """Um insert começado agora não teria tempo de terminar."""
    writer, inserir, _ = criar_writer(batch_size=1)
    writer._encerrando.set()

    writer.enqueue(TABELA, {"i": 1})
    confirmada = writer.gravar_direto(TABELA, {"i": 2})

    assert confirmada is False
    assert inserir.chamadas == []
    assert writer.metrics()["rows_buffered"] == 2


def test_gravar_direto_confirma_e_sai_do_registro(criar_writer):
    writer, inserir, _ = criar_writer()

    assert writer.gravar_direto(TABELA, {"i": 1}) is True

    assert inserir.chamadas == [(TABELA, [{"i": 1}], {})]
    assert writer._em_voo == {}


def test_gravar_direto_que_falha_vai_uma_vez_a_dlq_propaga_e_sai_do_registro(
    criar_writer,
):
    """Ficar no registro depois da DLQ duplicaria o lote no `stop`."""
    writer, inserir, dlq = criar_writer()
    inserir.erros[TABELA] = RuntimeError("falha sintética")

    with pytest.raises(RuntimeError):
        writer.gravar_direto(TABELA, {"i": 1})

    assert writer._em_voo == {}
    writer.stop()
    assert dlq.chamadas == [(TABELA, [{"i": 1}], "falha sintética")]


def test_insert_que_falha_depois_da_dlq_do_encerramento_nao_grava_de_novo(
    criar_writer,
):
    """O encerramento já levou o lote à DLQ enquanto o insert corria."""
    writer, inserir, dlq = criar_writer(batch_size=100, shutdown_drain_s=0.05)
    entrou, liberar = threading.Event(), threading.Event()

    def _gancho(*_):
        entrou.set()
        liberar.wait(timeout=ESPERA_MAXIMA)

    inserir.gancho = _gancho
    inserir.erros[TABELA] = RuntimeError("fora")
    futuro = writer.executor_de_jobs.submit(writer.gravar_direto, TABELA, {"i": 1})
    assert entrou.wait(timeout=ESPERA_MAXIMA)

    writer.stop()
    liberar.set()

    with pytest.raises(RuntimeError):
        futuro.result(timeout=ESPERA_MAXIMA)
    assert dlq.chamadas == [(TABELA, [{"i": 1}], "encerramento antes da confirmação")]


def test_dlq_indisponivel_no_encerramento_e_contada_como_perda(criar_writer, logs):
    """Sem destino nenhum, o resumo não pode dizer que as linhas estão na DLQ."""
    writer, inserir, _ = criar_writer(batch_size=100)
    inserir.erros[TABELA] = RuntimeError("fora")

    def _dlq_fora(*_):
        raise RuntimeError("DLQ sintética fora")

    writer._persistir_dlq = _dlq_fora
    writer.enqueue(TABELA, {"i": 1})
    writer.enqueue(TABELA, {"i": 2})

    writer.stop()

    criticos = [r["message"] for r in logs if r["level"].name == "CRITICAL"]
    assert any("2 linha(s) sem destino" in mensagem for mensagem in criticos)


def test_expulsa_do_buffer_segue_registrada_ate_a_dlq_aceitar(criar_writer):
    writer, _, _ = criar_writer(batch_size=100, max_buffered_rows=1)
    em_voo_durante, salvas = [], []

    def _persistir(tabela, linhas, erro):
        em_voo_durante.append(len(writer._em_voo))
        if len(em_voo_durante) == 1:
            raise RuntimeError("DLQ sintética fora")
        salvas.extend(linhas)

    writer._persistir_dlq = _persistir
    writer.enqueue(TABELA, {"i": 1})
    with pytest.raises(RuntimeError):
        writer.enqueue(TABELA, {"i": 2})

    writer.stop()

    assert em_voo_durante[0] == 1
    assert salvas == [{"i": 1}]


def test_buffer_travado_no_encerramento_ainda_vai_para_a_dlq(criar_writer, monkeypatch):
    """Quem segura o lock pode ser a própria thread que o sinal interrompeu."""
    monkeypatch.setattr(modulo_bq_writer, "ENTREGA_TIMEOUT_SECONDS", 0.05)
    writer, inserir, dlq = criar_writer(batch_size=100)
    writer.enqueue(TABELA, {"i": 1})

    with _lock_tomado_por_outra_thread(writer._buffer_lock):
        writer.stop()

    assert dlq.linhas_desviadas() == [{"i": 1}]


def test_enqueue_sem_lock_no_encerramento_vai_direto_para_a_dlq(
    criar_writer, monkeypatch
):
    monkeypatch.setattr(modulo_bq_writer, "BUFFER_LOCK_TIMEOUT_SECONDS", 0.05)
    writer, inserir, dlq = criar_writer()
    writer._encerrando.set()

    with _lock_tomado_por_outra_thread(writer._buffer_lock):
        writer.enqueue(TABELA, {"i": 1})

    assert inserir.chamadas == []
    assert dlq.linhas_desviadas() == [{"i": 1}]


def test_backoff_e_interrompido_pelo_encerramento(criar_writer):
    writer, *_ = criar_writer()
    assert writer.esperar_backoff(0.001) is False

    devolvidos = []
    thread = threading.Thread(
        target=lambda: devolvidos.append(writer.esperar_backoff(60)), daemon=True
    )
    thread.start()
    writer.stop()
    thread.join(timeout=ESPERA_MAXIMA)

    assert devolvidos == [True]


def test_start_depois_do_stop_volta_a_operacao_normal(criar_writer):
    writer, inserir, _ = criar_writer()
    writer.stop()

    writer.start()

    assert writer.gravar_direto(TABELA, {"i": 1}) is True


def test_job_devolve_o_resultado_e_a_excecao_a_quem_pediu(criar_writer):
    writer, *_ = criar_writer()

    def _falhar():
        raise ValueError("falha sintética")

    certo = writer.executor_de_jobs.submit(lambda a, b: a + b, 1, b=2)
    errado = writer.executor_de_jobs.submit(_falhar)

    assert certo.result(timeout=ESPERA_MAXIMA) == 3
    with pytest.raises(ValueError):
        errado.result(timeout=ESPERA_MAXIMA)
    assert writer._jobs == {}


def test_job_assumido_que_nao_entrega_no_prazo_e_executado_de_novo(
    criar_writer, monkeypatch
):
    """Worker que assumiu o job e parou antes de entregar a linha (CPU, lock).

    A linha sai duas vezes, o que a entrega ao menos uma vez aceita. Antes, o
    encerramento desistia dela e o worker a punha num buffer que ninguém mais
    esvaziava.
    """
    monkeypatch.setattr(modulo_bq_writer, "ENTREGA_TIMEOUT_SECONDS", 0.05)
    writer, inserir, _ = criar_writer(batch_size=100, shutdown_drain_s=0.05)
    assumiu, liberar = threading.Event(), threading.Event()

    def _lento(linha):
        if not assumiu.is_set():
            assumiu.set()
            liberar.wait(timeout=ESPERA_MAXIMA)
        writer.enqueue(TABELA, linha)

    futuro = writer.executor_de_jobs.submit(_lento, {"i": 1})
    assert assumiu.wait(timeout=ESPERA_MAXIMA)

    writer.stop()
    liberar.set()

    assert inserir.linhas_gravadas() == [{"i": 1}]
    assert futuro.result(timeout=ESPERA_MAXIMA) is None
    assert writer._jobs == {}


def test_job_na_fila_nao_pode_ser_cancelado(criar_writer, insert_preso):
    """Quem desiste de esperar a escrita não pode levar a linha junto."""
    writer, inserir, dlq = criar_writer(
        batch_size=100, max_workers=1, shutdown_drain_s=0.1
    )
    inserir.gancho, entrou = insert_preso
    writer.executor_de_jobs.submit(writer.gravar_direto, TABELA, {"i": 0})
    assert entrou.wait(timeout=ESPERA_MAXIMA)
    na_fila = writer.executor_de_jobs.submit(writer.enqueue, TABELA, {"i": 1})

    assert na_fila.cancel() is False
    writer.stop()

    assert {"i": 1} in inserir.linhas_gravadas()


def test_job_assumido_pelo_encerramento_nao_roda_de_novo_no_worker(criar_writer):
    writer, *_ = criar_writer(max_workers=1, shutdown_drain_s=0.05)
    iniciada, liberar = threading.Event(), threading.Event()
    writer.executor.submit(
        lambda: (iniciada.set(), liberar.wait(timeout=ESPERA_MAXIMA))
    )
    assert iniciada.wait(timeout=ESPERA_MAXIMA)
    pool = writer.executor
    execucoes = []
    writer.executor_de_jobs.submit(execucoes.append, 1)

    writer._executar_pendentes()
    liberar.set()
    pool.shutdown(wait=True)

    assert execucoes == [1]


def test_job_submetido_com_o_pool_ja_fechado_roda_na_hora(criar_writer):
    writer, *_ = criar_writer(batch_size=100)
    writer.executor.shutdown(wait=True)

    futuro = writer.executor_de_jobs.submit(writer.enqueue, TABELA, {"i": 1})

    assert futuro.done()
    assert writer.metrics()["rows_buffered"] == 1


def test_stop_reentrante_volta_na_hora_e_o_primeiro_termina(criar_writer):
    """Segundo sinal: interrompe a thread principal no meio do `stop()`."""
    writer, inserir, _ = criar_writer(batch_size=100, shutdown_timeout_s=ESPERA_MAXIMA)
    delegados = []
    writer._previous_handlers[signal.SIGTERM] = lambda sig, _: delegados.append(sig)
    durante = []

    def _segundo_sinal(*_):
        writer._on_signal(signal.SIGTERM, None)
        writer.stop()
        durante.append(list(delegados))

    inserir.gancho = _segundo_sinal
    writer.enqueue(TABELA, {"i": 1})

    writer._on_signal(signal.SIGTERM, None)

    assert durante == [[]], "o segundo sinal delegou antes de o primeiro terminar"
    assert delegados == [signal.SIGTERM]
    assert inserir.linhas_gravadas() == [{"i": 1}]


def test_resumo_do_encerramento_e_uma_linha_sem_payload(criar_writer, logs):
    writer, inserir, _ = criar_writer(batch_size=100)
    inserir.gancho = lambda _t, linhas, _p: writer.bump("rows_written", len(linhas))
    writer.enqueue(TABELA, {"campo": "valor-sintetico-sigiloso"})

    writer.stop()
    writer.stop()

    mensagens = [registro["message"] for registro in logs]
    resumos = [m for m in mensagens if "Escrita do BigQuery encerrada" in m]
    assert len(resumos) == 1
    assert "1 linha(s) gravada(s), 0 linha(s) na DLQ" in resumos[0]
    assert not any("sigiloso" in m for m in mensagens)


def test_resumo_sem_linhas_so_sai_quando_veio_de_um_sinal(criar_writer, logs):
    """No rollout, prova que o encerramento rodou; no `atexit`, seria ruído."""
    writer, *_ = criar_writer()
    writer._previous_handlers[signal.SIGTERM] = lambda *_: None

    writer.stop()
    assert logs == []

    writer._on_signal(signal.SIGTERM, None)
    (registro,) = logs
    assert "Escrita do BigQuery encerrada" in registro["message"]


def test_encerramento_sob_carga_nao_perde_linha(criar_writer):
    """Invariante inteira: escrita em lote e direta, inserts lentos, falhas, teto."""
    for rodada in range(10):
        writer, inserir, dlq = criar_writer(
            batch_size=4,
            max_buffered_rows=10,
            flush_interval_s=0.002,
            max_workers=3,
            shutdown_drain_s=0.02,
            shutdown_timeout_s=0.5,
        )
        confirmadas = []

        # A falha não grava a DLQ: quem grava é o writer, pelo registro em voo.
        def _inserir(tabela, linhas, _confirmadas=confirmadas, **prazos):
            ids = [linha["i"] for linha in linhas]
            time.sleep(0.001 * (ids[0] % 7))
            if ids[0] % 5 == 0:
                raise RuntimeError("falha sintética")
            _confirmadas.extend(ids)

        writer._inserir = _inserir
        writer.start()
        for i in range(200):
            acao = writer.gravar_direto if i % 9 == 0 else writer.enqueue
            tabela = (TABELA, TABELA_A, TABELA_B)[i % 3]
            writer.executor_de_jobs.submit(acao, tabela, {"i": i})

        writer.stop()

        salvas = set(confirmadas) | {linha["i"] for linha in dlq.linhas_desviadas()}
        assert salvas == set(range(200)), f"rodada {rodada}"


# ---------------------------------------------------------------------------
# Sinais
# ---------------------------------------------------------------------------


def test_install_signal_handlers_instala_em_sigterm_e_sigint(criar_writer):
    """O handler guarda o que havia antes, para delegar a ele depois."""
    writer, *_ = criar_writer()
    anteriores = {}
    for sig in SINAIS:

        def _anterior(signum, frame):
            pass

        anteriores[sig] = _anterior
        signal.signal(sig, _anterior)

    writer.install_signal_handlers()

    for sig in SINAIS:
        assert signal.getsignal(sig) == writer._on_signal
        assert writer._previous_handlers[sig] is anteriores[sig]


def test_install_signal_handlers_e_idempotente(criar_writer):
    """A segunda chamada não pode guardar o próprio handler como "anterior"."""
    writer, *_ = criar_writer()

    def anterior(signum, frame):
        pass

    signal.signal(signal.SIGTERM, anterior)

    writer.install_signal_handlers()
    writer.install_signal_handlers()

    assert signal.getsignal(signal.SIGTERM) == writer._on_signal
    assert writer._previous_handlers[signal.SIGTERM] is anterior


def test_install_signal_handlers_fora_da_main_thread_nao_faz_nada(criar_writer):
    """`signal.signal` só vale na main thread; fora dela o `atexit` é a rede."""
    writer, *_ = criar_writer()
    anteriores = {sig: signal.getsignal(sig) for sig in SINAIS}
    erros = []

    def _instalar():
        try:
            writer.install_signal_handlers()
        except BaseException as exc:
            erros.append(exc)

    thread = threading.Thread(target=_instalar, daemon=True)
    thread.start()
    thread.join(timeout=ESPERA_MAXIMA)

    assert erros == []
    assert {sig: signal.getsignal(sig) for sig in SINAIS} == anteriores
    assert not writer._previous_handlers


def test_segunda_instancia_nao_se_encadeia_sobre_handler_de_outra(criar_writer):
    """Dois writers no mesmo processo não empilham dois flushes no encerramento."""
    primeiro, *_ = criar_writer()
    segundo, *_ = criar_writer()

    primeiro.install_signal_handlers()
    segundo.install_signal_handlers()

    for sig in SINAIS:
        assert signal.getsignal(sig) == primeiro._on_signal


@pytest.mark.parametrize("signum", SINAIS, ids=["SIGTERM", "SIGINT"])
def test_on_signal_drena_o_buffer_e_delega_ao_handler_anterior(criar_writer, signum):
    """O teste que prende o motivo de o handler existir.

    A uvicorn guarda o nosso handler como "anterior", restaura e re-levanta o
    sinal: é aqui que o buffer é drenado, antes de o processo morrer. Só depois
    o controle volta a quem estava antes de nós.
    """
    writer, inserir, _ = criar_writer(batch_size=100)
    ordem = []
    inserir.gancho = lambda *_: ordem.append("flush")
    quadro = object()

    def _anterior(sig, frame):
        ordem.append(("anterior", sig, frame))

    writer._previous_handlers[signum] = _anterior
    writer.enqueue(TABELA, {"i": 1})

    writer._on_signal(signum, quadro)

    assert inserir.linhas_gravadas() == [{"i": 1}]
    assert ordem == ["flush", ("anterior", signum, quadro)]


def test_on_signal_engole_a_falha_do_stop_e_ainda_delega(criar_writer, monkeypatch):
    """Uma exceção aqui roubaria do handler anterior a chance de rodar."""
    writer, *_ = criar_writer()
    chamado = []

    def _explodir():
        raise RuntimeError("falha sintética")

    monkeypatch.setattr(writer, "stop", _explodir)
    writer._previous_handlers[signal.SIGTERM] = lambda sig, frame: chamado.append(sig)

    writer._on_signal(signal.SIGTERM, None)

    assert chamado == [signal.SIGTERM]


def test_on_signal_com_sig_ign_drena_e_nao_faz_mais_nada(
    criar_writer, sinais_interceptados
):
    writer, inserir, _ = criar_writer(batch_size=100)
    writer._previous_handlers[signal.SIGTERM] = signal.SIG_IGN
    writer.enqueue(TABELA, {"i": 1})

    writer._on_signal(signal.SIGTERM, None)

    assert inserir.linhas_gravadas() == [{"i": 1}]
    assert sinais_interceptados == []


@pytest.mark.parametrize("anterior", [signal.SIG_DFL, None], ids=["SIG_DFL", "None"])
def test_on_signal_com_default_restaura_o_default_e_relevanta(
    criar_writer, sinais_interceptados, anterior
):
    """Para o processo morrer com o código de saída que teria sem nós."""
    writer, inserir, _ = criar_writer(batch_size=100)
    writer._previous_handlers[signal.SIGTERM] = anterior
    writer.enqueue(TABELA, {"i": 1})

    writer._on_signal(signal.SIGTERM, None)

    assert inserir.linhas_gravadas() == [{"i": 1}]
    assert sinais_interceptados == [
        ("signal", signal.SIGTERM, signal.SIG_DFL),
        ("raise_signal", signal.SIGTERM),
    ]


# ---------------------------------------------------------------------------
# Métricas
# ---------------------------------------------------------------------------


def test_metricas_de_writer_novo_tem_todas_as_chaves_zeradas(criar_writer):
    writer, *_ = criar_writer()

    metricas = writer.metrics()

    assert set(metricas) == CHAVES_DE_METRICAS
    assert all(metricas[chave] == 0 for chave in CHAVES_DE_METRICAS)
    assert metricas["taxa_agrupamento"] == 0.0


def test_bump_soma_um_por_padrao_e_a_quantidade_informada(criar_writer):
    writer, *_ = criar_writer()

    writer.bump("rows_to_dlq")
    writer.bump("rows_to_dlq", 4)

    assert writer.metrics()["rows_to_dlq"] == 5


def test_bump_concorrente_nao_perde_incremento(criar_writer):
    writer, *_ = criar_writer()
    threads_, por_thread = 8, 500
    largada = threading.Barrier(threads_)

    def _incrementar():
        largada.wait(timeout=ESPERA_MAXIMA)
        for _ in range(por_thread):
            writer.bump("rows_written")

    threads = [
        threading.Thread(target=_incrementar, daemon=True) for _ in range(threads_)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=ESPERA_MAXIMA)
        assert not thread.is_alive()

    assert writer.metrics()["rows_written"] == threads_ * por_thread


def test_bump_com_lock_tomado_desiste_da_contagem_em_vez_de_travar(
    criar_writer, monkeypatch
):
    """Perder uma contagem é melhor que travar o flush dentro do handler de sinal."""
    monkeypatch.setattr(modulo_bq_writer, "METRICS_LOCK_TIMEOUT_SECONDS", 0.05)
    writer, *_ = criar_writer()

    with _lock_tomado_por_outra_thread(writer._counters_lock):
        writer.bump("insert_calls")

    assert writer.metrics()["insert_calls"] == 0


def test_taxa_de_agrupamento_e_linhas_por_chamada_com_duas_casas(criar_writer):
    """É o critério de aceite do CHATR-118 em um número; sem chamada, 0.0."""
    writer, *_ = criar_writer()

    writer.bump("rows_written", 7)
    assert writer.metrics()["taxa_agrupamento"] == 0.0

    writer.bump("insert_calls", 3)
    assert writer.metrics()["taxa_agrupamento"] == 2.33


def test_metricas_contam_linhas_e_tabelas_no_buffer(criar_writer):
    """`tables_buffered` conta tabelas com linha, não tabelas já vistas."""
    writer, *_ = criar_writer(batch_size=100)
    writer.enqueue(TABELA_A, {"i": 1})
    writer.enqueue(TABELA_A, {"i": 2})
    writer.enqueue(TABELA_B, {"i": 3})

    metricas = writer.metrics()
    assert (metricas["rows_buffered"], metricas["tables_buffered"]) == (3, 2)

    writer.flush(TABELA_A)

    metricas = writer.metrics()
    assert (metricas["rows_buffered"], metricas["tables_buffered"]) == (1, 1)


def test_metricas_com_buffer_travado_devolvem_none_e_nao_zero(
    criar_writer, monkeypatch
):
    """`None` e não `0`: quem lê não pode concluir que não há linha parada.

    `metrics()` roda na event loop (`/health/detail`); o prazo curto impede que
    contenção do buffer pendure a rota de diagnóstico.
    """
    monkeypatch.setattr(modulo_bq_writer, "METRICS_LOCK_TIMEOUT_SECONDS", 0.05)
    writer, *_ = criar_writer(batch_size=100)
    writer.enqueue(TABELA, {"i": 1})

    with _lock_tomado_por_outra_thread(writer._buffer_lock):
        metricas = writer.metrics()

    assert metricas["rows_buffered"] is None
    assert metricas["tables_buffered"] is None
    assert metricas["rows_enqueued"] == 1
    assert set(metricas) == CHAVES_DE_METRICAS
