import importlib.util
import sys
import types
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[4]
MODULE_PATH = PROJECT_ROOT / "src" / "tools" / "divida_ativa.py"


def load_module(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _pgm_token_sem_cache() -> types.SimpleNamespace:
    async def obter_token(consumidor, buscar, *, recusado=None):
        resposta = await buscar()
        if not isinstance(resposta, dict) or "access_token" not in resposta:
            raise Exception("Failed to get PGM access token")
        return resposta["access_token"], False

    async def invalidar_token(consumidor, token):
        return None

    return types.SimpleNamespace(
        obter_token=obter_token, invalidar_token=invalidar_token
    )


async def _sem_report(**_kwargs):
    return True


@pytest.fixture
def divida_module(monkeypatch):
    env_module = types.SimpleNamespace(
        CHATBOT_PGM_API_URL="https://pgm.example.local",
        CHATBOT_PGM_ACCESS_KEY="secret-key",
        PGM_TOTAL_BUDGET_SECONDS=50.0,
        PGM_TOKEN_TIMEOUT_SECONDS=15.0,
    )
    logger = types.SimpleNamespace(
        info=lambda *_args, **_kwargs: None, error=lambda *_args, **_kwargs: None
    )
    interceptor_module = types.SimpleNamespace(
        interceptor=lambda *args, **kwargs: lambda func: func,
        marcar_como_reportada=lambda _erro: None,
        send_general_error=_sem_report,
    )

    monkeypatch.setitem(
        sys.modules, "src.config", types.SimpleNamespace(env=env_module)
    )
    monkeypatch.setitem(sys.modules, "src.config.env", env_module)
    monkeypatch.setitem(
        sys.modules, "src.utils.log", types.SimpleNamespace(logger=logger)
    )
    monkeypatch.setitem(sys.modules, "src.utils.error_interceptor", interceptor_module)
    monkeypatch.setitem(
        sys.modules,
        "src.tools.utils",
        types.SimpleNamespace(internal_request=None),
    )
    # Sem o cache do token (CHATR-496): o token é sempre pedido, como antes.
    # O cache tem testes próprios em `test_pgm_token_chatr496.py`.
    monkeypatch.setitem(sys.modules, "src.tools.pgm_token", _pgm_token_sem_cache())

    return load_module("test_divida_ativa_module")


@pytest.mark.asyncio
async def test_pgm_api_success_and_error_paths(divida_module, monkeypatch):
    calls = []

    async def fake_internal_request(url, method, request_kwargs, **_kwargs):
        calls.append((url, method, request_kwargs))
        if url.endswith("/security/token"):
            return {"access_token": "token-123"}
        return {"success": True, "data": {"ok": True}}

    monkeypatch.setattr(divida_module, "internal_request", fake_internal_request)

    result = await divida_module.pgm_api(
        endpoint="v2/teste",
        consumidor="consumidor-x",
        data={"cpfCnpj": "123"},
    )

    assert result == {"ok": True}
    assert calls[0][0].endswith("/security/token")
    assert calls[1][2]["headers"]["Authorization"] == "Bearer token-123"

    async def fake_missing_token(url, method, request_kwargs, **_kwargs):
        return {"error": "invalid"}

    monkeypatch.setattr(divida_module, "internal_request", fake_missing_token)
    with pytest.raises(Exception, match="Failed to get PGM access token"):
        await divida_module.pgm_api(endpoint="v2/teste", consumidor="x", data={})

    async def fake_business_error(url, method, request_kwargs, **_kwargs):
        if url.endswith("/security/token"):
            return {"access_token": "token-123"}
        return {
            "success": False,
            "data": [{"value": "Erro A"}, {"value": "Erro A"}, {"value": "Erro B"}],
        }

    monkeypatch.setattr(divida_module, "internal_request", fake_business_error)
    result = await divida_module.pgm_api(endpoint="v2/teste", consumidor="x", data={})
    assert result["erro"] is True
    assert "Erro A" in result["motivos"]
    assert "Erro B" in result["motivos"]


@pytest.mark.asyncio
async def test_pgm_api_none_timeout_and_timeout_message(divida_module, monkeypatch):
    async def fake_none_response(url, method, request_kwargs, **_kwargs):
        if url.endswith("/security/token"):
            return {"access_token": "token-123"}
        return None

    monkeypatch.setattr(divida_module, "internal_request", fake_none_response)
    result = await divida_module.pgm_api(endpoint="v2/teste", consumidor="x", data={})
    assert result == {"success": True}

    async def fake_timeout(url, method, request_kwargs, **_kwargs):
        raise TimeoutError("boom")

    monkeypatch.setattr(divida_module, "internal_request", fake_timeout)
    result = await divida_module.pgm_api(endpoint="v2/teste", consumidor="x", data={})
    assert result["erro"] is True
    assert "temporariamente indisponível" in result["motivos"]

    async def fake_timeout_string(url, method, request_kwargs, **_kwargs):
        raise Exception("request timeout while calling api")

    monkeypatch.setattr(divida_module, "internal_request", fake_timeout_string)
    result = await divida_module.pgm_api(endpoint="v2/teste", consumidor="x", data={})
    assert result["erro"] is True
    assert "temporariamente indisponível" in result["motivos"]


@pytest.mark.asyncio
async def test_pgm_api_loga_erro_sem_o_numero_do_processo(divida_module, monkeypatch):
    """
    A mensagem de erro da PGM traz o número da execução fiscal, um processo
    consultável no TJRJ que leva ao executado. O log guarda o tipo do erro, sem
    os números; o motivo devolvido ao consumidor não muda.
    """
    ef = "0123456-78.2019.8.19.0001"
    mensagem = f"Execução fiscal {ef} não encontrada"
    linhas = []
    monkeypatch.setattr(
        divida_module,
        "logger",
        types.SimpleNamespace(
            info=lambda m, *_a, **_k: linhas.append(m),
            error=lambda m, *_a, **_k: linhas.append(m),
        ),
    )

    async def fake_erro(url, method, request_kwargs, **_kwargs):
        if url.endswith("/security/token"):
            return {"access_token": "token-123"}
        return {"success": False, "data": [{"key": "efs", "value": mensagem}]}

    monkeypatch.setattr(divida_module, "internal_request", fake_erro)
    result = await divida_module.pgm_api(
        endpoint="v2/guiapagamento/emitir/avista", consumidor="x", data={}
    )

    assert result == {"erro": True, "motivos": mensagem}
    assert {
        "event": "pgm_api_erro",
        "endpoint": "v2/guiapagamento/emitir/avista",
        "mensagem": "Execução fiscal #-#.#.#.#.# não encontrada",
    } in linhas
    # O dump da resposta inteira é do R2 e sai no PR dele; aqui só não pode
    # sobrar o número em nenhuma outra linha.
    outras = [
        str(linha)
        for linha in linhas
        if not str(linha).startswith("pgm_api - Resposta recebida")
    ]
    assert not any("0123456" in linha for linha in outras)


@pytest.mark.asyncio
async def test_pgm_api_erro_sem_mensagem_continua_levantando(
    divida_module, monkeypatch
):
    """O log novo mantém o acesso de antes: erro sem mensagem não vira sucesso."""

    async def fake_erro_vazio(url, method, request_kwargs, **_kwargs):
        if url.endswith("/security/token"):
            return {"access_token": "token-123"}
        return {"success": False, "data": []}

    monkeypatch.setattr(divida_module, "internal_request", fake_erro_vazio)
    with pytest.raises(IndexError):
        await divida_module.pgm_api(endpoint="v2/x", consumidor="x", data={})


@pytest.mark.parametrize(
    "mensagem,esperado",
    [
        ("CDA 01/999999/2024-00 já paga", "CDA #/#/#-# já paga"),
        ("Sistema indisponível", "Sistema indisponível"),
        (None, "None"),
        (12345, "#"),
    ],
)
def test_modelo_da_mensagem_pgm(divida_module, mensagem, esperado):
    assert divida_module.modelo_da_mensagem_pgm(mensagem) == esperado


@pytest.mark.asyncio
async def test_da_emitir_guia_and_processar_registros(divida_module, monkeypatch):
    entrada = await divida_module.da_emitir_guia(
        {
            "itens_informados": '["1","2"]',
            "lista_cdas": '["CDA-1"]',
            "lista_efs": '["EF-2"]',
            "lista_guias": "[]",
            "dicionario_itens": '{"1":"CDA-1","2":"EF-2"}',
        },
        tipo="a_vista",
    )
    assert entrada == {"origem_solicitação": 0, "cdas": ["CDA-1"], "efs": ["EF-2"]}

    entrada = await divida_module.da_emitir_guia(
        {
            "apenas_um_item": "1",
            "lista_cdas": "",
            "lista_efs": "",
            "lista_guias": '["GUIA-1"]',
            "dicionario_itens": '{"1":"GUIA-1"}',
        },
        tipo="regularizacao",
    )
    assert entrada == {"origem_solicitação": 0, "guias": ["GUIA-1"]}

    with pytest.raises(ValueError):
        await divida_module.da_emitir_guia(
            {"itens_informados": "abc", "dicionario_itens": "not-a-dict"},
            tipo="a_vista",
        )

    async def fake_pgm_api(endpoint, consumidor, data):
        return [
            {
                "codigoDeBarras": "123",
                "pdf": "https://example.com/guia.pdf",
                "dataVencimento": "10/04/2026",
                "codigoQrEMVPix": "pix-code",
            }
        ]

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    result = await divida_module.processar_registros(
        endpoint="v2/guias",
        consumidor="emitir",
        parametros_entrada={"origem_solicitação": 0},
    )
    assert result["api_resposta_sucesso"] is True
    assert result["codigo_de_barras"] == "123"
    # O EMV saiu do payload em CHATR-176; o PDF da guia já o carrega.
    assert "pix" not in result

    async def fake_pgm_api_error(endpoint, consumidor, data):
        return {"erro": True, "motivos": "Falhou"}

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api_error)
    result = await divida_module.processar_registros(
        endpoint="v2/guias",
        consumidor="emitir",
        parametros_entrada={"origem_solicitação": 0},
    )
    assert result == {"api_resposta_sucesso": False, "api_descricao_erro": "Falhou"}


@pytest.mark.asyncio
async def test_processar_registros_devolve_todas_as_guias(divida_module, monkeypatch):
    """
    CHATR-164: o EPGM emite uma guia por natureza de débito.

    Antes, o loop sobrescrevia os mesmos campos e só a última guia chegava ao
    consumidor — o cidadão pagava uma achando que quitou todas.
    """

    async def fake_pgm_api(endpoint, consumidor, data):
        return [
            {
                "codigoDeBarras": "111",
                "pdf": "a.pdf",
                "dataVencimento": "10/04/2026",
                "codigoQrEMVPix": "pix-1",
            },
            {
                "codigoDeBarras": "222",
                "pdf": "b.pdf",
                "dataVencimento": "11/04/2026",
                "codigoQrEMVPix": "pix-2",
            },
        ]

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    result = await divida_module.processar_registros(
        endpoint="v2/guias",
        consumidor="emitir",
        parametros_entrada={"origem_solicitação": 0},
    )

    assert result["total_guias"] == 2
    assert all("pix" not in guia for guia in result["guias_emitidas"])
    # Campos no topo: a primeira guia, não a última.
    assert result["codigo_de_barras"] == "111"
    assert result["link"] == "a.pdf"


@pytest.mark.asyncio
async def test_processar_registros_ignora_resposta_vazia_da_pgm(
    divida_module, monkeypatch
):
    """`pgm_api` devolve {"success": True} quando a PGM não retorna nada."""

    async def fake_pgm_api(endpoint, consumidor, data):
        return {"success": True}

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    result = await divida_module.processar_registros(
        endpoint="v2/guias",
        consumidor="emitir",
        parametros_entrada={"origem_solicitação": 0},
    )

    assert result["api_resposta_sucesso"] is False
    assert result["api_descricao_erro"] == divida_module.MENSAGEM_SEM_GUIA


@pytest.mark.asyncio
async def test_processar_registros_sem_guia_vira_erro(divida_module, monkeypatch):
    """Sucesso sem guia nenhuma deixaria o cidadão sem nada para pagar."""

    async def fake_pgm_api(endpoint, consumidor, data):
        return []

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    result = await divida_module.processar_registros(
        endpoint="v2/guias",
        consumidor="emitir",
        parametros_entrada={"origem_solicitação": 0},
    )

    assert result["api_resposta_sucesso"] is False
    assert result["api_descricao_erro"] == divida_module.MENSAGEM_SEM_GUIA


@pytest.mark.asyncio
async def test_emitir_guia_wrappers_and_consultar_debitos(divida_module, monkeypatch):
    async def fake_da_emitir_guia(parameters, tipo):
        return {"origem_solicitação": 0, "tipo": tipo}

    async def fake_processar(endpoint, consumidor, parametros_entrada):
        return {
            "api_resposta_sucesso": True,
            "endpoint": endpoint,
            "payload": parametros_entrada,
        }

    monkeypatch.setattr(divida_module, "da_emitir_guia", fake_da_emitir_guia)
    monkeypatch.setattr(divida_module, "processar_registros", fake_processar)

    result = await divida_module.emitir_guia_a_vista({})
    assert result["endpoint"].endswith("/avista")

    result = await divida_module.emitir_guia_regularizacao({})
    assert result["endpoint"].endswith("/regularizacao")

    async def fake_none_entrada(parameters, tipo):
        return None

    monkeypatch.setattr(divida_module, "da_emitir_guia", fake_none_entrada)
    result = await divida_module.emitir_guia_a_vista({})
    assert result["api_resposta_sucesso"] is False

    async def fake_consulta(endpoint, consumidor, data):
        return {
            "enderecoImovel": "Rua X, 10",
            "debitosNaoParceladosComSaldoTotal": {
                "cdasNaoAjuizadasNaoParceladas": [
                    {"cdaId": "CDA-1", "valorSaldoTotal": "R$10"}
                ],
                "efsNaoParceladas": [
                    {
                        "numeroExecucaoFiscal": "EF-1",
                        "saldoExecucaoFiscalNaoParcelada": "R$20",
                    }
                ],
                "saldoTotalNaoParcelado": "R$30",
            },
            "guiasParceladasComSaldoTotal": {
                "guiasParceladas": [
                    {"numero": "GUIA-1", "dataUltimoPagamento": "01/04/2026"}
                ]
            },
            "naturezasDivida": ["IPTU"],
            "dataVencimento": "30/04/2026",
        }

    monkeypatch.setattr(divida_module, "pgm_api", fake_consulta)
    result = await divida_module.consultar_debitos(
        {"consulta_debitos": "inscricaoImobiliaria", "inscricaoImobiliaria": "18.2.3-4"}
    )
    assert result["api_resposta_sucesso"] is True
    assert result["lista_cdas"] == ["CDA-1"]
    assert result["lista_efs"] == ["EF-1"]
    assert result["lista_guias"] == ["GUIA-1"]
    assert result["total_itens_pagamento"] == 3

    result = await divida_module.consultar_debitos(
        {"consulta_debitos": "cpfCnpj", "cpfCnpj": "abc"}
    )
    assert result["api_resposta_sucesso"] is False

    result = await divida_module.consultar_debitos(
        {
            "consulta_debitos": "numeroAutoInfracao",
            "numeroAutoInfracao": "123",
            "anoAutoInfracao": "abc",
        }
    )
    assert result["api_resposta_sucesso"] is False


# Guia real de produção: PIX e código de barras da mesma emissão, ambos
# declarando R$ 4.825,43.
PIX_REAL = (
    "00020101021226850014br.gov.bcb.pix2563pix.santander.com.br/qr/v2/"
    "a2ecf2b0-c305-4a4c-8cb4-40561cff7e0b520400005303986540748"
    "25.435802BR5917PM RIO DE JANEIRO6014RIO DE JANEIRO62070503***63044CD6"
)
BARRAS_REAL = "81650000048-3 25433659202-0 60831418100-9 11098057426-0"
LINK_REAL = (
    "https://daminternet.rio.rj.gov.br//repositoriorelatorioscertidao/"
    "6a13bc0c-f48b-4459-858f-a836d673e210.pdf"
)


@pytest.mark.asyncio
async def test_guia_leva_valor_extraido_do_codigo_de_pagamento(
    divida_module, monkeypatch
):
    """
    CHATR-164: a PGM não devolve o valor da guia.

    A resposta de emissão traz só data, PDF, base64, código de barras e PIX —
    o valor está dentro dos dois últimos e é de lá que sai.
    """

    async def fake_pgm_api(endpoint, consumidor, data):
        return [
            {
                "dataVencimento": "31/08/2026",
                "pdf": LINK_REAL,
                "arquivoBase64": "JVBERi0xLjQK",
                "codigoDeBarras": BARRAS_REAL,
                "codigoQrEMVPix": PIX_REAL,
            }
        ]

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    result = await divida_module.processar_registros(
        endpoint="v2/guiapagamento/emitir/avista",
        consumidor="emitir-guia-vista",
        parametros_entrada={"origem_solicitação": 0, "cdas": ["94/009914/2026-00"]},
    )

    guia = result["guias_emitidas"][0]
    assert guia["valor"] == 4825.43
    # `$id` da PGM é numeração do Json.NET; o GUID do PDF é o que identifica.
    assert guia["id"] == "6a13bc0c-f48b-4459-858f-a836d673e210"


@pytest.mark.asyncio
async def test_guia_sem_valor_apuravel_ainda_e_entregue(divida_module, monkeypatch):
    """
    Guia sem valor extraível continua pagável: omiti-la esconderia do cidadão
    um débito em aberto. O valor vem nulo, e o consumidor decide o que exibir.
    """

    async def fake_pgm_api(endpoint, consumidor, data):
        return [
            {
                "dataVencimento": "31/08/2026",
                "pdf": "sem-guid.pdf",
                "codigoDeBarras": "",
                "codigoQrEMVPix": "nao-e-um-emv",
            }
        ]

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    result = await divida_module.processar_registros(
        endpoint="v2/guias",
        consumidor="emitir",
        parametros_entrada={"origem_solicitação": 0},
    )

    guia = result["guias_emitidas"][0]
    assert result["total_guias"] == 1
    assert guia["valor"] is None
    assert guia["id"] == ""
    assert guia["data_vencimento"] == "31/08/2026"


def test_itens_da_consulta_estrutura_cda_ef_e_guia(divida_module):
    """
    Amostra real de consulta com CDA, EF e guias parceladas.

    Só a CDA traz `naturezaDivida`. A EF tem apenas número e saldo, e a guia
    parcelada vem com `valorTotalGuia` vazio — daí os nulos.
    """
    itens = divida_module._itens_da_consulta(
        cdas=[
            {
                "cdaId": "01/184218/2026-00",
                "naturezaDivida": "IPTU/Taxas - Predial",
                "naturezaDividaGrupoId": "1",
                "valorSaldoPrincipal": "R$1.830,52",
                "valorSaldoHonorarios": "R$91,53",
                "valorSaldoTotal": "R$1.922,05",
            }
        ],
        efs=[
            {
                "numeroExecucaoFiscal": "0334852-76.2017.8.19.0001",
                "saldoExecucaoFiscalNaoParcelada": "R$24.897,81",
            }
        ],
        guias=[{"numero": "2026/0009656", "valorTotalGuia": ""}],
    )

    assert itens == [
        {
            "id": "01/184218/2026-00",
            "tipo": "cda",
            "natureza": "IPTU/Taxas - Predial",
            "natureza_id": "1",
            "valor": 1922.05,
        },
        {
            "id": "0334852-76.2017.8.19.0001",
            "tipo": "ef",
            "natureza": None,
            "natureza_id": None,
            "valor": 24897.81,
        },
        {
            "id": "2026/0009656",
            "tipo": "guia",
            "natureza": None,
            "natureza_id": None,
            "valor": None,
        },
    ]

    # A soma dos itens reproduz o saldo que a mesma resposta informa — é isso
    # que permite ao consumidor casar guia com natureza.
    assert round(itens[0]["valor"] + itens[1]["valor"], 2) == 26819.86


def test_itens_da_consulta_ignora_entrada_que_nao_e_item(divida_module):
    itens = divida_module._itens_da_consulta(
        cdas=["não é dict", None],
        efs=[],
        guias=[],
    )
    assert itens == []


# ===== Log da PGM sem situação fiscal (R2 do card de PII nos logs de prod) =====
#
# `pgm_api` logava a requisição e a resposta inteiras. O redator tirava nome,
# CPF e endereço, mas inscrição, bairro, CDA, número de execução fiscal, saldos e
# protesto saíam em claro: a situação fiscal de uma pessoa identificável pelo
# cadastro do imóvel. O log passa a ser uma lista positiva de forma e contagens.

INSCRICAO = "12345678"
CDA_ID = "01/999999/2024-00"
EF = "0123456-78.2019.8.19.0001"
GUIA_PARCELADA = "99/111111/2023-11"

RESPOSTA_CONSULTA = {
    "success": True,
    "data": {
        "nomeContribuinte": "FULANO DE TAL",
        "enderecoImovel": "RUA EXEMPLO 123",
        "bairroImovel": "TIJUCA",
        "debitosNaoParceladosComSaldoTotal": {
            "cdasNaoAjuizadasNaoParceladas": [
                {
                    "cdaId": CDA_ID,
                    "codigoInscricaoImobiliaria": INSCRICAO,
                    "valorSaldoTotal": "R$ 1.922,05",
                    "ehCdaProtestada": "Sim",
                }
            ],
            "efsNaoParceladas": [
                {"numeroExecucaoFiscal": EF, "saldoTotalNaoParcelado": "R$ 7.001,10"}
            ],
        },
        "guiasParceladasComSaldoTotal": {
            "guiasParceladas": [
                {
                    "numero": GUIA_PARCELADA,
                    "qtdPagas": 3,
                    "dataUltimoPagamento": "01/02/2026",
                }
            ]
        },
    },
}

# Valores que não podem aparecer em nenhuma linha de log da PGM.
VALORES_DE_NEGOCIO = (
    INSCRICAO,
    CDA_ID,
    EF,
    GUIA_PARCELADA,
    "TIJUCA",
    "1.922,05",
    "7.001,10",
    "01/02/2026",
    "FULANO",
    "RUA EXEMPLO",
)


@pytest.fixture
def logs_pgm(divida_module, monkeypatch):
    """Substitui o logger do módulo e guarda as mensagens por nível."""
    registros = {"info": [], "error": []}
    monkeypatch.setattr(
        divida_module,
        "logger",
        types.SimpleNamespace(
            info=lambda mensagem, *_a, **_k: registros["info"].append(mensagem),
            error=lambda mensagem, *_a, **_k: registros["error"].append(mensagem),
        ),
    )
    return registros


def _resumos_pgm(registros):
    return [
        m
        for m in registros["info"]
        if isinstance(m, dict) and m.get("event") == "pgm_api_resposta"
    ]


def _token_falso(resposta):
    async def fake_internal_request(url, method, request_kwargs, **_kwargs):
        if url.endswith("/security/token"):
            return {"access_token": "token-123"}
        return resposta

    return fake_internal_request


@pytest.mark.asyncio
async def test_pgm_api_loga_so_forma_e_contagens(divida_module, monkeypatch, logs_pgm):
    monkeypatch.setattr(
        divida_module, "internal_request", _token_falso(RESPOSTA_CONSULTA)
    )

    await divida_module.pgm_api(
        endpoint="v2/cdas/dividas-contribuinte",
        consumidor="consultar-dividas-contribuinte",
        data={
            "origem_solicitação": 0,
            "inscricaoImobiliaria": INSCRICAO,
            "cdas": [CDA_ID],
            "efs": [EF],
        },
    )

    assert _resumos_pgm(logs_pgm) == [
        {
            "event": "pgm_api_resposta",
            "endpoint": "v2/cdas/dividas-contribuinte",
            "parametros": {
                "campos": ["cdas", "efs", "inscricaoImobiliaria", "origem_solicitação"],
                "qtd_cdas": 1,
                "qtd_efs": 1,
            },
            "success": True,
            "resposta": {
                "tipo": "objeto",
                "campos": [
                    "bairroImovel",
                    "debitosNaoParceladosComSaldoTotal",
                    "enderecoImovel",
                    "guiasParceladasComSaldoTotal",
                    "nomeContribuinte",
                ],
                "qtd_cdas": 1,
                "qtd_efs": 1,
                "qtd_parcelamentos": 1,
            },
        }
    ]
    todas = " ".join(str(m) for m in logs_pgm["info"] + logs_pgm["error"])
    for valor in VALORES_DE_NEGOCIO:
        assert valor not in todas


@pytest.mark.asyncio
async def test_pgm_api_resumo_de_erro_e_de_resposta_vazia(
    divida_module, monkeypatch, logs_pgm
):
    monkeypatch.setattr(
        divida_module,
        "internal_request",
        _token_falso({"success": False, "data": [{"key": "ef", "value": "Erro A"}]}),
    )
    await divida_module.pgm_api(endpoint="v2/x", consumidor="x", data={"efs": [EF]})

    monkeypatch.setattr(divida_module, "internal_request", _token_falso(None))
    await divida_module.pgm_api(endpoint="v2/y", consumidor="x", data=None)

    erro, vazio = _resumos_pgm(logs_pgm)
    assert erro["success"] is False
    assert erro["parametros"] == {"campos": ["efs"], "qtd_efs": 1}
    assert erro["resposta"] == {
        "tipo": "lista",
        "qtd_registros": 1,
        "campos": ["key", "value"],
    }
    assert vazio["parametros"] == {"campos": []}
    assert vazio["resposta"] == {"tipo": "NoneType"}
    assert "success" not in vazio
    assert EF not in str(erro)


@pytest.mark.asyncio
async def test_processar_registros_sem_guia_loga_resumo_e_nao_a_resposta(
    divida_module, monkeypatch, logs_pgm
):
    async def fake_pgm_api(endpoint, consumidor, data):
        return [{"cdaId": CDA_ID, "valorSaldoTotal": "R$ 1.922,05"}]

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    await divida_module.processar_registros(
        endpoint="v2/guias", consumidor="emitir", parametros_entrada={"cdas": [CDA_ID]}
    )

    assert logs_pgm["error"] == [
        {
            "event": "processar_registros_sem_guia",
            "endpoint": "v2/guias",
            "resposta": {
                "tipo": "lista",
                "qtd_registros": 1,
                "campos": ["cdaId", "valorSaldoTotal"],
            },
        }
    ]


@pytest.mark.parametrize(
    "parametros,esperado",
    [
        (None, {"tipo": "NoneType"}),
        ("cpfCnpj=123", {"tipo": "str"}),
        ([CDA_ID], {"tipo": "list"}),
        ({"cdas": "nao-e-lista"}, {"campos": ["cdas"]}),
        ({"guias": (GUIA_PARCELADA,)}, {"campos": ["guias"], "qtd_guias": 1}),
        ({1: "x"}, {"campos": ["1"]}),
    ],
)
def test_resumir_parametros_pgm_aceita_qualquer_forma(
    divida_module, parametros, esperado
):
    assert divida_module.resumir_parametros_pgm(parametros) == esperado


@pytest.mark.parametrize(
    "dados,esperado",
    [
        (None, {"tipo": "NoneType"}),
        ("texto", {"tipo": "str"}),
        (42, {"tipo": "int"}),
        ([], {"tipo": "lista", "qtd_registros": 0, "campos": []}),
        (
            ["solto", {"a": 1}, None, {"b": 2, "a": 3}],
            {"tipo": "lista", "qtd_registros": 4, "campos": ["a", "b"]},
        ),
        (
            {
                "debitosNaoParceladosComSaldoTotal": "inesperado",
                "guiasParceladasComSaldoTotal": {"guiasParceladas": None},
            },
            {
                "tipo": "objeto",
                "campos": [
                    "debitosNaoParceladosComSaldoTotal",
                    "guiasParceladasComSaldoTotal",
                ],
            },
        ),
        (
            {"debitosNaoParceladosComSaldoTotal": {"efsNaoParceladas": []}},
            {
                "tipo": "objeto",
                "campos": ["debitosNaoParceladosComSaldoTotal"],
                "qtd_efs": 0,
            },
        ),
    ],
)
def test_resumir_resposta_pgm_aceita_qualquer_forma(divida_module, dados, esperado):
    """A PGM devolve objeto, lista ou nada; o resumo nunca pode levantar, senão
    derruba a consulta do cidadão por causa de uma linha de log."""
    assert divida_module.resumir_resposta_pgm(dados) == esperado


# Os `parameters` da v1 levam `dicionario_itens` e `lista_cdas`/`lista_efs`, com
# os números de CDA e de execução fiscal, e toda emissão pelo workflow do agente
# passa por aqui. O log guarda só os nomes dos campos.

PARAMETROS_EMISSAO = {
    "dicionario_itens": f'{{"1": "{CDA_ID}", "2": "{EF}"}}',
    "lista_cdas": f'["{CDA_ID}"]',
    "lista_efs": f'["{EF}"]',
    "lista_guias": "",
    "apenas_um_item": "1",
}
CAMPOS_EMISSAO = sorted(PARAMETROS_EMISSAO)


def _evento(registros, nome):
    return next(
        m
        for m in registros["info"] + registros["error"]
        if isinstance(m, dict) and m.get("event") == nome
    )


def _assert_sem_identificador(registros):
    todas = " ".join(str(m) for m in registros["info"] + registros["error"])
    for valor in (CDA_ID, EF, GUIA_PARCELADA, INSCRICAO):
        assert valor not in todas


@pytest.mark.asyncio
async def test_inicio_da_emissao_v1_nao_loga_os_identificadores(
    divida_module, monkeypatch, logs_pgm
):
    async def fake_pgm_api(endpoint, consumidor, data):
        return [{"codigoDeBarras": "836", "pdf": "https://pgm.example/g.pdf"}]

    monkeypatch.setattr(divida_module, "pgm_api", fake_pgm_api)
    await divida_module.emitir_guia_a_vista(dict(PARAMETROS_EMISSAO))

    assert _evento(logs_pgm, "da_emitir_guia_started") == {
        "event": "da_emitir_guia_started",
        "tipo": "a_vista",
        "parametros": {"campos": CAMPOS_EMISSAO},
    }
    _assert_sem_identificador(logs_pgm)


@pytest.mark.asyncio
async def test_item_malformado_nao_loga_os_identificadores(divida_module, logs_pgm):
    """
    `itens_informados` cru é texto que veio de fora: fica só o tipo dele. A
    exceção também sai do log, porque `float()` repete o valor na mensagem:
    `could not convert string to float: '[01/999999/2024-00'`.
    """
    resultado = await divida_module.emitir_guia_a_vista(
        {**PARAMETROS_EMISSAO, "itens_informados": f"[{CDA_ID}"}
    )

    assert resultado["api_resposta_sucesso"] is False
    parse_error = _evento(logs_pgm, "da_emitir_guia_parse_error")
    assert parse_error["itens_informados_tipo"] == "str"
    assert "itens_informados_raw" not in parse_error
    assert "parameters" not in parse_error
    assert "itens_informados" in parse_error["parametros"]["campos"]
    assert "parameters" not in _evento(logs_pgm, "emitir_guia_a_vista_error")
    _assert_sem_identificador(logs_pgm)


@pytest.mark.asyncio
async def test_lista_malformada_nao_loga_os_identificadores(divida_module, logs_pgm):
    resultado = await divida_module.da_emitir_guia(
        {**PARAMETROS_EMISSAO, "lista_cdas": f'["{CDA_ID}"'}, "a_vista"
    )

    assert resultado == {"opcao_invalida": True}
    assert _evento(logs_pgm, "da_emitir_guia_processing_error")["parametros"] == {
        "campos": CAMPOS_EMISSAO
    }
    _assert_sem_identificador(logs_pgm)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "funcao,evento",
    [
        ("emitir_guia_regularizacao", "emitir_guia_regularizacao_error"),
        ("emitir_guia_a_vista", "emitir_guia_a_vista_error"),
    ],
)
async def test_falha_na_emissao_nao_loga_os_identificadores(
    divida_module, monkeypatch, logs_pgm, funcao, evento
):
    async def explode(parameters, tipo):
        raise RuntimeError("falha simulada")

    monkeypatch.setattr(divida_module, "da_emitir_guia", explode)
    resultado = await getattr(divida_module, funcao)(dict(PARAMETROS_EMISSAO))

    assert resultado["api_resposta_sucesso"] is False
    assert _evento(logs_pgm, evento) == {
        "event": evento,
        "error_type": "RuntimeError",
        "parametros": {"campos": CAMPOS_EMISSAO},
    }
    _assert_sem_identificador(logs_pgm)


@pytest.mark.asyncio
async def test_falha_na_consulta_nao_loga_a_inscricao(
    divida_module, monkeypatch, logs_pgm
):
    async def explode(endpoint, consumidor, data):
        raise RuntimeError("falha simulada")

    monkeypatch.setattr(divida_module, "pgm_api", explode)
    resultado = await divida_module.consultar_debitos(
        {"consulta_debitos": "inscricaoImobiliaria", "inscricaoImobiliaria": INSCRICAO}
    )

    assert resultado["api_resposta_sucesso"] is False
    assert _evento(logs_pgm, "consultar_debitos_error")["parametros"] == {
        "campos": ["consulta_debitos", "inscricaoImobiliaria"]
    }
    _assert_sem_identificador(logs_pgm)


@pytest.mark.asyncio
async def test_excecao_no_decorator_nao_loga_os_identificadores(
    divida_module, logs_pgm
):
    @divida_module.log_execution_time
    async def explode(parameters):
        raise RuntimeError("falha simulada")

    with pytest.raises(RuntimeError, match="falha simulada"):
        await explode(dict(PARAMETROS_EMISSAO))

    falha = _evento(logs_pgm, "request_failed")
    assert "parameters" not in falha
    assert falha["error_type"] == "RuntimeError"
    assert falha["parametros"] == {"campos": CAMPOS_EMISSAO}
    _assert_sem_identificador(logs_pgm)


# --- Orçamento de tempo da PGM (CHATR-505) ----------------------------------


class _Relogio:
    """`time.monotonic` controlado: cada chamada a `internal_request` avança."""

    def __init__(self):
        self.agora = 1000.0

    def monotonic(self):
        return self.agora


def _com_relogio(divida_module, monkeypatch):
    relogio = _Relogio()
    monkeypatch.setattr(
        divida_module, "time", types.SimpleNamespace(monotonic=relogio.monotonic)
    )
    return relogio


def _captura_erros(divida_module, monkeypatch):
    erros = []
    monkeypatch.setattr(
        divida_module,
        "logger",
        types.SimpleNamespace(info=lambda *a, **k: None, error=erros.append),
    )
    return erros


@pytest.mark.asyncio
async def test_token_tem_teto_proprio_e_a_consulta_recebe_o_que_sobra(
    divida_module, monkeypatch
):
    relogio = _com_relogio(divida_module, monkeypatch)
    prazos = {}

    async def fake(url, method, request_kwargs, timeout):
        fase = "token" if url.endswith("/security/token") else "consulta"
        prazos[fase] = timeout
        if fase == "token":
            relogio.agora += 12.0  # o token demorou 12s
            return {"access_token": "token-123"}
        return {"success": True, "data": {"ok": True}}

    monkeypatch.setattr(divida_module, "internal_request", fake)

    assert await divida_module.pgm_api(endpoint="v2/teste", consumidor="x") == {
        "ok": True
    }
    assert prazos["token"].read == 15.0
    assert prazos["token"].connect == 5.0
    assert prazos["consulta"].read == pytest.approx(38.0)  # 50 - 12


@pytest.mark.asyncio
async def test_orcamento_esgotado_no_token_nao_chama_a_consulta(
    divida_module, monkeypatch
):
    relogio = _com_relogio(divida_module, monkeypatch)
    erros = _captura_erros(divida_module, monkeypatch)
    chamadas = []

    async def fake(url, method, request_kwargs, timeout):
        chamadas.append(url)
        relogio.agora += 51.0
        return {"access_token": "token-123"}

    monkeypatch.setattr(divida_module, "internal_request", fake)

    result = await divida_module.pgm_api(endpoint="v2/teste", consumidor="x")

    assert result["erro"] is True
    assert "temporariamente indisponível" in result["motivos"]
    assert len(chamadas) == 1
    [log] = erros
    assert log["event"] == "pgm_api_timeout_error"
    assert log["fase"] == "consulta"
    assert log["duracao_s"] == 51.0


@pytest.mark.asyncio
async def test_timeout_do_httpx_vira_falha_tratada_com_a_fase(
    divida_module, monkeypatch
):
    """Antes, `str(httpx.ReadTimeout(""))` não tinha "timeout" e a exceção
    subia crua; agora é falha tratada, com a fase no log."""
    erros = _captura_erros(divida_module, monkeypatch)

    async def fake(url, method, request_kwargs, timeout):
        raise divida_module.httpx.ReadTimeout("")

    monkeypatch.setattr(divida_module, "internal_request", fake)

    result = await divida_module.pgm_api(endpoint="v2/teste", consumidor="x")

    assert result["erro"] is True
    assert erros[0]["fase"] == "token"
    assert erros[0]["error_type"] == "ReadTimeout"


@pytest.mark.asyncio
async def test_rede_de_seguranca_corta_resposta_que_passa_do_orcamento(
    divida_module, monkeypatch
):
    """O prazo do httpx vale por leitura de socket; o `asyncio.timeout` com
    folga garante o teto mesmo com uma resposta a conta-gotas."""
    import asyncio

    monkeypatch.setattr(divida_module.env, "PGM_TOTAL_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(divida_module, "_PGM_FOLGA_S", 0.05)
    erros = _captura_erros(divida_module, monkeypatch)

    async def fake(url, method, request_kwargs, timeout):
        await asyncio.sleep(5)

    monkeypatch.setattr(divida_module, "internal_request", fake)

    inicio = asyncio.get_running_loop().time()
    result = await divida_module.pgm_api(endpoint="v2/teste", consumidor="x")

    assert asyncio.get_running_loop().time() - inicio < 1.0
    assert result["erro"] is True
    assert erros[0]["fase"] == "token"
