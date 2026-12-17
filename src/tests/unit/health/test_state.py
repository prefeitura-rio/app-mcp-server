"""Testes de `src/health/state.py` — readiness dependente de dependência.

`evaluate_readiness()` combina o flag trivial de processo com uma sondagem
LIMITADA no tempo do Redis (a única dependência sem fallback em produção).
As garantias centrais:

- processo ainda subindo reprova sem gastar uma sondagem de Redis;
- Redis saudável libera tráfego; Redis indisponível reprova o pod;
- a sondagem nunca trava o probe: um Redis lento é cortado no teto
  configurado, não esperado até o fim;
- ambiente local (que não usa Redis como backend de estado) nunca sonda;
- nada aqui aciona o setup de tracing/métricas OTel — a leitura de
  readiness é independente da disponibilidade do coletor SigNoz.
"""

import asyncio
import sys
import time
import types
from unittest.mock import AsyncMock

import pytest

from src.health import state
from src.health.models import HealthCheckError


@pytest.fixture(autouse=True)
def _restore_ready_state():
    original = state.is_ready()
    yield
    state.set_ready(original)


# --------------------------------------------------------------------------
# ReadinessState e uptime (CHATR-150)
# --------------------------------------------------------------------------


def test_readiness_state_nasce_nao_pronto():
    assert state.ReadinessState().is_ready() is False


def test_readiness_state_alterna_entre_pronto_e_nao_pronto():
    estado = state.ReadinessState()

    estado.set_ready(True)
    assert estado.is_ready() is True

    estado.set_ready(False)
    assert estado.is_ready() is False


def test_instancias_de_readiness_nao_compartilham_estado():
    pronta = state.ReadinessState()
    intacta = state.ReadinessState()

    pronta.set_ready(True)

    assert intacta.is_ready() is False


def test_set_ready_grava_na_instancia_do_contexto(app_context):
    assert state.is_ready() is False

    state.set_ready(True)

    assert app_context.get_readiness().is_ready() is True
    assert state.is_ready() is True


def test_contexto_novo_nao_herda_a_prontidao_do_anterior(app_context):
    """O que o `global _ready` não conseguia: um contexto novo começa limpo."""
    from src.context import AppContext, set_app_context

    state.set_ready(True)

    novo = AppContext()
    anterior = set_app_context(novo)
    try:
        assert state.is_ready() is False
    finally:
        set_app_context(anterior)

    assert state.is_ready() is True


def test_uptime_parte_do_started_at_do_contexto(app_context):
    """Não é o tempo desde o import do módulo: sai do `started_at` do contexto."""
    app_context.started_at = time.monotonic() - 120

    assert 120 <= state.uptime_seconds() < 125


def test_uptime_segue_o_contexto_vigente(app_context):
    from src.context import AppContext, set_app_context

    app_context.started_at = time.monotonic() - 3600
    assert state.uptime_seconds() >= 3600

    anterior = set_app_context(AppContext())
    try:
        assert state.uptime_seconds() < 5
    finally:
        set_app_context(anterior)


@pytest.fixture
def fake_env_prod(monkeypatch):
    env = types.SimpleNamespace(IS_LOCAL=False)
    monkeypatch.setattr(sys.modules["src.config"], "env", env, raising=False)
    monkeypatch.setitem(sys.modules, "src.config.env", env)
    return env


@pytest.fixture
def fake_env_local(monkeypatch):
    env = types.SimpleNamespace(IS_LOCAL=True)
    monkeypatch.setattr(sys.modules["src.config"], "env", env, raising=False)
    monkeypatch.setitem(sys.modules, "src.config.env", env)
    return env


def _install_fake_check_redis(monkeypatch, fn):
    fake_checks = types.ModuleType("src.health.checks")
    fake_checks.make_redis_check = lambda: fn
    monkeypatch.setitem(sys.modules, "src.health.checks", fake_checks)


@pytest.mark.asyncio
async def test_processo_nao_pronto_reprova_sem_gastar_sondagem_de_redis(
    fake_env_prod, monkeypatch
):
    state.set_ready(False)
    chamadas = []

    async def check_redis():
        chamadas.append(1)

    _install_fake_check_redis(monkeypatch, check_redis)

    ok, reason = await state.evaluate_readiness()

    assert (ok, reason) == (False, state.REASON_STARTING)
    assert chamadas == []


@pytest.mark.asyncio
async def test_ambiente_local_libera_trafego_sem_sondar_redis(fake_env_local):
    state.set_ready(True)

    ok, reason = await state.evaluate_readiness()

    assert (ok, reason) == (True, None)


@pytest.mark.asyncio
async def test_redis_saudavel_libera_trafego(fake_env_prod, monkeypatch):
    state.set_ready(True)

    async def check_redis():
        from src.health.models import CheckStatus

        return CheckStatus.UP

    _install_fake_check_redis(monkeypatch, check_redis)

    ok, reason = await state.evaluate_readiness()

    assert (ok, reason) == (True, None)


@pytest.mark.asyncio
async def test_redis_indisponivel_reprova_o_pod(fake_env_prod, monkeypatch):
    state.set_ready(True)

    async def check_redis():
        raise HealthCheckError("ping sem resposta")

    _install_fake_check_redis(monkeypatch, check_redis)

    ok, reason = await state.evaluate_readiness()

    assert (ok, reason) == (False, state.REASON_REDIS_UNAVAILABLE)


@pytest.mark.asyncio
async def test_checagem_de_redis_e_cortada_no_teto_configurado(
    fake_env_prod, monkeypatch
):
    state.set_ready(True)
    monkeypatch.setattr(state, "READINESS_REDIS_TIMEOUT_S", 0.05)

    async def check_redis():
        await asyncio.sleep(10)
        from src.health.models import CheckStatus

        return CheckStatus.UP

    _install_fake_check_redis(monkeypatch, check_redis)

    started = time.monotonic()
    ok, reason = await state.evaluate_readiness()
    elapsed = time.monotonic() - started

    assert (ok, reason) == (False, state.REASON_REDIS_UNAVAILABLE)
    assert elapsed < 1.0, "uma sondagem lenta não pode travar o probe de readiness"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend_responde", "esperado"),
    [
        (True, (True, None)),
        (False, (False, state.REASON_REDIS_UNAVAILABLE)),
    ],
)
async def test_readiness_sonda_o_backend_redis_do_contexto(
    fake_env_prod, app_context, backend_responde, esperado
):
    """Sem fake de `check_redis`: a readiness passa pela mesma closure do
    `/health/detail` e lê o backend do `AppContext` no momento da chamada."""
    state.set_ready(True)
    backend = types.SimpleNamespace(
        health_check=AsyncMock(return_value=backend_responde)
    )
    app_context.redis_backend = backend

    assert await state.evaluate_readiness() == esperado
    backend.health_check.assert_awaited_once()


def test_motivos_expostos_sao_um_conjunto_fechado_e_nao_sensivel():
    assert state.REASON_STARTING == "starting"
    assert state.REASON_REDIS_UNAVAILABLE == "redis_unavailable"


@pytest.mark.asyncio
async def test_readiness_nunca_aciona_setup_de_tracing_otel(fake_env_prod, monkeypatch):
    """Readiness precisa continuar correta mesmo com o coletor OTel fora do
    ar. A prova mais forte disso: o caminho de readiness nem chama o setup
    de tracing/métricas, então a disponibilidade do coletor SigNoz é
    irrelevante para o resultado — não apenas "tolerada"."""
    import src.observability.tracing as tracing

    def _explode():
        raise AssertionError("readiness não deveria acionar o setup de tracing/OTel")

    monkeypatch.setattr(tracing, "setup_tracing", _explode)

    state.set_ready(True)

    async def check_redis():
        from src.health.models import CheckStatus

        return CheckStatus.UP

    _install_fake_check_redis(monkeypatch, check_redis)

    ok, reason = await state.evaluate_readiness()

    assert (ok, reason) == (True, None)
