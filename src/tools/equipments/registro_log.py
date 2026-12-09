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
  `redigir_query` (as categorias de verdade, como `CRAS` e `PONTOS_DE_APOIO`,
  atravessam intactas);
- `bairro`: o bairro normalizado, que a tool já usa para decidir os pontos de
  apoio; nível de bairro não localiza ninguém;
- `quantidade` e `ids_equipamentos`: o que foi devolvido, por `id_equipamento`
  (cadastro público), sem as colunas de cada linha;
- `error` e `message`, só quando a busca falhou: o texto que a tool já devolve ao
  agente, que não leva o endereço (DEV-411).

As linhas já gravadas antes desta mudança não são tocadas aqui: retenção e
expurgo são decisão de quem responde pelos dados.
"""

from typing import Any, Iterable, Optional

from src.utils.pii import redigir_query


def _categorias_para_log(categories: Optional[Iterable[Any]]) -> list[str]:
    """Categorias redigidas e em ordem estável (a busca as deduplica num `set`,
    cuja ordem muda de processo para processo)."""
    registradas = []
    for categoria in categories or ():
        texto, _tipos = redigir_query(str(categoria))
        registradas.append(texto)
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
        Dict só com `inputs.categories`, `bairro`, `quantidade`,
        `ids_equipamentos` (quando a busca devolveu uma lista) e `error` e
        `message` (quando falhou).
    """
    coords = response.get("coords")
    bairro = coords.get("bairro_normalizado") if isinstance(coords, dict) else None

    registro: dict = {
        "inputs": {"categories": _categorias_para_log(categories)},
        "bairro": bairro,
    }

    equipamentos = response.get("data")
    if isinstance(equipamentos, list):
        registro["quantidade"] = len(equipamentos)
        registro["ids_equipamentos"] = _ids_dos_equipamentos(equipamentos)

    if "error" in response:
        registro["error"] = response["error"]
        registro["message"] = response.get("message")

    return registro
