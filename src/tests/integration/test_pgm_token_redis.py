"""Cache do token da PGM contra um Redis de verdade (CHATR-496).

Os testes unitários (`test_pgm_token_chatr496.py`) usam um Redis dublê. Aqui o
Redis é real, e o que se verifica é o que o dublê não prova: que o TTL chega
ao servidor, que o `SET NX` do lock com expiração funciona, que só uma de
várias chamadas simultâneas pede o token e que o lock some no fim.

O CI sobe `redis:7-alpine` como service; localmente basta um Redis em
`REDIS_URL`. Sem Redis alcançável, o módulo inteiro é pulado. Dados sintéticos.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio

from src.config import env
from src.context import get_app_context
from src.tools import pgm_token

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# Namespace exclusivo desta execução: limpa só o que ele mesmo criou.
PREFIXO = f"it_pgm_token_{uuid.uuid4().hex[:8]}"
CONSUMIDOR = "consultar-dividas-contribuinte"
TOKEN = "tokenSinteticoDaPgmCcc333"


def _redis_alcancavel() -> bool:
    try:
        import redis as redis_sync

        redis_sync.Redis.from_url(
            REDIS_URL, socket_connect_timeout=1, socket_timeout=1
        ).ping()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _redis_alcancavel(), reason=f"Redis não alcançável em {REDIS_URL}"
)


@pytest_asyncio.fixture
async def redis(monkeypatch):
    """O cliente do processo, obtido pelo `_cliente_redis` de verdade: se ele
    deixar de achar o Redis, o cache para em silêncio e só aqui se vê."""
    ctx = get_app_context()
    monkeypatch.setattr(ctx, "redis_async", None)
    monkeypatch.setattr(env, "REDIS_URL", REDIS_URL)
    monkeypatch.setattr(pgm_token, "PREFIXO", PREFIXO)

    cliente = await pgm_token._cliente_redis()
    assert cliente is not None
    yield cliente
    chaves = [c async for c in cliente.scan_iter(match=f"{PREFIXO}*")]
    if chaves:
        await cliente.delete(*chaves)
    await cliente.aclose()


@pytest.mark.asyncio
async def test_token_gravado_com_ttl_no_servidor_e_lock_removido(redis):
    async def buscar():
        return {"access_token": TOKEN, "expires_in": 3599}

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)

    chave = f"{PREFIXO}:{CONSUMIDOR}"
    assert await redis.get(chave) == TOKEN
    ttl = await redis.ttl(chave)
    assert 3599 - pgm_token.MARGEM_S - 5 <= ttl <= 3599 - pgm_token.MARGEM_S
    assert await redis.exists(f"{chave}:lock") == 0

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, True)


@pytest.mark.asyncio
async def test_chamadas_simultaneas_pedem_um_token_so(redis):
    pedidos = []

    async def pgm_lenta():
        pedidos.append(1)
        await asyncio.sleep(0.2)
        return {"access_token": TOKEN, "expires_in": 3599}

    resultados = await asyncio.gather(
        *(pgm_token.obter_token(CONSUMIDOR, pgm_lenta) for _ in range(20))
    )

    assert len(pedidos) == 1
    assert {token for token, _ in resultados} == {TOKEN}


@pytest.mark.asyncio
async def test_lock_tem_validade_no_servidor_durante_o_pedido(redis):
    ttl = []

    async def buscar():
        ttl.append(await redis.ttl(f"{PREFIXO}:{CONSUMIDOR}:lock"))
        return {"access_token": TOKEN, "expires_in": 3599}

    await pgm_token.obter_token(CONSUMIDOR, buscar)

    assert 0 < ttl[0] <= pgm_token.TTL_DO_LOCK_S


@pytest.mark.asyncio
async def test_invalidar_so_apaga_o_token_informado(redis):
    chave = f"{PREFIXO}:{CONSUMIDOR}"
    await redis.set(chave, TOKEN, ex=60)

    await pgm_token.invalidar_token(CONSUMIDOR, "outroTokenSintetico")
    assert await redis.get(chave) == TOKEN

    await pgm_token.invalidar_token(CONSUMIDOR, TOKEN)
    assert await redis.exists(chave) == 0


@pytest.mark.asyncio
async def test_recusas_simultaneas_renovam_uma_vez_so(redis):
    await redis.set(f"{PREFIXO}:{CONSUMIDOR}", "recusado", ex=60)
    pedidos = []

    async def buscar():
        pedidos.append(1)
        await asyncio.sleep(0.2)
        return {"access_token": TOKEN, "expires_in": 3599}

    async def recusada(atraso):
        await asyncio.sleep(atraso)
        await pgm_token.invalidar_token(CONSUMIDOR, "recusado")
        return await pgm_token.obter_token(CONSUMIDOR, buscar, recusado="recusado")

    resultados = await asyncio.gather(*(recusada(i * 0.05) for i in range(10)))

    assert len(pedidos) == 1
    assert {token for token, _ in resultados} == {TOKEN}
