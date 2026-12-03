"""Citações da busca via Gemini com `grounding_metadata` incompleto.

Em nov/2026 o Gemini respondeu com `finish_reason=STOP`, fontes resolvidas e
`grounding_supports = None`: `get_citations` iterava o `None` e o `TypeError` chegava
ao Salesforce como `Error calling tool 'google_search'` (8 vezes de 04 a 19/11).
Campo opcional ausente vale como lista vazia, e uma falha ao montar as citações
devolve o texto do Gemini sem fontes, no mesmo formato de saída da tool.

As respostas usam os tipos reais do SDK (`google.genai.types`), que deixam `None`
em todo campo não preenchido, como chega em produção.
"""

import asyncio
import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest
from google.genai import types as genai_types

# Importados de verdade antes dos stubs de `src.config`/`src.utils.log` da fixture,
# pelo mesmo motivo de `test_google_search_retry.py`.
from src.observability import tracing  # noqa: F401
from src.config import gemini_search

PROJECT_ROOT = Path(__file__).resolve().parents[4]
GEMINI_MODULE_PATH = (
    PROJECT_ROOT / "src" / "tools" / "google_search" / "gemini_service.py"
)

TEXTO = "O IPTU 2026 pode ser pago em até 10 cotas."
URI = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
URL = "https://carioca.rio/servicos/iptu"
SEM_FONTE = "não consegui encontrar informações confiáveis"


def _chunk(uri=URI, title="carioca.rio", domain="carioca.rio"):
    return genai_types.GroundingChunk(
        web=genai_types.GroundingChunkWeb(uri=uri, title=title, domain=domain)
    )


def _support(start=0, end=len(TEXTO), indices=(0,), segment=True):
    return genai_types.GroundingSupport(
        segment=genai_types.Segment(start_index=start, end_index=end)
        if segment
        else None,
        grounding_chunk_indices=list(indices),
    )


def _resposta(metadata, texto=TEXTO):
    return genai_types.GenerateContentResponse(
        candidates=[
            genai_types.Candidate(
                content=genai_types.Content(parts=[genai_types.Part(text=texto)]),
                finish_reason=genai_types.FinishReason.STOP,
                grounding_metadata=metadata,
            )
        ]
    )


def _metadata(**campos):
    return genai_types.GroundingMetadata(web_search_queries=["iptu 2026 rio"], **campos)


RESOLVIDAS = {URI: {"url": URL, "error": None}}


class _Logger:
    def __init__(self):
        self.warnings = []

    def warning(self, msg, *_a, **_k):
        self.warnings.append(msg)

    def info(self, *_a, **_k):
        pass

    debug = error = exception = info


@pytest.fixture
def gemini(monkeypatch):
    """Carrega gemini_service.py com a rede falsa e o pós-processamento real."""
    env_stub = types.SimpleNamespace(
        GEMINI_API_KEY="test-gemini-key",
        GEMINI_SEARCH_CONFIG=gemini_search.DEFAULT_CONFIG,
        GEMINI_SEARCH_RETRY_BASE_SECONDS=2.0,
        GEMINI_SEARCH_RETRY_MAX_BACKOFF_SECONDS=16.0,
        IS_LOCAL=False,
        TYPESENSE_ACTIVE="false",
        TYPESENSE_HUB_SEARCH_URL="",
        TYPESENSE_PARAMETERS="none",
    )
    logger = _Logger()

    async def fake_send_api_error(**_kwargs):
        return True

    monkeypatch.setitem(sys.modules, "src.config", types.SimpleNamespace(env=env_stub))
    monkeypatch.setitem(sys.modules, "src.config.env", env_stub)
    monkeypatch.setitem(
        sys.modules, "src.utils.log", types.SimpleNamespace(logger=logger)
    )
    monkeypatch.setitem(
        sys.modules,
        "src.utils.error_interceptor",
        types.SimpleNamespace(
            interceptor=lambda *_a, **_k: lambda func: func,
            send_api_error=fake_send_api_error,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "src.utils.http_client",
        types.SimpleNamespace(InterceptedHTTPClient=object),
    )

    spec = importlib.util.spec_from_file_location(
        "test_gemini_citations_module", GEMINI_MODULE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "test_gemini_citations_module", module)
    spec.loader.exec_module(module)

    resolvidas = dict(RESOLVIDAS)

    async def fake_resolve_urls(urls_to_resolve):
        uris = {c.web.uri for c in urls_to_resolve}
        return {uri: resolvidas[uri] for uri in uris if uri in resolvidas}

    monkeypatch.setattr(module, "resolve_urls", fake_resolve_urls)

    def buscar(metadata, texto=TEXTO):
        async def generate_content(**_kwargs):
            return _resposta(metadata, texto)

        module.gemini_service.client = types.SimpleNamespace(
            aio=types.SimpleNamespace(
                models=types.SimpleNamespace(generate_content=generate_content)
            )
        )
        return asyncio.run(module.gemini_service.google_search(query="iptu 2026"))

    return types.SimpleNamespace(
        module=module, buscar=buscar, logger=logger, resolvidas=resolvidas
    )


# --- get_citations ---------------------------------------------------------------


def test_citacao_com_metadata_completo(gemini):
    metadata = _metadata(grounding_chunks=[_chunk()], grounding_supports=[_support()])

    citations = gemini.module.get_citations(_resposta(metadata), RESOLVIDAS)

    assert citations == [
        {
            "start_index": 0,
            "end_index": len(TEXTO),
            "segments": [{"label": "carioca.rio", "uri": URI, "url": URL}],
        }
    ]


def test_sem_grounding_metadata_nao_ha_citacao(gemini):
    assert gemini.module.get_citations(_resposta(None), RESOLVIDAS) == []


def test_grounding_supports_none_nao_ha_citacao(gemini):
    """O caso de produção: metadata preenchido, chunks resolvidos, supports None."""
    metadata = _metadata(grounding_chunks=[_chunk()], grounding_supports=None)

    assert gemini.module.get_citations(_resposta(metadata), RESOLVIDAS) == []


def test_grounding_chunks_none_ignora_os_indices(gemini):
    metadata = _metadata(grounding_chunks=None, grounding_supports=[_support()])

    citations = gemini.module.get_citations(_resposta(metadata), RESOLVIDAS)

    assert citations == [{"start_index": 0, "end_index": len(TEXTO), "segments": []}]


def test_suporte_sem_segment_e_pulado(gemini):
    metadata = _metadata(
        grounding_chunks=[_chunk()],
        grounding_supports=[_support(segment=False), _support(start=None, end=5)],
    )

    citations = gemini.module.get_citations(_resposta(metadata), RESOLVIDAS)

    assert [(c["start_index"], c["end_index"]) for c in citations] == [(0, 5)]


def test_segment_sem_end_index_e_pulado(gemini):
    metadata = _metadata(
        grounding_chunks=[_chunk()], grounding_supports=[_support(end=None)]
    )

    assert gemini.module.get_citations(_resposta(metadata), RESOLVIDAS) == []


@pytest.mark.parametrize(
    "chunk",
    [
        genai_types.GroundingChunk(web=None),
        _chunk(uri=None),
        _chunk(uri="nao-resolvida"),
    ],
    ids=["sem-web", "sem-uri", "fora-do-mapa"],
)
def test_chunk_sem_fonte_utilizavel_fica_fora(gemini, chunk):
    metadata = _metadata(
        grounding_chunks=[chunk, _chunk()],
        grounding_supports=[_support(indices=[0, 1, 7])],
    )

    citations = gemini.module.get_citations(_resposta(metadata), RESOLVIDAS)

    assert citations[0]["segments"] == [
        {"label": "carioca.rio", "uri": URI, "url": URL}
    ]


# --- _resposta_com_fontes (pela tool inteira) -------------------------------------


def test_busca_com_citacoes_mantem_o_formato(gemini):
    result = gemini.buscar(
        _metadata(grounding_chunks=[_chunk()], grounding_supports=[_support()])
    )

    assert result["success"] is True
    assert result["text"].startswith(TEXTO + " [1]")
    assert URL in result["text"]
    assert result["sources"] == [
        {"label": "carioca.rio", "uri": URI, "url": URL, "index": 1}
    ]
    assert result["web_search_queries"] == ["iptu 2026 rio"]


def test_busca_sem_grounding_metadata_responde_sem_fonte(gemini):
    result = gemini.buscar(None)

    assert result["success"] is True
    assert SEM_FONTE in result["text"]
    assert result["sources"] == []


def test_busca_com_grounding_supports_none_nao_quebra(gemini):
    """Regressão do `TypeError: 'NoneType' object is not iterable` de nov/2026."""
    result = gemini.buscar(
        _metadata(grounding_chunks=[_chunk()], grounding_supports=None)
    )

    assert result["success"] is True
    assert result["text"].startswith(TEXTO)
    assert result["sources"] == []
    assert result["web_search_queries"] == ["iptu 2026 rio"]


def test_busca_com_grounding_chunks_none_responde_sem_fonte(gemini):
    result = gemini.buscar(
        _metadata(grounding_chunks=None, grounding_supports=[_support()])
    )

    assert result["success"] is True
    assert SEM_FONTE in result["text"]
    assert result["sources"] == []


def test_busca_com_suporte_sem_segment_usa_os_demais(gemini):
    result = gemini.buscar(
        _metadata(
            grounding_chunks=[_chunk()],
            grounding_supports=[_support(segment=False), _support()],
        )
    )

    assert result["success"] is True
    assert [s["url"] for s in result["sources"]] == [URL]


def test_falha_ao_montar_citacoes_devolve_o_texto_sem_fontes(gemini, monkeypatch):
    """Qualquer outro formato inesperado: a tool responde, sem citação, com aviso."""

    def quebra(**_kwargs):
        raise TypeError("'NoneType' object is not iterable")

    monkeypatch.setattr(gemini.module, "get_citations", quebra)

    result = gemini.buscar(
        _metadata(grounding_chunks=[_chunk()], grounding_supports=[_support()])
    )

    assert result["success"] is True
    assert result["text"] == TEXTO
    assert result["sources"] == []
    assert result["web_search_queries"] == ["iptu 2026 rio"]
    assert set(result) >= {"id", "model", "query", "tokens_metadata", "finish_reason"}
    assert any("Falha ao montar as citações" in w for w in gemini.logger.warnings)


# --- Whitelist de domínios: corte do texto (CHATR-453) ------------------------------
#
# Com a whitelist preenchida, sai do texto o trecho cujo suporte só tem fontes
# barradas. Os índices do grounding são em bytes, como na Gemini API: com acento,
# o marcador de citação cai deslocado, às vezes dentro do trecho barrado.

URI_BLOG = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/blog"
URL_BLOG = "https://blog.exemplo.com.br/iptu"
FORA_DO_ESCOPO = "vêm de fontes que estão fora do escopo"

APROVADA = "O IPTU 2026 pode ser pago em até 10 cotas."
BARRADA = "Um blog diz que há desconto extra para quem paga à vista."
MISTA = "O pagamento é feito pelo Carioca Digital."
SEM_SUPORTE = "Confira os prazos."
TEXTO_MISTO = f"{APROVADA} {BARRADA} {MISTA} {SEM_SUPORTE}"


def _sem_marcadores(texto):
    """O texto sem os marcadores de citação, que o índice em bytes desloca."""
    return re.sub(r" \[\d+\]", "", texto)


def _trecho(texto, trecho, indices, com_texto=True):
    """Suporte do trecho, com índices em bytes como a Gemini API devolve."""
    inicio = len(texto[: texto.index(trecho)].encode())
    return genai_types.GroundingSupport(
        segment=genai_types.Segment(
            start_index=inicio,
            end_index=inicio + len(trecho.encode()),
            text=trecho if com_texto else None,
        ),
        grounding_chunk_indices=list(indices),
    )


def _metadata_misto(texto=TEXTO_MISTO, barrada=BARRADA, com_texto=True):
    """Chunk 0 é da prefeitura (aprovado); chunk 1, de um blog (barrado)."""
    return _metadata(
        grounding_chunks=[
            _chunk(),
            _chunk(uri=URI_BLOG, title="blog.exemplo.com.br", domain=None),
        ],
        grounding_supports=[
            _trecho(texto, APROVADA, [0]),
            _trecho(texto, barrada, [1], com_texto=com_texto),
            _trecho(texto, MISTA, [0, 1]),
        ],
    )


@pytest.fixture
def com_whitelist(gemini, monkeypatch):
    dominios = gemini.module.filtro_de_dominios
    monkeypatch.setattr(
        dominios,
        "domain_filter",
        dominios.FiltroDeDominios(whitelist=["carioca.rio"]),
    )
    gemini.resolvidas[URI_BLOG] = {"url": URL_BLOG, "error": None}
    return gemini


def test_whitelist_tira_do_texto_o_trecho_so_de_fonte_barrada(com_whitelist):
    result = com_whitelist.buscar(_metadata_misto(), TEXTO_MISTO)

    texto = _sem_marcadores(result["text"])
    assert result["success"] is True
    assert BARRADA not in texto
    assert "blog" not in texto
    # O trecho com uma fonte aprovada fica, mesmo se a outra foi barrada; o
    # texto sem suporte nenhum também.
    assert APROVADA in texto
    assert MISTA in texto
    assert SEM_SUPORTE in texto
    assert [s["url"] for s in result["sources"]] == [URL]
    assert "  " not in result["text"]


def test_whitelist_marcador_deslocado_para_dentro_do_trecho_barrado_fica(
    com_whitelist,
):
    """Com "até" antes, o índice em bytes passa do fim da frase aprovada e o
    marcador dela cai na primeira palavra da barrada. Ele fica no ponto do corte."""
    result = com_whitelist.buscar(_metadata_misto(), TEXTO_MISTO)

    assert f"{APROVADA} [1] {MISTA}" in result["text"]


def test_whitelist_item_de_lista_barrado_sai_com_a_linha(com_whitelist):
    texto = "Documentos:\n- RG\n- Declaração do blog\n- CPF"
    metadata = _metadata(
        grounding_chunks=[
            _chunk(),
            _chunk(uri=URI_BLOG, title="blog.exemplo.com.br", domain=None),
        ],
        grounding_supports=[
            _trecho(texto, "RG", [0]),
            _trecho(texto, "Declaração do blog", [1]),
            _trecho(texto, "CPF", [0]),
        ],
    )

    result = com_whitelist.buscar(metadata, texto)

    corpo = result["text"].split("**Sources:**")[0]
    assert "blog" not in corpo
    assert "\n- \n" not in corpo
    assert "\n\n- " not in corpo
    assert corpo.startswith("Documentos:\n- RG")
    assert "- CPF" in corpo


def test_whitelist_sem_fonte_aprovada_responde_fora_do_escopo(com_whitelist):
    metadata = _metadata(
        grounding_chunks=[
            _chunk(uri=URI_BLOG, title="blog.exemplo.com.br", domain=None)
        ],
        grounding_supports=[_support(indices=[0])],
    )

    result = com_whitelist.buscar(metadata)

    assert FORA_DO_ESCOPO in result["text"]
    assert result["sources"] == []


def test_whitelist_trecho_que_nao_se_acha_no_texto_descarta_a_resposta(
    com_whitelist,
):
    """Falha fechada: sem achar o trecho, não há garantia de que ele saiu."""
    result = com_whitelist.buscar(_metadata_misto(com_texto=False), TEXTO_MISTO)

    assert FORA_DO_ESCOPO in result["text"]
    assert BARRADA not in result["text"]
    assert result["sources"] == []
    assert any("não encontrado no texto" in w for w in com_whitelist.logger.warnings)


def test_whitelist_sem_supports_nao_devolve_o_texto(com_whitelist):
    """Sem citação, o texto não tem como ser ligado a uma fonte aprovada."""
    result = com_whitelist.buscar(
        _metadata(grounding_chunks=[_chunk()], grounding_supports=None)
    )

    assert FORA_DO_ESCOPO in result["text"]
    assert TEXTO not in result["text"]


def test_whitelist_falha_ao_montar_citacoes_nao_devolve_o_texto(
    com_whitelist, monkeypatch
):
    def quebra(**_kwargs):
        raise TypeError("'NoneType' object is not iterable")

    monkeypatch.setattr(com_whitelist.module, "get_citations", quebra)

    result = com_whitelist.buscar(
        _metadata(grounding_chunks=[_chunk()], grounding_supports=[_support()])
    )

    assert result["success"] is True
    assert SEM_FONTE in result["text"]
    assert TEXTO not in result["text"]
    assert result["sources"] == []


def test_sem_whitelist_o_texto_de_fonte_barrada_fica(gemini, monkeypatch):
    """Com a whitelist vazia, nada muda: a blacklist corta só o link."""
    dominios = gemini.module.filtro_de_dominios
    monkeypatch.setattr(
        dominios,
        "domain_filter",
        dominios.FiltroDeDominios(blacklist=["blog.exemplo.com.br"]),
    )
    gemini.resolvidas[URI_BLOG] = {"url": URL_BLOG, "error": None}

    result = gemini.buscar(_metadata_misto(), TEXTO_MISTO)

    assert BARRADA in _sem_marcadores(result["text"])
    assert URL_BLOG not in result["text"]
    assert [s["url"] for s in result["sources"]] == [URL]
