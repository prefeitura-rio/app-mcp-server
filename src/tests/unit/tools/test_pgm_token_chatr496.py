"""CHATR-496: cache do token da PGM no Redis.

Invariantes:
- o token é pedido à PGM só quando o cache não tem um válido, e gravado com TTL
  de `expires_in` − `MARGEM_S` (sem `expires_in` útil, não é gravado);
- só uma chamada renova por vez: as outras esperam o token aparecer;
- o Redis nunca quebra a consulta: ausente, lento ou com erro, o token é
  pedido direto;
- no `pgm_api`, uma resposta suspeita a um token do cache sempre apaga o token;
  a chamada só é repetida (uma vez) na consulta ou, na emissão de guia, com a
  recusa padrão do ASP.NET;
- invalidar e soltar o lock só apagam o que é de quem chamou;
- o token nunca aparece em log.

O Redis é um dublê em memória; o comportamento contra um Redis real fica em
`src/tests/integration/test_pgm_token_redis.py`. Dados sintéticos.
"""

import asyncio
import json

import pytest
from loguru import logger

from src.tools import divida_ativa, pgm_token

CONSUMIDOR = "consultar-dividas-contribuinte"
CHAVE = f"pgm:token:{CONSUMIDOR}"
LOCK = f"pgm:token:{CONSUMIDOR}:lock"
TOKEN = "tokenSinteticoDaPgmAaa111"
TOKEN_NOVO = "tokenSinteticoDaPgmBbb222"


class RedisDuble:
    """O pedaço do `redis.asyncio.Redis` que o cache usa, em memória."""

    def __init__(self):
        self.dados: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.atraso = 0.0
        self.erro: Exception | None = None

    async def _antes(self):
        if self.atraso:
            await asyncio.sleep(self.atraso)
        if self.erro is not None:
            raise self.erro

    async def get(self, chave):
        await self._antes()
        return self.dados.get(chave)

    async def set(self, chave, valor, nx=False, ex=None):
        await self._antes()
        if nx and chave in self.dados:
            return None
        self.dados[chave] = valor
        self.ttl[chave] = ex
        return True

    async def delete(self, chave):
        await self._antes()
        return 1 if self.dados.pop(chave, None) is not None else 0

    async def eval(self, script, n_chaves, chave, valor):
        """Só o `_APAGAR_SE_IGUAL`; o Lua de verdade roda na integração."""
        assert script == pgm_token._APAGAR_SE_IGUAL and n_chaves == 1
        await self._antes()
        return await self.delete(chave) if self.dados.get(chave) == valor else 0


@pytest.fixture
def redis(monkeypatch):
    duble = RedisDuble()

    async def cliente():
        return duble

    monkeypatch.setattr(pgm_token, "_cliente_redis", cliente)
    return duble


@pytest.fixture
def registros():
    capturados = []
    sink = logger.add(lambda m: capturados.append(str(m)), level="DEBUG")
    yield capturados
    logger.remove(sink)


@pytest.fixture
def metricas(monkeypatch):
    eventos = []
    monkeypatch.setattr(
        pgm_token,
        "_registrar",
        lambda resultado, consumidor, duracao_s=None: eventos.append(resultado),
    )
    return eventos


def _pgm(*respostas):
    """`buscar` que devolve as respostas em ordem e conta os pedidos."""
    fila = list(respostas)
    pedidos = []

    async def buscar():
        pedidos.append(1)
        resposta = fila.pop(0) if len(fila) > 1 else fila[0]
        if isinstance(resposta, BaseException):
            raise resposta
        return resposta

    buscar.pedidos = pedidos
    return buscar


def _resposta(token=TOKEN, expires_in=3599):
    resposta = {"access_token": token, "token_type": "bearer"}
    if expires_in is not None:
        resposta["expires_in"] = expires_in
    return resposta


# ---------------------------------------------------------------------------
# obter_token / invalidar_token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sem_token_no_cache_pede_grava_com_ttl_e_solta_o_lock(redis, metricas):
    buscar = _pgm(_resposta())

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)

    assert len(buscar.pedidos) == 1
    assert redis.dados == {CHAVE: TOKEN}
    assert redis.ttl[CHAVE] == 3599 - pgm_token.MARGEM_S
    assert metricas == ["miss", "refresh"]


@pytest.mark.asyncio
async def test_com_token_no_cache_nao_pede(redis, metricas):
    redis.dados[CHAVE] = TOKEN
    buscar = _pgm(_resposta(TOKEN_NOVO))

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, True)

    assert buscar.pedidos == []
    assert metricas == ["hit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_in", [None, "abc", 300, 10])
async def test_sem_validade_util_nao_grava(redis, expires_in):
    buscar = _pgm(_resposta(expires_in=expires_in))

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)
    assert CHAVE not in redis.dados
    assert LOCK not in redis.dados


@pytest.mark.asyncio
async def test_sem_redis_pede_direto(monkeypatch, metricas):
    async def sem_redis():
        return None

    monkeypatch.setattr(pgm_token, "_cliente_redis", sem_redis)
    buscar = _pgm(_resposta())

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)
    assert len(buscar.pedidos) == 1
    assert metricas == ["refresh"]


@pytest.mark.asyncio
async def test_redis_lento_nao_segura_a_consulta(redis, metricas, registros):
    redis.atraso = 5.0
    buscar = _pgm(_resposta())

    inicio = asyncio.get_running_loop().time()
    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)
    duracao = asyncio.get_running_loop().time() - inicio

    # Uma leitura com prazo, e o Redis sai da jogada nesta chamada. O limite é
    # absoluto de propósito: afrouxar `PRAZO_REDIS_S` tem de quebrar aqui.
    assert duracao < 0.6
    assert len(buscar.pedidos) == 1
    assert metricas == ["redis_error", "refresh"]
    assert any("falha no Redis (leitura)" in r for r in registros)


@pytest.mark.asyncio
async def test_redis_com_erro_pede_direto(redis, metricas, registros):
    redis.erro = ConnectionError("Redis fora do ar")
    buscar = _pgm(_resposta())

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)
    assert metricas == ["redis_error", "refresh"]
    assert any("tipo=ConnectionError" in r for r in registros)


@pytest.mark.asyncio
async def test_lock_ocupado_espera_o_token_da_outra_chamada(redis, metricas):
    redis.dados[LOCK] = "1"
    buscar = _pgm(_resposta(TOKEN_NOVO))

    async def outra_replica_grava():
        await asyncio.sleep(0.15)
        redis.dados[CHAVE] = TOKEN

    asyncio.get_running_loop().create_task(outra_replica_grava())

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, True)
    assert buscar.pedidos == []
    assert metricas == ["miss", "hit"]


@pytest.mark.asyncio
async def test_lock_ocupado_sem_token_no_prazo_pede_direto(redis, monkeypatch):
    monkeypatch.setattr(pgm_token, "ESPERA_DO_LOCK_S", 0.2)
    redis.dados[LOCK] = "1"
    buscar = _pgm(_resposta())

    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)
    assert len(buscar.pedidos) == 1
    # O lock é de outra chamada: continua lá.
    assert redis.dados[LOCK] == "1"


@pytest.mark.asyncio
async def test_chamadas_simultaneas_pedem_um_token_so(redis):
    async def pgm_lenta():
        pedidos.append(1)
        await asyncio.sleep(0.1)
        return _resposta()

    pedidos = []
    resultados = await asyncio.gather(
        *(pgm_token.obter_token(CONSUMIDOR, pgm_lenta) for _ in range(10))
    )

    assert len(pedidos) == 1
    assert {token for token, _ in resultados} == {TOKEN}
    assert sum(1 for _, do_cache in resultados if do_cache) == 9


@pytest.mark.asyncio
async def test_lock_vale_mais_que_o_pedido_de_token(redis):
    """O dono não perde o lock com o próprio pedido ainda em andamento."""
    visto = {}

    async def buscar():
        visto.update(ttl=redis.ttl[LOCK], dono=redis.dados[LOCK])
        return _resposta()

    await pgm_token.obter_token(CONSUMIDOR, buscar)

    assert visto["ttl"] > divida_ativa.env.PGM_TOKEN_TIMEOUT_SECONDS
    assert visto["dono"]
    assert LOCK not in redis.dados


@pytest.mark.asyncio
async def test_nao_solta_o_lock_de_outra_chamada(redis):
    async def buscar():
        redis.dados[LOCK] = "outro-dono"  # o nosso venceu e outra o pegou
        return _resposta()

    await pgm_token.obter_token(CONSUMIDOR, buscar)

    assert redis.dados[LOCK] == "outro-dono"


@pytest.mark.asyncio
async def test_quem_espera_assume_o_lock_se_o_dono_falhar(redis):
    redis.dados[LOCK] = "outro-dono"
    buscar = _pgm(_resposta())

    async def dono_falha():
        await asyncio.sleep(0.15)
        del redis.dados[LOCK]

    tarefa = asyncio.create_task(dono_falha())
    inicio = asyncio.get_running_loop().time()
    assert await pgm_token.obter_token(CONSUMIDOR, buscar) == (TOKEN, False)
    assert asyncio.get_running_loop().time() - inicio < 1
    await tarefa


@pytest.mark.asyncio
async def test_token_mais_lento_que_um_segundo_ainda_e_pedido_uma_vez(redis):
    pedidos = []

    async def pgm_lenta():
        pedidos.append(1)
        await asyncio.sleep(1.3)
        return _resposta()

    await asyncio.gather(
        *(pgm_token.obter_token(CONSUMIDOR, pgm_lenta) for _ in range(5))
    )
    assert len(pedidos) == 1


@pytest.mark.asyncio
async def test_token_recusado_no_cache_conta_como_ausente(redis, metricas):
    redis.dados[CHAVE] = TOKEN
    buscar = _pgm(_resposta(TOKEN_NOVO))

    assert await pgm_token.obter_token(CONSUMIDOR, buscar, recusado=TOKEN) == (
        TOKEN_NOVO,
        False,
    )
    assert redis.dados == {CHAVE: TOKEN_NOVO}
    assert metricas == ["miss", "refresh"]


@pytest.mark.asyncio
async def test_token_ja_trocado_por_outra_chamada_e_aproveitado(redis):
    redis.dados[CHAVE] = TOKEN_NOVO
    buscar = _pgm(_resposta("outro"))

    await pgm_token.invalidar_token(CONSUMIDOR, TOKEN)
    assert await pgm_token.obter_token(CONSUMIDOR, buscar, recusado=TOKEN) == (
        TOKEN_NOVO,
        True,
    )
    assert buscar.pedidos == []


@pytest.mark.asyncio
async def test_pgm_sem_access_token_levanta_e_solta_o_lock(redis):
    buscar = _pgm({"error": "invalid_grant"})

    with pytest.raises(
        pgm_token.TokenPgmIndisponivel, match="Failed to get PGM access token"
    ):
        await pgm_token.obter_token(CONSUMIDOR, buscar)
    assert redis.dados == {}


@pytest.mark.asyncio
async def test_falha_do_pedido_sobe_e_solta_o_lock(redis):
    buscar = _pgm(TimeoutError("relay lento"))

    with pytest.raises(TimeoutError):
        await pgm_token.obter_token(CONSUMIDOR, buscar)
    assert redis.dados == {}


@pytest.mark.asyncio
async def test_invalidar_apaga_o_token(redis, metricas):
    redis.dados[CHAVE] = TOKEN

    await pgm_token.invalidar_token(CONSUMIDOR, TOKEN)

    assert redis.dados == {}
    assert metricas == ["invalidated"]


@pytest.mark.asyncio
async def test_invalidar_sem_redis_nao_levanta(redis, metricas):
    redis.erro = ConnectionError("Redis fora do ar")

    await pgm_token.invalidar_token(CONSUMIDOR, TOKEN)

    assert metricas == ["redis_error"]


# ---------------------------------------------------------------------------
# pgm_api com o cache
# ---------------------------------------------------------------------------


# A recusa da PGM a um token inválido, como chega pelo relay: medida em
# 18/12/2026 no endpoint de consulta, não na emissão.
RECUSA_PADRAO = {
    "$id": "1",
    "message": "Authorization has been denied for this request.",
}
# A mesma recusa sem a serialização da PGM.
RECUSA_DO_ASPNET = {"Message": "Authorization has been denied for this request."}
HTML = json.JSONDecodeError("Expecting value", "<html>", 0)
ENDPOINT_CONSULTA = "v2/cdas/dividas-contribuinte"
ENDPOINTS_EMISSAO = (
    "v2/guiapagamento/emitir/avista",
    "v2/guiapagamento/emitir/regularizacao",
)
# Além da recusa conhecida, formatos em que outra poderia chegar.
RECUSAS = [
    None,
    HTML,
    "Unauthorized",
    [],
    RECUSA_PADRAO,
    RECUSA_DO_ASPNET,
    {"Message": "Token expirado"},
    {"status_code": 401},
    {"error": {"code": 401}},
    {"success": False, "data": [{"value": "Token expirado ou inválido"}]},
    {"success": False, "data": [{"value": "Acesso não autorizado"}]},
]


@pytest.mark.parametrize(
    "resposta",
    [
        {"success": True, "data": {"token": "unauthorized"}},
        {"success": False, "data": [{"value": "Contribuinte não encontrado"}]},
        {"error": "Timeout ao chamar a PGM"},
        {"error": "Connection refused"},
    ],
)
def test_resposta_que_nao_poe_o_token_sob_suspeita(resposta):
    assert not divida_ativa.token_sob_suspeita(resposta)


@pytest.mark.parametrize("recusa", [RECUSA_PADRAO, RECUSA_DO_ASPNET], ids=repr)
def test_reconhece_a_recusa_padrao(recusa):
    assert divida_ativa.e_a_recusa_padrao(recusa)


@pytest.mark.parametrize(
    "resposta",
    [
        None,
        "",
        RECUSA_PADRAO["message"],
        [],
        [RECUSA_PADRAO],
        401,
        {},
        {"$id": "1"},
        {"$id": "1", "message": None},
        {**RECUSA_PADRAO, "data": None},
        {**RECUSA_PADRAO, "$values": []},
        {**RECUSA_PADRAO, **RECUSA_DO_ASPNET},
        {1: RECUSA_PADRAO["message"]},
    ],
    ids=repr,
)
def test_nao_confunde_outra_resposta_com_a_recusa_padrao(resposta):
    """Chamada direta: no `pgm_api`, uma exceção aqui passaria por "não repetiu"."""
    assert divida_ativa.e_a_recusa_padrao(resposta) is False


@pytest.fixture
def pgm(monkeypatch):
    """`internal_request` dublê: conta pedidos de token e chamadas de negócio."""
    estado = {"tokens": [TOKEN], "pedidos": 0, "negocio": [], "respostas": []}

    async def internal_request(url, method="GET", request_kwargs=None, **_):
        if url.endswith("/security/token"):
            estado["pedidos"] += 1
            return _resposta(estado["tokens"].pop(0))
        estado["negocio"].append(request_kwargs["headers"]["Authorization"])
        if not estado["respostas"]:
            return {"success": True, "data": {"ok": True}}
        resposta = estado["respostas"].pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        return resposta

    monkeypatch.setattr(divida_ativa, "internal_request", internal_request)
    monkeypatch.setattr(divida_ativa.env, "CHATBOT_PGM_API_URL", "https://pgm.test")
    return estado


@pytest.fixture
def pgm_com_token_velho(redis, pgm):
    """O cache tem um token que a PGM vai recusar; o próximo pedido dá um novo."""
    redis.dados[CHAVE] = TOKEN
    for endpoint in ENDPOINTS_EMISSAO:
        redis.dados[f"pgm:token:{endpoint}"] = TOKEN
    pgm["tokens"] = [TOKEN_NOVO]
    return pgm


async def _consultar(endpoint=ENDPOINT_CONSULTA, consumidor=CONSUMIDOR):
    return await divida_ativa.pgm_api(
        endpoint=endpoint, consumidor=consumidor, data={"campo": "sintetico"}
    )


@pytest.mark.asyncio
async def test_consultas_seguidas_pedem_um_token_so(redis, pgm):
    for _ in range(5):
        assert await _consultar() == {"ok": True}

    assert pgm["pedidos"] == 1
    assert pgm["negocio"] == [f"Bearer {TOKEN}"] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("recusa", RECUSAS, ids=repr)
async def test_consulta_com_token_recusado_renova_e_repete(
    redis, pgm_com_token_velho, recusa
):
    """Com corpo vazio, sem isto a consulta responderia "sem débitos"."""
    pgm_com_token_velho["respostas"] = [recusa]

    assert await _consultar() == {"ok": True}

    assert pgm_com_token_velho["negocio"] == [
        f"Bearer {TOKEN}",
        f"Bearer {TOKEN_NOVO}",
    ]
    assert redis.dados[CHAVE] == TOKEN_NOVO


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ENDPOINTS_EMISSAO)
@pytest.mark.parametrize(
    "resposta",
    [r for r in RECUSAS if r not in (RECUSA_PADRAO, RECUSA_DO_ASPNET)]
    + [
        {**RECUSA_PADRAO, "data": [{"guia": "sintetica"}]},
        {**RECUSA_PADRAO, "success": False},
        {"$id": "1", "message": "Authorization has been denied for this guide."},
        {"$id": "1", "error": RECUSA_PADRAO["message"]},
        {"ExceptionMessage": "The remote server returned an error: (401)."},
        {"error": "Falha ao registrar boleto: HTTP 403"},
        {"error": "Request aborted after 401 ms"},
    ],
    ids=repr,
)
async def test_emissao_com_resposta_suspeita_nunca_repete(
    redis, pgm_com_token_velho, endpoint, resposta
):
    """A guia pode ter sido emitida: só apaga o token, sem novo POST."""
    pgm_com_token_velho["respostas"] = [resposta]

    try:
        resultado = await _consultar(endpoint, consumidor=endpoint)
    except Exception:
        resultado = None

    assert resultado != {"ok": True}
    assert len(pgm_com_token_velho["negocio"]) == 1
    assert f"pgm:token:{endpoint}" not in redis.dados


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ENDPOINTS_EMISSAO)
@pytest.mark.parametrize("recusa", [RECUSA_PADRAO, RECUSA_DO_ASPNET], ids=repr)
async def test_emissao_com_a_recusa_padrao_repete_uma_vez(
    redis, pgm_com_token_velho, endpoint, recusa
):
    pgm_com_token_velho["respostas"] = [recusa]

    assert await _consultar(endpoint, consumidor=endpoint) == {"ok": True}
    assert len(pgm_com_token_velho["negocio"]) == 2


@pytest.mark.asyncio
async def test_token_recusado_que_nao_deu_para_apagar_nao_e_reusado(
    redis, pgm_com_token_velho, monkeypatch
):
    async def eval_fora_do_ar(*_):
        raise ConnectionError("Redis fora do ar")

    monkeypatch.setattr(redis, "eval", eval_fora_do_ar)
    pgm_com_token_velho["respostas"] = [RECUSA_PADRAO]

    assert await _consultar() == {"ok": True}
    assert pgm_com_token_velho["negocio"][1] == f"Bearer {TOKEN_NOVO}"
    assert redis.dados[CHAVE] == TOKEN_NOVO


@pytest.mark.asyncio
async def test_falha_de_rede_do_relay_preserva_o_token(redis, pgm_com_token_velho):
    pgm_com_token_velho["respostas"] = [{"error": "Timeout ao chamar a PGM"}]

    with pytest.raises(KeyError):
        await _consultar()

    assert len(pgm_com_token_velho["negocio"]) == 1
    assert redis.dados[CHAVE] == TOKEN


@pytest.mark.asyncio
async def test_recusa_depois_de_renovar_nao_repete_de_novo(pgm_com_token_velho):
    pgm_com_token_velho["respostas"] = [RECUSA_PADRAO, RECUSA_PADRAO]

    with pytest.raises(KeyError):
        await _consultar()

    assert len(pgm_com_token_velho["negocio"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("recusa", [RECUSA_PADRAO, HTML], ids=repr)
async def test_recusa_com_token_recem_pedido_nao_repete(redis, pgm, recusa):
    pgm["respostas"] = [recusa]

    with pytest.raises((KeyError, json.JSONDecodeError)):
        await _consultar()

    assert len(pgm["negocio"]) == 1


@pytest.mark.asyncio
async def test_token_nunca_vai_para_o_log(redis, pgm_com_token_velho, registros):
    pgm_com_token_velho["respostas"] = [RECUSA_PADRAO]
    await _consultar()
    redis.erro = ConnectionError("Redis fora do ar")
    pgm_com_token_velho["tokens"] = [TOKEN_NOVO]
    await _consultar()

    texto = "\n".join(registros)
    assert "pgm_token_sob_suspeita" in texto
    assert "falha no Redis" in texto
    assert TOKEN not in texto
    assert TOKEN_NOVO not in texto
