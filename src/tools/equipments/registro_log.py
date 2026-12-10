"""Linha de `/tools/equipments` no BigQuery (DEV-1048).

`get_pluscode_coords_equipments` devolve um `response` que serve a quem consome
a tool, não ao log: leva o endereço digitado pelo cidadão (`inputs.address`), o
endereço formatado pelo Google, a latitude e a longitude exatas, o `plus8`
(célula de ~275 m, que também localiza a pessoa) e, em cada equipamento, a
célula do cidadão (`plus8_grid`) e a `distancia_metros` até o ponto exato dele
(com poucos equipamentos de coordenada pública, dá para triangular o ponto).
Gravar esse `response` na tabela `mcp` punha o endereço e a coordenada em claro
no BigQuery, o que o AGENTS.md proíbe e o CHATR-314 já tinha tirado do
`google_search`.

Este módulo monta a linha a partir de uma **lista de permissão**: só o que está
escrito abaixo vai ao log, e um campo novo no `response` não chega lá sem
alguém decidir. A lista de bloqueio fazia o oposto: o que fosse acrescentado ao
`response` amanhã seria gravado hoje.

O que fica, e para quê:

- `inputs.categories`: o filtro da busca, para saber o que se procura. Vem do
  agente, que pode ter copiado a fala do cidadão, então passa por
  `redigir_query` e por um teto de tamanho (as categorias de verdade, como `CRAS`
  e `PONTOS_DE_APOIO`, atravessam intactas). Não é validada contra o catálogo: a
  busca já devolve vazio para categoria que não existe, e o catálogo está no
  BigQuery;
- `bairro`: o bairro normalizado, que a tool já usa para decidir os pontos de
  apoio; nível de bairro não localiza ninguém;
- `quantidade` e `ids_equipamentos`: o que foi devolvido, por `id_equipamento`
  (cadastro público), sem as colunas de cada linha;
- `error`, só quando a busca falhou: o rótulo fixo da tool ("Consulta ao BigQuery
  excedeu o tempo limite", "Erro no request do bigquery"...), que separa prazo,
  falha conhecida e falha inesperada. O `message` fica de fora: é o `str` da
  exceção, texto livre, e o da espera do single-flight do BigQuery levava a
  chave de cache inteira (`...:plus8=<plus8>:...`), ou seja, a célula do
  cidadão (DEV-1053 tirou o `plus8` desse texto; a lista de permissão continua
  valendo para o texto livre que vier). O detalhe da falha segue nos logs da
  aplicação.

As linhas já gravadas antes desta mudança não são tocadas aqui: retenção e
expurgo são decisão de quem responde pelos dados.
"""

from typing import Any, Iterable, Optional

from src.utils.pii import redigir_query, truncar

# Teto de cada categoria no log. As de verdade têm até ~20 caracteres (`PONTOS_DE_APOIO`,
# `EQUIPE DA FAMILIA`); o que passar disso é texto que o agente copiou da conversa.
_LIMITE_DA_CATEGORIA = 64


def categorias_para_log(categories: Optional[Iterable[Any]]) -> list[str]:
    """Categorias redigidas, com teto de tamanho e em ordem estável (a busca as
    deduplica num `set`, cuja ordem muda de processo para processo).

    É a única forma em que as categorias saem da aplicação: a linha de
    `/tools/equipments` no BigQuery (`montar_registro_de_log`) e, na busca em si,
    o rótulo de log e de span da chave de cache e os reports ao error
    interceptor (DEV-1113). `categories` vem do agente, que pode ter copiado a
    fala do cidadão numa categoria, e a redação global de logs só pega o que tem
    formato.
    """
    if isinstance(categories, str):
        # Uma `str` é iterável: sem isto a fala inteira viraria uma lista de
        # caracteres soltos, que nenhum padrão reconhece.
        categories = [categories]
    registradas = []
    for categoria in categories or ():
        texto, _tipos = redigir_query(str(categoria))
        registradas.append(truncar(texto, _LIMITE_DA_CATEGORIA))
    return sorted(registradas)


def _ids_dos_equipamentos(equipamentos: list) -> list:
    """`id_equipamento` de cada linha que o tem; o resto da linha fica de fora."""
    return [
        linha["id_equipamento"]
        for linha in equipamentos
        if isinstance(linha, dict)
        and isinstance(linha.get("id_equipamento"), (str, int))
    ]


def montar_registro_de_log(
    response: dict, categories: Optional[Iterable[Any]] = None
) -> dict:
    """Linha que `get_equipments` grava em `/tools/equipments`.

    Args:
        response: o dict de `get_pluscode_coords_equipments`, de sucesso
            (`inputs`, `coords`, `plus8`, `data`) ou de falha (`error`,
            `message`).
        categories: as categorias da busca.

    Returns:
        Dict só com `inputs.categories`, `bairro`, `quantidade` e
        `ids_equipamentos` (quando a busca devolveu uma lista) e `error`
        (quando falhou).
    """
    coords = response.get("coords")
    bairro = coords.get("bairro_normalizado") if isinstance(coords, dict) else None

    registro: dict = {
        "inputs": {"categories": categorias_para_log(categories)},
        "bairro": bairro,
    }

    equipamentos = response.get("data")
    if isinstance(equipamentos, list):
        registro["quantidade"] = len(equipamentos)
        registro["ids_equipamentos"] = _ids_dos_equipamentos(equipamentos)

    if "error" in response:
        registro["error"] = response["error"]

    return registro
