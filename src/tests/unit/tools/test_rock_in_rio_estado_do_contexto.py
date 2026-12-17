"""Estado do line-up do Rock in Rio no `AppContext` (CHATR-498, 147c).

Antes, o cache de processo, o veredito do último ciclo, a configuração já
resolvida e a trava da carga fria eram variáveis de módulo (com `global`). Agora
formam um `RockInRioState` pendurado no contexto, e o que se protege aqui é o
que essa mudança podia perder:

- a trava continua funcionando quando o event loop muda (o caso que motivou o
  antigo `_lock_loop`) e continua serializando dentro de um mesmo loop;
- o estado é do contexto: um contexto novo começa vazio, e o que o ciclo grava
  é o que o check de health lê, sem vazar para outro contexto.

A suíte de comportamento do cache (teto de idade, fallback, alertas) segue em
`test_rock_in_rio_cache.py`.
"""

import asyncio
import threading

import pytest

from src.context import AppContext, get_app_context, set_app_context
from src.tools.rock_in_rio import cache as cache_mod
from src.tools.rock_in_rio import estado
from src.tools.rock_in_rio.cache import obter_lineup, resetar_cache
from src.tools.rock_in_rio.estado import RockInRioState
from src.tools.rock_in_rio.scraper import Show

SHOW = Show(
    data="2026-09-04",
    dia_slug="04-set",
    palco="Palco Mundo",
    artista="FOO FIGHTERS",
    slug="foo-fighters",
    url="https://rockinrio.com/rio/pt-br/line-up/foo-fighters/",
)


@pytest.fixture(autouse=True)
def _sem_redis(monkeypatch):
    """O que está sob teste é o estado em memória; Redis fica de fora."""

    async def _vazio():
        return None

    async def _ignora(_registro):
        return None

    monkeypatch.setattr(cache_mod, "_ler_redis", _vazio)
    monkeypatch.setattr(cache_mod, "_gravar_redis", _ignora)


class _Fonte:
    def __init__(self):
        self.chamadas = 0

    async def __call__(self):
        self.chamadas += 1
        return [SHOW]


# ---------------------------------------------------------------------------
# O estado é do contexto
# ---------------------------------------------------------------------------


def test_o_contexto_nasce_sem_o_estado_e_o_cria_na_primeira_chamada():
    """`create_app()` roda no import: nada é montado antes de alguém pedir."""
    ctx = AppContext()
    assert ctx.rock_in_rio is None

    state = ctx.get_rock_in_rio()

    assert isinstance(state, RockInRioState)
    assert ctx.rock_in_rio is state
    assert ctx.get_rock_in_rio() is state


def test_estado_novo_comeca_vazio():
    state = AppContext().get_rock_in_rio()

    assert state.memoria is None
    assert state.ultimo is None
    assert state.config_cache == {}


def test_threads_concorrentes_recebem_o_mesmo_estado():
    """A criação preguiçosa é serializada: duas instâncias perderiam escritas."""
    ctx = AppContext()
    barreira = threading.Barrier(8)
    recebidos = []

    def _pedir():
        barreira.wait()
        recebidos.append(ctx.get_rock_in_rio())

    threads = [threading.Thread(target=_pedir) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(recebidos) == 8
    assert all(state is recebidos[0] for state in recebidos)


@pytest.mark.asyncio
async def test_cada_contexto_tem_o_seu_cache_e_o_seu_veredito(monkeypatch):
    """Contexto novo = cache frio e sem veredito, sem herdar do anterior."""
    fonte = _Fonte()
    monkeypatch.setattr(cache_mod, "buscar_lineup", fonte)

    await obter_lineup()
    primeiro = get_app_context().get_rock_in_rio()
    memoria_1, ultimo_1 = primeiro.memoria, primeiro.ultimo
    assert memoria_1 is not None
    assert ultimo_1 is not None
    assert estado.ultimo_resultado() is ultimo_1

    set_app_context(AppContext())
    segundo = get_app_context().get_rock_in_rio()

    assert segundo is not primeiro
    assert segundo.memoria is None
    assert estado.ultimo_resultado() is None

    recarregado = await obter_lineup()

    assert recarregado.origem == "site"
    assert fonte.chamadas == 2
    # E o contexto anterior segue com o que tinha.
    assert primeiro.memoria is memoria_1
    assert primeiro.ultimo is ultimo_1
    assert segundo.memoria is not memoria_1


@pytest.mark.asyncio
async def test_leituras_e_escritas_resolvem_o_contexto_na_chamada(
    monkeypatch, app_context
):
    """Trocar o holder no meio da vida do processo troca o estado visível.

    É o motivo de `create_app()` (import) não poder capturar o contexto: o
    lifespan instala outro depois, e o que vale é o vigente na chamada.
    """
    monkeypatch.setattr(cache_mod, "buscar_lineup", _Fonte())
    await obter_lineup()
    assert app_context.get_rock_in_rio().memoria is not None

    outro = AppContext()
    set_app_context(outro)

    assert estado.ultimo_resultado() is None
    estado.registrar_falha(falha=estado.FALHA_FONTE, detalhe="X")
    assert outro.get_rock_in_rio().ultimo.falha == estado.FALHA_FONTE
    assert app_context.get_rock_in_rio().ultimo.sucesso is True


def test_resetar_cache_limpa_memoria_configuracao_e_veredito(app_context):
    state = app_context.get_rock_in_rio()
    state.memoria = {"gerado_em_epoch": 1.0, "shows": []}
    state.config_cache["ROCK_IN_RIO_MAX_IDADE_S"] = 10.0
    estado.registrar_sucesso(atracoes=1, palcos=1)

    resetar_cache()

    assert state.memoria is None
    assert state.config_cache == {}
    assert state.ultimo is None


def test_configuracao_resolvida_fica_no_estado_do_contexto(monkeypatch, app_context):
    monkeypatch.setenv("ROCK_IN_RIO_MAX_IDADE_S", "600")

    assert cache_mod.max_idade_s() == 600.0
    assert app_context.get_rock_in_rio().config_cache == {
        "ROCK_IN_RIO_MAX_IDADE_S": 600.0
    }

    # Contexto novo: o valor memorizado não vai junto, e o ambiente é relido.
    monkeypatch.setenv("ROCK_IN_RIO_MAX_IDADE_S", "900")
    set_app_context(AppContext())

    assert cache_mod.max_idade_s() == 900.0


# ---------------------------------------------------------------------------
# Trava por event loop
# ---------------------------------------------------------------------------


async def _disputar(state: RockInRioState):
    """Duas corrotinas disputam a trava; devolve a trava e a ordem observada.

    A segunda precisa esperar a primeira, que é o que prende o `asyncio.Lock`
    ao loop (em `acquire` sem disputa ele nem chega a tocar no loop).
    """
    lock = state.lock_do_loop()
    ordem = []

    async def secao(nome):
        async with lock:
            ordem.append(f"{nome}:entrou")
            await asyncio.sleep(0.01)
            ordem.append(f"{nome}:saiu")

    await asyncio.gather(secao("a"), secao("b"))
    return lock, ordem


def test_trava_funciona_em_dois_event_loops_em_sequencia(app_context):
    """O caso que motivou o `_lock_loop` do código antigo.

    `asyncio.Lock` se prende ao loop em que disputou a vez pela primeira vez.
    Uma trava única de processo, reaproveitada no loop seguinte, estoura com
    `RuntimeError: ... is bound to a different event loop` — e é o que a suíte
    de testes (um loop por teste) e qualquer reinício de loop provocariam.
    """
    state = app_context.get_rock_in_rio()

    lock_1, ordem_1 = asyncio.run(_disputar(state))
    lock_2, ordem_2 = asyncio.run(_disputar(state))

    esperado = ["a:entrou", "a:saiu", "b:entrou", "b:saiu"]
    assert ordem_1 == esperado
    assert ordem_2 == esperado
    assert lock_1 is not lock_2


@pytest.mark.asyncio
async def test_trava_do_mesmo_loop_e_sempre_a_mesma(app_context):
    state = app_context.get_rock_in_rio()

    assert state.lock_do_loop() is state.lock_do_loop()


@pytest.mark.asyncio
async def test_trava_serializa_corrotinas_concorrentes_no_mesmo_loop(app_context):
    state = app_context.get_rock_in_rio()
    dentro = 0
    maximo = 0

    async def secao():
        nonlocal dentro, maximo
        async with state.lock_do_loop():
            dentro += 1
            maximo = max(maximo, dentro)
            await asyncio.sleep(0.005)
            dentro -= 1

    await asyncio.gather(*(secao() for _ in range(6)))

    assert maximo == 1


def test_trava_de_loop_fechado_e_descartada(app_context):
    """Um loop que morreu não deixa trava (nem referência a si) para trás."""
    state = app_context.get_rock_in_rio()

    asyncio.run(_disputar(state))
    asyncio.run(_disputar(state))
    asyncio.run(_disputar(state))

    assert len(state._locks) == 1


def test_loops_em_threads_diferentes_tem_travas_proprias(app_context):
    """Dois loops vivos ao mesmo tempo não compartilham a mesma `asyncio.Lock`."""
    state = app_context.get_rock_in_rio()
    travas = []
    barreira = threading.Barrier(2)

    def _rodar():
        async def _pegar():
            travas.append(state.lock_do_loop())
            # Mantém os dois loops vivos até ambos terem pedido a trava.
            await asyncio.get_running_loop().run_in_executor(None, barreira.wait, 5)

        asyncio.run(_pegar())

    threads = [threading.Thread(target=_rodar) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(travas) == 2
    assert travas[0] is not travas[1]


@pytest.mark.asyncio
async def test_obter_lineup_usa_a_trava_do_contexto(monkeypatch, app_context):
    """Cache frio com chamadas concorrentes: uma ida à fonte, trava do estado."""
    state = app_context.get_rock_in_rio()
    pedidas = []
    original = state.lock_do_loop

    def _espiar():
        lock = original()
        pedidas.append(lock)
        return lock

    monkeypatch.setattr(state, "lock_do_loop", _espiar)

    class _Lenta(_Fonte):
        async def __call__(self):
            self.chamadas += 1
            await asyncio.sleep(0.02)
            return [SHOW]

    fonte = _Lenta()
    monkeypatch.setattr(cache_mod, "buscar_lineup", fonte)

    await asyncio.gather(*(obter_lineup() for _ in range(4)))

    assert fonte.chamadas == 1
    assert len(pedidas) == 4
    assert all(lock is pedidas[0] for lock in pedidas)
