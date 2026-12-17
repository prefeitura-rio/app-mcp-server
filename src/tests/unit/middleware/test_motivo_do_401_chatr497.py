"""CHATR-497 PR2: todo 401 diz o motivo, no log e no contador.

No incidente de 08/12 o único rastro era o `invalid_token` da resposta: não
dava para saber que o issuer tinha mudado. Agora o `HybridTokenVerifier`
classifica cada recusa e:

- loga em WARNING `motivo`, `issuer` e `azp`, nunca o token;
- grava o contador `mcp.auth.rejected` com rótulos de conjunto fechado (issuer
  configurado ou `unknown`/`none`; `azp` da allowlist ou `other`, e só quando
  a assinatura conferiu).

Token aceito, estático ou JWT, não loga nem conta nada. Chaves geradas no
teste; nenhuma rede.
"""

import base64
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from authlib.jose import JsonWebKey
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from loguru import logger
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from src.middleware import keycloak_verifier as kv
from src.middleware.hybrid_verifier import HybridTokenVerifier
from src.middleware.keycloak_verifier import KeycloakRealm
from src.observability.metrics import Metrics

ISSUER = "https://keycloak.example.org/realms/carioca"
JWKS_URI = f"{ISSUER}/protocol/openid-connect/certs"
AZP_PERMITIDO = "salesforce-mcp-client"
TOKEN_ESTATICO = "token-estatico-sintetico"


class _Resposta:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _jwks(monkeypatch, *chaves, erro: Exception | None = None):
    """JWKS falso. `chaves` são pares (pem, kid ou None); `erro` simula a
    busca falhando. Devolve as URLs consultadas."""
    consultadas = []
    keys = []
    for pem, kid in chaves:
        key = JsonWebKey.import_key(pem, {"kty": "RSA"}).as_dict()
        if kid:
            key["kid"] = kid
        keys.append(key)

    async def fake_get(self, url, *args, **kwargs):
        consultadas.append(str(url))
        if erro is not None:
            raise erro
        return _Resposta({"keys": keys})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    return consultadas


def _b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).rstrip(b"=").decode()


def _token_cru(chave: RSAKeyPair, header_json: str, claims: dict) -> str:
    """JWT RS256 montado à mão, para cabeçalhos que o `create_token` não faz."""
    entrada = f"{_b64(header_json.encode())}.{_b64(json.dumps(claims).encode())}"
    privada = serialization.load_pem_private_key(
        chave.private_key.get_secret_value().encode(), password=None
    )
    assinatura = privada.sign(entrada.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{entrada}.{_b64(assinatura)}"


def _claims(**extra) -> dict:
    agora = int(time.time())
    return {"iss": ISSUER, "sub": "s", "iat": agora, "exp": agora + 600, **extra}


@pytest.fixture
def leitor():
    return InMemoryMetricReader()


@pytest.fixture
def verificador(leitor):
    return HybridTokenVerifier(
        static_tokens=[TOKEN_ESTATICO],
        realms=[KeycloakRealm(ISSUER, JWKS_URI)],
        allowed_azp=[AZP_PERMITIDO],
        metrics=Metrics(provider=MeterProvider(metric_readers=[leitor])),
    )


@pytest.fixture
def avisos():
    capturados = []
    sink_id = logger.add(
        lambda m: capturados.append(m.record["message"]), level="WARNING"
    )
    try:
        yield capturados
    finally:
        logger.remove(sink_id)


def _recusas(leitor) -> list[dict]:
    """Atributos de cada ponto do contador `mcp.auth.rejected`, com o valor."""
    dados = leitor.get_metrics_data()
    if dados is None:
        return []
    return [
        {**dict(ponto.attributes), "_valor": ponto.value}
        for rm in dados.resource_metrics
        for sm in rm.scope_metrics
        for metrica in sm.metrics
        if metrica.name == "mcp.auth.rejected"
        for ponto in metrica.data.data_points
    ]


async def _recusar(verificador, token, avisos, leitor):
    assert await verificador.verify_token(token) is None
    [linha] = [a for a in avisos if a.startswith("Token recusado (401)")]
    assert token not in linha
    [ponto] = _recusas(leitor)
    return linha, ponto


@pytest.mark.asyncio
async def test_token_expirado(monkeypatch, verificador, avisos, leitor):
    chave = RSAKeyPair.generate()
    _jwks(monkeypatch, (chave.public_key, None))
    token = chave.create_token(
        issuer=ISSUER,
        expires_in_seconds=-60,
        additional_claims={"azp": AZP_PERMITIDO},
    )

    linha, ponto = await _recusar(verificador, token, avisos, leitor)

    assert f"motivo=expired issuer={ISSUER} azp={AZP_PERMITIDO}" in linha
    assert ponto == {
        "auth.reason": "expired",
        "auth.issuer": ISSUER,
        "auth.azp": AZP_PERMITIDO,
        "_valor": 1,
    }


@pytest.mark.asyncio
async def test_assinatura_invalida_nao_confia_no_azp(
    monkeypatch, verificador, avisos, leitor
):
    _jwks(monkeypatch, (RSAKeyPair.generate().public_key, None))
    forjado = RSAKeyPair.generate().create_token(
        issuer=ISSUER, additional_claims={"azp": AZP_PERMITIDO}
    )

    linha, ponto = await _recusar(verificador, forjado, avisos, leitor)

    assert "motivo=invalid_signature" in linha
    assert "azp=-" in linha
    assert "auth.azp" not in ponto
    assert ponto["auth.reason"] == "invalid_signature"


@pytest.mark.asyncio
async def test_expirado_e_forjado_conta_como_assinatura_invalida(
    monkeypatch, verificador, avisos, leitor
):
    _jwks(monkeypatch, (RSAKeyPair.generate().public_key, None))
    forjado = RSAKeyPair.generate().create_token(issuer=ISSUER, expires_in_seconds=-60)

    _, ponto = await _recusar(verificador, forjado, avisos, leitor)

    assert ponto["auth.reason"] == "invalid_signature"


@pytest.mark.asyncio
async def test_azp_fora_da_allowlist_vira_other_no_contador(
    monkeypatch, verificador, avisos, leitor
):
    chave = RSAKeyPair.generate()
    _jwks(monkeypatch, (chave.public_key, None))
    token = chave.create_token(
        issuer=ISSUER, additional_claims={"azp": "client-sintetico-x"}
    )

    linha, ponto = await _recusar(verificador, token, avisos, leitor)

    assert "motivo=azp_not_allowed" in linha
    assert "azp=client-sintetico-x" in linha
    assert ponto["auth.azp"] == "other"


@pytest.mark.asyncio
async def test_kid_fora_do_jwks(monkeypatch, verificador, avisos, leitor):
    chave = RSAKeyPair.generate()
    _jwks(monkeypatch, (chave.public_key, "kid-publicado"))
    token = chave.create_token(issuer=ISSUER, kid="kid-rotacionado")

    linha, ponto = await _recusar(verificador, token, avisos, leitor)

    assert "motivo=unknown_kid" in linha
    assert ponto["auth.reason"] == "unknown_kid"


@pytest.mark.asyncio
async def test_jwks_fora_do_ar(monkeypatch, verificador, avisos, leitor):
    _jwks(monkeypatch, erro=httpx.ConnectError("sem rota"))
    token = RSAKeyPair.generate().create_token(issuer=ISSUER)

    linha, ponto = await _recusar(verificador, token, avisos, leitor)

    assert "motivo=jwks_unavailable" in linha
    assert ponto["auth.reason"] == "jwks_unavailable"


@pytest.mark.asyncio
async def test_sem_kid_com_varias_chaves_no_jwks(
    monkeypatch, verificador, avisos, leitor
):
    chave = RSAKeyPair.generate()
    _jwks(
        monkeypatch,
        (chave.public_key, "kid-a"),
        (RSAKeyPair.generate().public_key, "kid-b"),
    )
    token = chave.create_token(issuer=ISSUER)

    _, ponto = await _recusar(verificador, token, avisos, leitor)

    assert ponto["auth.reason"] == "malformed_token"


@pytest.mark.asyncio
async def test_issuer_desconhecido_loga_o_iss_cortado_sem_ir_a_rede(
    monkeypatch, verificador, avisos, leitor
):
    consultadas = _jwks(monkeypatch)
    # Com pontos: uma sequência longa de letras seria cortada pela redação
    # de base64 dos logs antes de chegar ao sink.
    outro = "https://outro.example.org/realms/" + "rio.v2." * 50
    token = RSAKeyPair.generate().create_token(issuer=outro)

    linha, ponto = await _recusar(verificador, token, avisos, leitor)

    assert "motivo=unknown_issuer" in linha
    assert repr(outro[:120]) in linha
    assert outro not in linha
    assert ponto == {
        "auth.reason": "unknown_issuer",
        "auth.issuer": "unknown",
        "_valor": 1,
    }
    assert consultadas == []


@pytest.mark.asyncio
async def test_token_que_nao_e_jwt_nem_estatico(verificador, avisos, leitor):
    linha, ponto = await _recusar(verificador, "token-opaco-sintetico", avisos, leitor)

    assert "motivo=unrecognized_token issuer=- azp=-" in linha
    assert ponto["auth.issuer"] == "none"


@pytest.mark.asyncio
async def test_token_aceito_nao_loga_nem_conta(
    monkeypatch, verificador, avisos, leitor
):
    chave = RSAKeyPair.generate()
    _jwks(monkeypatch, (chave.public_key, None))
    token = chave.create_token(issuer=ISSUER, additional_claims={"azp": AZP_PERMITIDO})

    assert await verificador.verify_token(token) is not None
    assert await verificador.verify_token(TOKEN_ESTATICO) is not None
    assert avisos == []
    assert _recusas(leitor) == []


@pytest.mark.asyncio
async def test_sem_metricas_so_loga(avisos):
    verificador = HybridTokenVerifier(static_tokens=[TOKEN_ESTATICO])

    assert await verificador.verify_token("token-opaco-sintetico") is None
    assert any("motivo=unrecognized_token" in a for a in avisos)


@pytest.mark.asyncio
async def test_cabecalho_crit_nao_suportado_e_claim_invalida(
    monkeypatch, verificador, avisos, leitor
):
    """`crit` desconhecido é recusado antes da assinatura: `invalid_claims`."""
    chave = RSAKeyPair.generate()
    _jwks(monkeypatch, (chave.public_key, None))
    token = _token_cru(
        chave,
        '{"alg": "RS256", "crit": ["x-sintetico"], "x-sintetico": 1}',
        _claims(azp=AZP_PERMITIDO),
    )

    _, ponto = await _recusar(verificador, token, avisos, leitor)

    assert ponto["auth.reason"] == "invalid_claims"
    # A assinatura nem foi conferida: o `azp` não é confiável.
    assert "auth.azp" not in ponto


# --- Achados da revisão: forjado é 401, nunca 500 ----------------------------


async def _aquecer_cache(monkeypatch, verificador, chave):
    """Um token válido antes: com o JWKS em cache, a busca da chave não passa
    pelo `try` do refresh do fastmcp."""
    _jwks(monkeypatch, (chave.public_key, "kid-publicado"))
    valido = chave.create_token(
        issuer=ISSUER, kid="kid-publicado", additional_claims={"azp": AZP_PERMITIDO}
    )
    assert await verificador.verify_token(valido) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header_json",
    [
        "[1]",
        "null",
        "5",
        '{"alg": "RS256", "kid": [1]}',
        '{"alg": "RS256", "kid": {"a": 1}}',
    ],
)
async def test_cabecalho_forjado_e_401_nao_500(
    monkeypatch, verificador, avisos, leitor, header_json
):
    chave = RSAKeyPair.generate()
    await _aquecer_cache(monkeypatch, verificador, chave)
    forjado = _token_cru(chave, header_json, _claims())

    _, ponto = await _recusar(verificador, forjado, avisos, leitor)

    assert ponto["auth.reason"] == "malformed_token"


@pytest.mark.asyncio
async def test_cabecalho_com_json_invalido_nao_e_jwks_fora_do_ar(
    monkeypatch, verificador, avisos, leitor
):
    chave = RSAKeyPair.generate()
    await _aquecer_cache(monkeypatch, verificador, chave)
    payload = _b64(json.dumps(_claims()).encode())
    forjado = f"{_b64(b'{nao json')}.{payload}.AAAA"

    _, ponto = await _recusar(verificador, forjado, avisos, leitor)

    assert ponto["auth.reason"] == "malformed_token"


@pytest.mark.asyncio
async def test_jwks_que_nao_e_objeto_e_401_jwks_unavailable(
    monkeypatch, verificador, avisos, leitor
):
    async def fake_get(self, url, *args, **kwargs):
        return _Resposta([])

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    token = RSAKeyPair.generate().create_token(issuer=ISSUER)

    _, ponto = await _recusar(verificador, token, avisos, leitor)

    assert ponto["auth.reason"] == "jwks_unavailable"


@pytest.mark.asyncio
async def test_jwks_fora_do_ar_continua_jwks_unavailable_na_janela_de_refresh(
    monkeypatch, verificador, avisos, leitor
):
    """Entre duas buscas o fastmcp nem tenta de novo; a recusa segue sendo
    do JWKS fora do ar, não de `kid` desconhecido."""
    _jwks(monkeypatch, erro=httpx.ConnectError("sem rota"))
    token = RSAKeyPair.generate().create_token(issuer=ISSUER)

    for _ in range(3):
        assert await verificador.verify_token(token) is None

    pontos = _recusas(leitor)
    assert [(p["auth.reason"], p["_valor"]) for p in pontos] == [
        ("jwks_unavailable", 3)
    ]


@pytest.mark.asyncio
async def test_kid_rotacionado_na_janela_de_refresh_continua_unknown_kid(
    monkeypatch, verificador, avisos, leitor
):
    chave = RSAKeyPair.generate()
    await _aquecer_cache(monkeypatch, verificador, chave)
    token = chave.create_token(issuer=ISSUER, kid="kid-rotacionado")

    for _ in range(2):
        assert await verificador.verify_token(token) is None

    pontos = _recusas(leitor)
    assert [(p["auth.reason"], p["_valor"]) for p in pontos] == [("unknown_kid", 2)]


@pytest.mark.asyncio
async def test_excecao_inesperada_vira_401_com_motivo(
    monkeypatch, verificador, avisos, leitor
):
    async def explode(self, token):
        raise RuntimeError("inesperado")

    monkeypatch.setattr(kv.AzpConstrainedJWTVerifier, "verificar", explode)
    token = RSAKeyPair.generate().create_token(issuer=ISSUER)

    linha, ponto = await _recusar(verificador, token, avisos, leitor)

    assert ponto["auth.reason"] == "malformed_token"
    assert any("RuntimeError" in a for a in avisos)
