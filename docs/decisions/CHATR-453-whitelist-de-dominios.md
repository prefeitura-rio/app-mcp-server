# Whitelist de domínios nas fontes da busca do MCP

**Jira:** [CHATR-453](https://iplanrio-pcrj.atlassian.net/browse/CHATR-453)
**Ramo:** `feat/CHATR-453-whitelist-de-dominios`
**Data:** 3 de dezembro de 2026
**Status:** implementado com a whitelist vazia, aguardando revisão de código. A lista vem num PR próprio.

---

## Resumo

A whitelist da tool `google_search` deixa de ser uma lista de temas em regex aplicada à query e passa a ser uma lista de **domínios** aplicada às **fontes**. Com ela preenchida, só chega ao cidadão uma fonte de domínio listado, e o trecho que o Gemini escreveu só a partir de fontes barradas sai do texto. Com ela vazia, tudo funciona como hoje.

A whitelist de temas foi prevista no CHATR-294 (D2 a D4) e nunca foi preenchida.

Artefatos:

| O quê | Onde |
| --- | --- |
| Listas (versionadas, revisadas em PR) | [`src/tools/google_search/domain_filter.yaml`](../../src/tools/google_search/domain_filter.yaml), antes `domain_blacklist.yaml` |
| Filtro | [`src/tools/google_search/domain_filter.py`](../../src/tools/google_search/domain_filter.py), antes `domain_blacklist.py` |
| Aplicação nas fontes e corte do texto | `_resolver_urls_no_prazo`, `_fontes_resolvidas` e `_resposta_com_fontes` em [`src/tools/google_search/gemini_service.py`](../../src/tools/google_search/gemini_service.py) |
| Testes | `test_google_search_domain_filter.py`, `test_resolve_urls_ruido.py` e `test_google_search_citations.py`, em [`src/tests/unit/tools/`](../../src/tests/unit/tools/) |

---

## Decisões

### D1. A whitelist passa a ser de domínios; a de temas sai

**Decisão:** a whitelist de temas em regex sai do `query_filter.yaml` e do código (`WhitelistFilter`). A blacklist eleitoral de termos e o filtro sem assunto ficam como estão. Uma chave `whitelist` no `query_filter.yaml` impede o pod de subir, com uma mensagem que aponta para o `domain_filter.yaml`. Assim ninguém preenche a lista antiga achando que ela ainda vale.
**Motivo:** a whitelist de temas nunca foi preenchida. O controle que se quer é de onde a resposta vem.
**Decidido por:** Mauro.

### D2. O filtro age nas fontes, depois da busca

**Decisão:** a whitelist confere as fontes que a busca devolveu, nos mesmos pontos da blacklist de domínios do CHATR-314.
**Motivo:** a query não tem domínio. E a Gemini API, que usamos com api_key, não restringe a busca por domínio: não há `include_domains`, e o `exclude_domains` só existe na Vertex.
**Consequência:** o Gemini é chamado sempre, e o custo da busca não muda. A whitelist controla o que chega ao cidadão, não o que é pesquisado.
**Decidido por:** constatação técnica.

### D3. Só o corte determinístico; o prompt não cita a lista

**Decisão:** o prompt do buscador não menciona os domínios da whitelist.
**Alternativa adiada:** pedir no prompt que o Gemini priorize os domínios da lista. Não dá garantia, mas reduziria as respostas que perdem todas as fontes.
**Quando reavaliar:** depois que a lista entrar, se a taxa de respostas "fora do escopo" subir (ver D12).
**Decidido por:** Mauro.

### D4. A whitelist decide o que entra; a blacklist ainda veta

**Decisão:**

| Configuração | Comportamento |
| --- | --- |
| Nenhuma lista | Toda fonte passa (menos a página de busca do Google, regra fixa) |
| Só blacklist | Sai a fonte de domínio listado (comportamento do CHATR-314) |
| Só whitelist | Só fica a fonte de domínio listado |
| As duas | A whitelist decide o que entra e a blacklist ainda pode vetar |

**Motivo:** permite liberar um domínio amplo e tirar um subdomínio dele. Exemplo: `gov.br` na whitelist e `angra.rj.gov.br` na blacklist. É a mesma precedência da D2 do CHATR-294. Quando as duas barram, o motivo registrado é a entrada da blacklist, mais específica.
**Decidido por:** Mauro.

### D5. Comparação igual à da blacklist

**Decisão:** a entrada casa com o próprio domínio e com os subdomínios dele (`rio.gov.br` cobre `educacao.rio.gov.br`). Não há diferença de caixa, de ponto final nem de `www.`. Não se libera por caminho (`gov.br/inss`) nem com curinga (`*.`): o YAML recusa os dois no boot.
**Decidido por:** Mauro.

### D6. Com a whitelist, o trecho escrito só a partir de fontes barradas sai do texto

**Decisão:** com a whitelist preenchida, sai do texto todo trecho cujo suporte do grounding aponta **só** para fontes barradas, por qualquer das duas listas.
- Trecho com pelo menos uma fonte aprovada fica.
- Texto sem suporte nenhum também fica (introdução, conectivos).

**Alternativas descartadas:**
- cortar só o link, como a blacklist faz: a fonte fora da lista continuaria influenciando a resposta, e a whitelist seria só cosmética;
- descartar a resposta inteira quando qualquer trecho vier de fonte barrada: a mensagem fixa apareceria com frequência demais.

**Como o corte é feito:** pelo `segment.text`, não pelos índices. O SDK documenta `start_index` e `end_index` em **bytes**, e o texto é recortado em caracteres; com acento, os dois não batem. A busca pelo trecho tolera os marcadores de citação (`[n]`) que já foram inseridos no texto. Depois do corte, os espaços duplos são desfeitos e uma linha que ficou só com o marcador de lista sai.
**Decidido por:** Mauro (o corte); Claude, na implementação (corte pelo texto e limpeza).

### D7. Com a whitelist, falha fechada

**Decisão:** com a whitelist preenchida, três situações que hoje devolvem o texto do Gemini passam a devolver uma mensagem fixa:

| Situação | Hoje (e com a whitelist vazia) | Com a whitelist |
| --- | --- | --- |
| O trecho a cortar não é encontrado no texto | não se aplica | resposta "fontes fora do escopo" |
| Nenhuma citação (`grounding_supports` vazio) | texto sem fontes | resposta "fontes fora do escopo" |
| Falha ao montar as citações | texto sem fontes | resposta "não consegui encontrar informações confiáveis" |

**Motivo:** nos três casos não há como ligar o texto a uma fonte aprovada.
**Decidido por:** Claude, na implementação.

### D8. Com a whitelist vazia, nada muda

**Decisão:** o corte do texto (D6) e a falha fechada (D7) só ligam com a whitelist preenchida. A blacklist sozinha continua cortando só o link, como no CHATR-314. Este PR, com a lista vazia, não muda o comportamento em produção.
**Alternativa descartada:** estender o corte do texto à blacklist sozinha. A diferença seria uma condição no código, mas mudaria o comportamento de produção já neste PR.
**Decidido por:** Mauro.

### D9. Fonte cujo link não resolveu: vale o domínio declarado

**Decisão:** quando o salto no Google falha, a fonte fica com o link do Google, que é de `vertexaisearch.cloud.google.com` e por isso sempre estaria fora da whitelist. Nesse caso vale o domínio que o grounding declarou para a fonte.
- Se o domínio declarado passa nas duas listas, a fonte segue com o link do Google.
- Sem domínio conhecido, a fonte é descartada enquanto alguma lista estiver preenchida.

A regra antiga usava "o salto falhou" como critério. A nova usa "o link é do Google": uma URL que não é do grounding é conferida pelo próprio host.
**Decidido por:** Mauro.

### D10. Um arquivo só, com as duas listas

**Decisão:** `domain_blacklist.yaml` e `domain_blacklist.py` viram `domain_filter.yaml` e `domain_filter.py`. O arquivo tem as seções `whitelist` e `blacklist`, no mesmo formato de mapa de seções. A precedência fica visível num lugar só.
**Decidido por:** Mauro.

### D11. A whitelist entra vazia

**Decisão:** este PR entrega o mecanismo; a lista vem num PR próprio. O teste `test_whitelist_do_arquivo_entra_vazia` falha quando ela entrar, para quem preencher revisar também `test_fontes_comuns_passam`. Dois testes conferem o arquivo real:
- nenhuma entrada da whitelist está coberta por outra;
- nenhuma é vetada pela blacklist, porque uma entrada vetada nunca passaria.

**Fonte candidata:** os Trusted URLs do Agentforce. Um link fora deles já chega ao cidadão como "URL Redacted". Mas o curinga `*.com.br` de lá liberaria quase tudo, e a D5 não aceita curinga.
**Decidido por:** Mauro.

### D12. Registro no span e no log; BigQuery não muda

**Decisão:**

| Atributo do span | O quê |
| --- | --- |
| `gemini.search.blocked_whitelist_count` | fontes barradas pela whitelist, antes e depois da resolução |
| `gemini.search.blocked_blacklist_count` | idem, pela blacklist |
| `gemini.search.removed_segments_count` | trechos cortados do texto (D6) |
| `gemini.search.segment_removal_failed` | algum trecho não foi encontrado e a resposta foi descartada (D7) |

O `gemini.search.blocked_count` continua sendo só o que saiu antes da resolução, como desde o CHATR-314.

O log de cada fonte barrada traz o motivo e o domínio. O domínio de um site não é dado pessoal, e o que ficou fora da whitelist é o insumo para revisar a lista.
**Decidido por:** Mauro.

### D13. O Typesense fica fora

**Decisão:** a whitelist não se aplica ao Typesense.
**Motivo:** ele devolve serviços do hub da Prefeitura, sem URL de site.
**Decidido por:** Mauro.

### D14. O marcador de citação deslocado fica no ponto do corte

**Decisão:** o trecho barrado não tem citação própria. Se um marcador `[n]` caiu dentro dele, ele é de uma frase aprovada e é recolocado onde o trecho foi cortado.
**Motivo:** `format_text_with_citations` usa o índice em bytes como posição de caractere. Com acento, o marcador de uma frase cai algumas letras adiante, às vezes dentro da frase seguinte.
**Decidido por:** Claude, na implementação.

---

## Limitações conhecidas

- **O Gemini é chamado sempre** (D2). Com uma lista curta, mais respostas viram a mensagem "fora do escopo".
- **Texto sem suporte fica.** O Gemini pode escrever uma frase sem citar fonte nenhuma, e ela não tem como ser atribuída a um site.
- **O marcador de citação é posicionado com deslocamento em texto com acento.** O problema é anterior a este card (ver D14) e não foi corrigido aqui.
- **O domínio declarado pode divergir do destino** quando o link não resolve (D9). O resíduo continua medido por `gemini.search.unresolved_count`.

## Pendências

| Pendência | Responsável | Bloqueia o quê |
| --- | --- | --- |
| Conteúdo da whitelist, por PR próprio no `domain_filter.yaml`. Exige uma nova versão da aplicação, porque o arquivo é lido só na subida do pod | Área demandante | Efeito da whitelist |
| Depois da lista entrar, medir a taxa de respostas "fora do escopo" e os `blocked_whitelist_count` para reavaliar a D3 | Time | Nada |
