"""Filtro de domínios das fontes da tool `google_search` (CHATR-314 e CHATR-453).

Duas listas de domínios, lidas de `domain_filter.yaml`:

- **whitelist** (CHATR-453): preenchida, só fica a fonte de um domínio da lista.
  Vazia, toda fonte passa, salvo o que a blacklist vetar;
- **blacklist** (CHATR-314): a fonte de um domínio da lista sai, mesmo que a
  whitelist a tenha deixado passar. Um domínio permitido pode ter um subdomínio
  que não deve ser fonte (`gov.br` e a prefeitura de outro município).

A blacklist substituiu a variável de ambiente `LINK_BLACKLIST`, que tinha dois
problemas:

- comparava por trecho de texto, então `x.com` barrava `netflix.com`, `fedex.com`
  e `dropbox.com`;
- o valor de produção morava no Infisical, fora de qualquer revisão.

A comparação é por domínio nas duas listas: a entrada casa com o próprio domínio
e com os subdomínios dele (`facebook.com` pega `m.facebook.com`, mas não
`notfacebook.com`). O YAML é versionado no repositório e lido uma única vez no
import, como o `query_filter.yaml` do CHATR-294. Na requisição a checagem é só
comparação em memória.

Fora das listas, fixa no código: a página de resultados do Google
(`google.com/search`) nunca é fonte.

A Gemini API não restringe a busca por domínio (não há `include_domains` nem
`exclude_domains`): o filtro age nas fontes que a busca devolveu. Quem decide o
que acontece com o texto escrito a partir de uma fonte barrada é o
`gemini_service`.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

import yaml

from src.tools.google_search.query_filter import lista_de_textos
from src.utils.log import logger

CONFIG_PATH = Path(__file__).with_name("domain_filter.yaml")

# Nome de host em minúsculas: rótulos de letras, dígitos e hífen separados por
# ponto, com pelo menos um ponto. Entrada fora disso (com esquema, caminho ou
# espaço) nunca casaria com nada e indica erro de digitação no YAML.
_HOST_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")

MOTIVO_BLACKLIST = "blacklist"
MOTIVO_WHITELIST = "whitelist"
MOTIVO_BUSCA_DO_GOOGLE = "busca_do_google"

# Regra fixa, fora do YAML: a página de resultados do Google nunca é fonte. Foi
# 7,1% das fontes citadas em produção de 19 a 26/10/2026, e a `LINK_BLACKLIST`
# não tinha como pegá-la sem barrar o próprio link de redirect do grounding, que
# também é do google.com.
PAGINA_DE_BUSCA_DO_GOOGLE = "google.com/search"


@dataclass(frozen=True)
class Bloqueio:
    """Por que uma fonte saiu. `dominio` é a entrada da blacklist que casou, o
    domínio que ficou fora da whitelist ou a página de busca do Google; vai para
    log e span, nunca para a resposta."""

    motivo: str
    dominio: str


def normalizar_dominio(valor: str | None) -> str:
    """Forma canônica de um domínio: minúsculas, sem espaços nas bordas, sem o
    ponto final do FQDN e sem o `www.` do início."""
    dominio = (valor or "").strip().lower().rstrip(".")
    if dominio.startswith("www."):
        dominio = dominio[len("www.") :]
    return dominio


def parece_dominio(valor: str | None) -> bool:
    """Se o texto, já normalizado, tem forma de nome de host."""
    return bool(_HOST_RE.match(normalizar_dominio(valor)))


def host_da_url(url: str | None) -> str:
    """Host normalizado da URL; vazio quando ela não tem host ou não é válida."""
    try:
        return normalizar_dominio(urlparse(url or "").hostname)
    except ValueError:
        return ""


def eh_pagina_de_busca_do_google(url: str | None) -> bool:
    """URL da página de resultados do Google: `google.com/search`, com ou sem
    `www.` e em qualquer subdomínio do google.com."""
    try:
        parsed = urlparse(url or "")
        host = normalizar_dominio(parsed.hostname)
    except ValueError:
        return False
    eh_google = host == "google.com" or host.endswith(".google.com")
    return eh_google and parsed.path.rstrip("/") == "/search"


def dominio_da_fonte(web) -> str | None:
    """Domínio que o grounding declara para a fonte (`chunk.web`), ou `None`
    quando ele é desconhecido.

    Usa `web.domain`. O Gemini API não preenche esse campo (o SDK avisa, e em
    26/10/2026 ele veio `None` em todas as fontes de uma busca real); nesse caso
    vale o `title`, que lá costuma trazer o domínio do site (`globo.com` para
    uma página do g1), mas só quando tem forma de domínio: um título comum
    (`Prefeitura de Niterói - Matrícula 2027`) não diz de onde a fonte vem.
    """
    dominio = getattr(web, "domain", None)
    if dominio:
        return normalizar_dominio(dominio)
    titulo = getattr(web, "title", None)
    return normalizar_dominio(titulo) if parece_dominio(titulo) else None


class ListaDeDominios:
    """Conjunto de domínios comparados por domínio ou subdomínio.

    A busca percorre os sufixos do host, do mais longo para o mais curto
    (`a.b.globo.com`, `b.globo.com`, `globo.com`, `com`): custo proporcional ao
    número de rótulos do host, não ao tamanho da lista.
    """

    def __init__(self, dominios: Iterable[str], nome: str):
        normalizados = []
        for valor in dominios:
            dominio = normalizar_dominio(valor)
            if not _HOST_RE.match(dominio):
                raise ValueError(f"Domínio inválido na {nome}: {valor!r}")
            normalizados.append(dominio)
        self._dominios = frozenset(normalizados)

    def __len__(self) -> int:
        return len(self._dominios)

    def __contains__(self, dominio: str) -> bool:
        return normalizar_dominio(dominio) in self._dominios

    def __iter__(self):
        return iter(sorted(self._dominios))

    def entrada_que_casa(self, host: str | None) -> str | None:
        """Entrada da lista que cobre o host (ele mesmo ou um domínio acima), ou
        `None`."""
        rotulos = normalizar_dominio(host).split(".")
        for inicio in range(len(rotulos)):
            sufixo = ".".join(rotulos[inicio:])
            if sufixo in self._dominios:
                return sufixo
        return None


class FiltroDeDominios:
    """Whitelist e blacklist de domínios das fontes, nessa precedência: a
    whitelist decide o que entra e a blacklist ainda pode vetar."""

    def __init__(self, whitelist: Iterable[str] = (), blacklist: Iterable[str] = ()):
        self.whitelist = ListaDeDominios(whitelist, "whitelist")
        self.blacklist = ListaDeDominios(blacklist, "blacklist")

    @property
    def whitelist_ativa(self) -> bool:
        """Whitelist preenchida: só fonte de domínio listado chega ao cidadão."""
        return len(self.whitelist) > 0

    @property
    def ativo(self) -> bool:
        """Alguma lista preenchida. Sem nenhuma, toda fonte passa (menos a página
        de busca do Google)."""
        return len(self.whitelist) > 0 or len(self.blacklist) > 0

    def dominio_bloqueado(self, host: str | None) -> Bloqueio | None:
        """Por que o domínio não pode ser fonte, ou `None` se ele passa.

        A blacklist vem primeiro: quando as duas barrariam, o motivo registrado
        é a entrada específica, mais útil para revisar.
        """
        entrada = self.blacklist.entrada_que_casa(host)
        if entrada:
            return Bloqueio(MOTIVO_BLACKLIST, entrada)
        if self.whitelist_ativa and not self.whitelist.entrada_que_casa(host):
            return Bloqueio(MOTIVO_WHITELIST, normalizar_dominio(host))
        return None

    def url_bloqueada(self, url: str | None) -> Bloqueio | None:
        """Por que a URL não pode ser fonte (a regra fixa da busca do Google ou o
        domínio do host), ou `None`. Com a whitelist ativa, URL sem host é
        barrada: não há domínio para conferir."""
        if eh_pagina_de_busca_do_google(url):
            return Bloqueio(MOTIVO_BUSCA_DO_GOOGLE, PAGINA_DE_BUSCA_DO_GOOGLE)
        return self.dominio_bloqueado(host_da_url(url))

    def fonte_bloqueada(self, web) -> Bloqueio | None:
        """Por que uma fonte do grounding (`chunk.web`) não pode ser fonte, pelo
        domínio que ele declara, antes de resolver o link; ou `None`.

        Fonte sem domínio conhecido passa por aqui: quem decide é a conferência
        do host do `Location` depois da resolução, porque o domínio do grounding
        pode faltar ou divergir do destino.
        """
        dominio = dominio_da_fonte(web)
        return self.dominio_bloqueado(dominio) if dominio else None

    def __repr__(self) -> str:
        return (
            f"FiltroDeDominios(whitelist={len(self.whitelist)}, "
            f"blacklist={len(self.blacklist)})"
        )


def _dominios_da_secao(dados: dict, chave: str, arquivo: str) -> list[str]:
    """Junta as seções de uma das listas. As seções só organizam a revisão."""
    secoes = dados.get(chave) or {}
    if not isinstance(secoes, dict):
        raise ValueError(f"{arquivo}: `{chave}` deve ser um mapa de seções.")
    return [
        dominio
        for secao, valores in secoes.items()
        for dominio in lista_de_textos(valores, f"{chave}.{secao}")
    ]


def load_domain_filter(path: Path = CONFIG_PATH) -> FiltroDeDominios:
    """Lê o YAML e monta o filtro. Arquivo malformado levanta `ValueError`.

    Falhar no boot é deliberado, como no `query_filter`: o arquivo é versionado e
    coberto por teste, então erro aqui é bug de PR. Ignorar uma entrada inválida
    deixaria passar um domínio que a revisão bloqueou ou, na whitelist, barraria
    um que ela aprovou.
    """
    dados = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(dados, dict):
        raise ValueError(f"{path.name}: o conteúdo deve ser um mapa.")

    filtro = FiltroDeDominios(
        whitelist=_dominios_da_secao(dados, "whitelist", path.name),
        blacklist=_dominios_da_secao(dados, "blacklist", path.name),
    )
    logger.info(f"Filtro de domínios do google_search: {filtro!r}")
    return filtro


domain_filter: FiltroDeDominios = load_domain_filter()
