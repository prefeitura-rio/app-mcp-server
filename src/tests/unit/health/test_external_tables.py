"""Testes da sonda de tabelas externas (src/health/external_tables.py).

O ponto central coberto aqui é o contrato que separa este módulo de
`checks.py`: a sondagem faz I/O num laço de background e o check só lê o
veredito já calculado.

O veredito mora numa instância de `ExternalTablesProbe` (CHATR-150): cada teste
cria a sua, vazia, então não há estado de módulo para zerar entre um teste e
outro.
"""

import asyncio
import sys
import types
from unittest.mock import AsyncMock

import pytest

from src.health import checks, external_tables
from src.health.models import CheckStatus, HealthCheckError

TABELA = external_tables.EXTERNAL_TABLES[0]

# Trecho da mensagem real do BigQuery quando a planilha some. Serve de
# sentinela: o ID não pode vazar para a resposta pública.
ERRO_REAL_DO_BIGQUERY = (
    "400 Error while reading table: rj-iplanrio.plus_codes.equipamentos_instrucoes, "
    "error message: Spreadsheet not found. "
    "File: 1VPnJSf9puDgZ-Ed9MRkpe3Jy38nKxGLp7O9-ydAdm98"
)


@pytest.fixture
def sonda():
    """Sonda nova e vazia, como a de um `AppContext` recém-criado."""
    return external_tables.ExternalTablesProbe()


@pytest.fixture
def sem_alerta(monkeypatch):
    """Neutraliza o error interceptor e devolve as chamadas registradas."""
    enviados = []

    async def fake_send_general_error(**kwargs):
        enviados.append(kwargs)
        return True

    fake_module = types.ModuleType("src.utils.error_interceptor")
    fake_module.send_general_error = fake_send_general_error
    monkeypatch.setitem(sys.modules, "src.utils.error_interceptor", fake_module)
    return enviados


def _fake_bigquery(monkeypatch, erro=None):
    """Substitui a query real por um stub que responde ou levanta."""

    def fake_probe(table):
        if erro is not None:
            raise erro

    monkeypatch.setattr(external_tables, "_probe_table", fake_probe)


# --------------------------------------------------------------------------
# ExternalTablesProbe.probe
# --------------------------------------------------------------------------


def test_sonda_nova_nao_tem_veredito(sonda):
    assert sonda.last_result() is None
    assert sonda.seconds_since_last_probe() is None


@pytest.mark.asyncio
async def test_probe_bem_sucedido_registra_veredito_limpo(sonda, monkeypatch):
    _fake_bigquery(monkeypatch)

    resultado = await sonda.probe()

    assert resultado == {TABELA: None}
    assert sonda.last_result() == {TABELA: None}
    assert sonda.seconds_since_last_probe() is not None


@pytest.mark.asyncio
async def test_veredito_e_da_instancia_e_nao_do_modulo(monkeypatch):
    """Duas sondas não compartilham veredito (o que `reset_state()` remendava)."""
    _fake_bigquery(monkeypatch)
    sondada = external_tables.ExternalTablesProbe()
    intacta = external_tables.ExternalTablesProbe()

    await sondada.probe()

    assert sondada.last_result() == {TABELA: None}
    assert intacta.last_result() is None


@pytest.mark.asyncio
async def test_probe_com_falha_guarda_apenas_o_nome_da_classe(sonda, monkeypatch):
    _fake_bigquery(monkeypatch, erro=RuntimeError(ERRO_REAL_DO_BIGQUERY))

    resultado = await sonda.probe()

    assert resultado == {TABELA: "RuntimeError"}
    # O ID da planilha fica no log, nunca no veredito.
    assert "1VPnJSf9" not in str(resultado)


@pytest.mark.asyncio
async def test_probe_usa_o_executor_e_nao_bloqueia_o_loop(sonda, monkeypatch):
    """O cliente do BigQuery é síncrono; o probe precisa sair do event loop."""
    chamadas = []
    loop = asyncio.get_running_loop()
    original = loop.run_in_executor

    def espiao(executor, func, *args):
        chamadas.append(func)
        return original(executor, func, *args)

    monkeypatch.setattr(loop, "run_in_executor", espiao)
    _fake_bigquery(monkeypatch)

    await sonda.probe()

    assert len(chamadas) == len(external_tables.EXTERNAL_TABLES)


# --------------------------------------------------------------------------
# check_external_tables (leitura do veredito, sem I/O)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_antes_do_primeiro_probe_e_skipped(sonda):
    # Ausência de sondagem não é falha: o pod acabou de subir.
    assert await checks.check_external_tables(sonda) is CheckStatus.SKIPPED


@pytest.mark.asyncio
async def test_check_com_veredito_limpo_vira_up(sonda, monkeypatch):
    _fake_bigquery(monkeypatch)
    await sonda.probe()

    assert await checks.check_external_tables(sonda) is CheckStatus.UP


@pytest.mark.asyncio
async def test_check_com_falha_expoe_so_o_nome_curto_da_tabela(sonda, monkeypatch):
    _fake_bigquery(monkeypatch, erro=RuntimeError(ERRO_REAL_DO_BIGQUERY))
    await sonda.probe()

    with pytest.raises(HealthCheckError) as exc_info:
        await checks.check_external_tables(sonda)

    mensagem = str(exc_info.value)
    assert "equipamentos_instrucoes" in mensagem
    # `/health/detail` é público: nem ID de planilha nem projeto/dataset.
    assert "1VPnJSf9" not in mensagem
    assert "rj-iplanrio" not in mensagem


@pytest.mark.asyncio
async def test_check_nao_faz_io(sonda, monkeypatch):
    """O check lê memória; se sondasse, quebraria o teto de tempo da rodada."""

    def nao_deve_ser_chamado(table):
        raise AssertionError("o check não pode sondar o BigQuery")

    _fake_bigquery(monkeypatch)
    await sonda.probe()
    monkeypatch.setattr(external_tables, "_probe_table", nao_deve_ser_chamado)

    assert await checks.check_external_tables(sonda) is CheckStatus.UP


# --------------------------------------------------------------------------
# Closure do check e instância do AppContext (CHATR-150)
# --------------------------------------------------------------------------


def test_contexto_devolve_sempre_a_mesma_sonda(app_context):
    sonda = app_context.get_external_tables_probe()

    assert isinstance(sonda, external_tables.ExternalTablesProbe)
    assert app_context.get_external_tables_probe() is sonda


@pytest.mark.asyncio
async def test_contexto_novo_comeca_com_sonda_vazia(app_context, monkeypatch):
    """Substitui o `reset_state()`: um contexto novo não herda o veredito."""
    from src.context import AppContext

    _fake_bigquery(monkeypatch)
    await app_context.get_external_tables_probe().probe()
    assert app_context.get_external_tables_probe().last_result() == {TABELA: None}

    assert AppContext().get_external_tables_probe().last_result() is None


@pytest.mark.asyncio
async def test_closure_le_o_veredito_da_sonda_do_contexto(app_context, monkeypatch):
    _fake_bigquery(monkeypatch)
    check = checks.make_external_tables_check()
    assert await check() is CheckStatus.SKIPPED

    await app_context.get_external_tables_probe().probe()

    assert await check() is CheckStatus.UP


@pytest.mark.asyncio
async def test_closure_resolve_o_contexto_na_chamada_e_nao_no_registro(monkeypatch):
    """`create_app()` registra o check no import, antes do lifespan.

    O lifespan então instala o `AppContext` do processo; a closure criada antes
    disso tem de enxergar a sonda do contexto novo, que é a que o laço alimenta.
    """
    from src.context import AppContext, set_app_context

    _fake_bigquery(monkeypatch, erro=RuntimeError(ERRO_REAL_DO_BIGQUERY))
    check = checks.make_external_tables_check()

    contexto_do_lifespan = AppContext()
    anterior = set_app_context(contexto_do_lifespan)
    try:
        await contexto_do_lifespan.get_external_tables_probe().probe()
        with pytest.raises(HealthCheckError):
            await check()
    finally:
        set_app_context(anterior)


# --------------------------------------------------------------------------
# Alerta na transição
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alerta_dispara_na_virada_up_para_down(sem_alerta):
    await external_tables._alert_transition({TABELA: None}, {TABELA: "RuntimeError"})

    assert len(sem_alerta) == 1
    assert TABELA in sem_alerta[0]["error_message"]
    assert sem_alerta[0]["error_type"] == "ExternalTableUnavailable"


@pytest.mark.asyncio
async def test_alerta_nao_repete_enquanto_a_falha_persiste(sem_alerta):
    # Sem isto, uma planilha fora do ar geraria um report a cada ciclo.
    await external_tables._alert_transition(
        {TABELA: "RuntimeError"}, {TABELA: "RuntimeError"}
    )

    assert sem_alerta == []


@pytest.mark.asyncio
async def test_primeira_sondagem_ja_falha_dispara_alerta(sem_alerta):
    # `previous is None` = pod recém-iniciado com a tabela já quebrada.
    await external_tables._alert_transition(None, {TABELA: "RuntimeError"})

    assert len(sem_alerta) == 1


@pytest.mark.asyncio
async def test_recuperacao_nao_dispara_alerta(sem_alerta):
    await external_tables._alert_transition({TABELA: "RuntimeError"}, {TABELA: None})

    assert sem_alerta == []


# --------------------------------------------------------------------------
# Laço de background
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_laco_sobrevive_a_um_ciclo_com_excecao(sonda, monkeypatch, sem_alerta):
    """Um ciclo ruim não pode congelar o veredito para sempre."""
    ciclos = []

    async def probe_instavel():
        ciclos.append(len(ciclos))
        if len(ciclos) == 1:
            raise RuntimeError("falha inesperada dentro do probe")
        return {TABELA: None}

    monkeypatch.setattr(sonda, "probe", probe_instavel)
    monkeypatch.setattr(external_tables, "_probe_interval_s", lambda: 0)

    task = asyncio.create_task(sonda.run_loop())
    while len(ciclos) < 3:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(ciclos) >= 3


@pytest.mark.asyncio
async def test_laco_pode_ser_cancelado(sonda, monkeypatch):
    monkeypatch.setattr(sonda, "probe", AsyncMock(return_value={TABELA: None}))
    monkeypatch.setattr(external_tables, "_alert_transition", AsyncMock())
    monkeypatch.setattr(external_tables, "_probe_interval_s", lambda: 3600)

    task = asyncio.create_task(sonda.run_loop())
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_laco_alimenta_o_veredito_que_o_check_le(sonda, monkeypatch, sem_alerta):
    """O laço e o check falam da mesma instância: o ciclo do laço vira veredito."""
    _fake_bigquery(monkeypatch, erro=RuntimeError(ERRO_REAL_DO_BIGQUERY))
    monkeypatch.setattr(external_tables, "_probe_interval_s", lambda: 3600)

    task = asyncio.create_task(sonda.run_loop())
    while sonda.last_result() is None:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sonda.last_result() == {TABELA: "RuntimeError"}
    with pytest.raises(HealthCheckError):
        await checks.check_external_tables(sonda)
    # A primeira sondagem já falha: é a virada que dispara o alerta.
    assert len(sem_alerta) == 1


# --------------------------------------------------------------------------
# Intervalo configurável
# --------------------------------------------------------------------------


def test_intervalo_invalido_cai_no_padrao(monkeypatch):
    monkeypatch.setenv("EXTERNAL_TABLES_PROBE_INTERVAL_S", "nao-e-numero")

    assert external_tables._probe_interval_s() == (
        external_tables.DEFAULT_PROBE_INTERVAL_S
    )


def test_intervalo_curto_demais_e_elevado(monkeypatch):
    # Cada ciclo lê a planilha inteira; sondar de segundo em segundo viraria
    # carga contínua no BigQuery.
    monkeypatch.setenv("EXTERNAL_TABLES_PROBE_INTERVAL_S", "1")

    assert external_tables._probe_interval_s() == 10.0


def test_intervalo_valido_e_respeitado(monkeypatch):
    monkeypatch.setenv("EXTERNAL_TABLES_PROBE_INTERVAL_S", "60")

    assert external_tables._probe_interval_s() == 60.0


# --------------------------------------------------------------------------
# Registro
# --------------------------------------------------------------------------


def test_registro_em_producao_inclui_external_tables(monkeypatch):
    from src.health.registry import HealthRegistry

    env = types.SimpleNamespace(
        IS_LOCAL=False, KEYCLOAK_JWKS_URI="", KEYCLOAK_ISSUER=""
    )
    monkeypatch.setattr(sys.modules["src.config"], "env", env, raising=False)
    monkeypatch.setitem(sys.modules, "src.config.env", env)

    registry = HealthRegistry()
    mcp = types.SimpleNamespace(get_tools=AsyncMock(return_value={"t": 1}))
    checks.register_default_checks(mcp, registry)

    assert "external_tables" in registry.names


def test_registro_local_omite_external_tables(monkeypatch):
    from src.health.registry import HealthRegistry

    env = types.SimpleNamespace(IS_LOCAL=True, KEYCLOAK_JWKS_URI="", KEYCLOAK_ISSUER="")
    monkeypatch.setattr(sys.modules["src.config"], "env", env, raising=False)
    monkeypatch.setitem(sys.modules, "src.config.env", env)

    registry = HealthRegistry()
    mcp = types.SimpleNamespace(get_tools=AsyncMock(return_value={"t": 1}))
    checks.register_default_checks(mcp, registry)

    assert "external_tables" not in registry.names
