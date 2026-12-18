"""Cache do token da PGM no Redis (CHATR-496).

Cada consulta ou emissão da dívida ativa pedia um token novo à PGM antes da
chamada de negócio, em série: ~1 s no p50, quase metade do tempo da consulta, e
a maior parte das falhas por timeout do incidente de 07/12. O token vale 1 h
(`expires_in = 3599`, opaco, um por consumidor; medido em staging em 17/12), e
aqui ele é reaproveitado entre réplicas pelo Redis.

- Chave `pgm:token:<consumidor>`, valor = só o `access_token`, TTL de
  `expires_in` − `MARGEM_S`.
- Só uma chamada renova por vez: `SET NX` num lock com dono. Quem não pega o
  lock relê a chave e tenta o lock de novo por até `ESPERA_DO_LOCK_S`; se nada
  aparecer, busca o token direto.
- Token recusado pela PGM: `invalidar_token` só apaga se o valor no cache ainda
  for o recusado, para não derrubar o que outra chamada acabou de renovar.
- O Redis nunca quebra a consulta: indisponível, lento (mais de
  `PRAZO_REDIS_S` por operação) ou com erro, o token é buscado direto.
- O token nunca vai para log, trace nem error interceptor. Os logs daqui citam
  o consumidor (constante do código) e o tipo do erro, nunca o valor.
"""

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

from src.utils.log import logger

PREFIXO = "pgm:token"
MARGEM_S = 300
# Acima do prazo do pedido de token (`PGM_TOKEN_TIMEOUT_SECONDS`, 15 s): o lock
# não vence com o pedido do dono ainda em andamento.
TTL_DO_LOCK_S = 16
# O token leva ~1 s no p50 e ~2 s no p99. Com espera menor que isso, quem espera
# perderia o tempo e pediria o token assim mesmo.
ESPERA_DO_LOCK_S = 3.0
INTERVALO_DA_RELEITURA_S = 0.1
PRAZO_REDIS_S = 0.2


# Apaga a chave só se o valor ainda for o esperado, de forma atômica.
_APAGAR_SE_IGUAL = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# Resultado de uma operação do Redis que falhou (distinto de `None`, a chave
# ausente).
_FALHOU = object()


class TokenPgmIndisponivel(Exception):
    """A PGM não devolveu `access_token` no pedido de token."""


def _chave(consumidor: str) -> str:
    return f"{PREFIXO}:{consumidor}"


def _chave_do_lock(consumidor: str) -> str:
    return f"{PREFIXO}:{consumidor}:lock"


def _registrar(resultado: str, consumidor: str, duracao_s: Optional[float] = None):
    try:
        from src.observability.metrics import get_metrics

        get_metrics().record_pgm_token(
            resultado, consumidor=consumidor, duracao_s=duracao_s
        )
    except Exception:
        pass


async def _cliente_redis():
    """O cliente async do processo (com timeouts de socket), ou `None`."""
    try:
        from src.utils.bigquery import get_async_redis_client

        return await get_async_redis_client()
    except Exception as erro:
        logger.warning(
            f"Cache do token da PGM sem Redis: {type(erro).__name__}. "
            "O token será pedido direto."
        )
        return None


async def _no_redis(operacao: Awaitable[Any], consumidor: str, etapa: str) -> Any:
    """Roda uma operação do Redis com prazo. Falha vira `_FALHOU`, nunca exceção."""
    try:
        return await asyncio.wait_for(operacao, PRAZO_REDIS_S)
    except Exception as erro:
        logger.warning(
            f"Cache do token da PGM: falha no Redis ({etapa}) | "
            f"consumidor={consumidor} tipo={type(erro).__name__}. "
            "O token será pedido direto."
        )
        _registrar("redis_error", consumidor)
        return _FALHOU


def _token_e_validade(resposta: Any) -> tuple[str, Optional[int]]:
    if not isinstance(resposta, dict) or not resposta.get("access_token"):
        raise TokenPgmIndisponivel("Failed to get PGM access token")
    expira = resposta.get("expires_in")
    try:
        validade = int(expira) if expira is not None else None
    except (TypeError, ValueError):
        validade = None
    return str(resposta["access_token"]), validade


async def obter_token(
    consumidor: str,
    buscar: Callable[[], Awaitable[Any]],
    *,
    recusado: Optional[str] = None,
) -> tuple[str, bool]:
    """O `access_token` do consumidor e se ele veio do cache.

    `buscar` faz o pedido à PGM (`/security/token`) e devolve a resposta crua.
    `recusado` é um token que a PGM acabou de recusar: se ainda estiver no
    cache, conta como ausente; se outra chamada já o trocou, vale o novo.
    Levanta `TokenPgmIndisponivel` se a PGM não devolver token, e repassa as
    exceções de `buscar` (timeout etc.), como antes do cache.
    """
    inicio = time.monotonic()
    redis = await _cliente_redis()
    chave, chave_do_lock = _chave(consumidor), _chave_do_lock(consumidor)
    dono = uuid.uuid4().hex
    redis_ok = redis is not None
    pegou_o_lock = False

    async def ler(etapa: str) -> Optional[str]:
        nonlocal redis_ok
        token = await _no_redis(redis.get(chave), consumidor, etapa)
        if token is _FALHOU:
            redis_ok = False
            return None
        return token if token and token != recusado else None

    def entregar_do_cache(token: str) -> tuple[str, bool]:
        _registrar("hit", consumidor, time.monotonic() - inicio)
        return token, True

    try:
        if redis_ok:
            if token := await ler("leitura"):
                return entregar_do_cache(token)
            if redis_ok:
                _registrar("miss", consumidor)

        limite = time.monotonic() + ESPERA_DO_LOCK_S
        while redis_ok:
            lock = await _no_redis(
                redis.set(chave_do_lock, dono, nx=True, ex=TTL_DO_LOCK_S),
                consumidor,
                "lock",
            )
            if lock is _FALHOU:
                redis_ok = False
                break
            pegou_o_lock = bool(lock)
            # Relê mesmo com o lock na mão: o dono anterior pode ter gravado o
            # token entre a última leitura e a soltura do lock.
            if token := await ler("releitura"):
                return entregar_do_cache(token)
            if pegou_o_lock or time.monotonic() >= limite:
                break
            await asyncio.sleep(INTERVALO_DA_RELEITURA_S)

        token, validade = _token_e_validade(await buscar())
        _registrar("refresh", consumidor, time.monotonic() - inicio)
        if redis_ok and validade is not None and validade > MARGEM_S:
            await _no_redis(
                redis.set(chave, token, ex=validade - MARGEM_S),
                consumidor,
                "gravação",
            )
        return token, False
    finally:
        if pegou_o_lock:
            await _no_redis(
                redis.eval(_APAGAR_SE_IGUAL, 1, chave_do_lock, dono),
                consumidor,
                "soltura do lock",
            )


async def invalidar_token(consumidor: str, token: str) -> None:
    """Apaga `token` do cache, se ainda for ele que está lá."""
    redis = await _cliente_redis()
    if redis is None:
        return
    apagados = await _no_redis(
        redis.eval(_APAGAR_SE_IGUAL, 1, _chave(consumidor), token),
        consumidor,
        "invalidação",
    )
    if apagados is not _FALHOU and apagados:
        _registrar("invalidated", consumidor)
