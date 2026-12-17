# Decisão: agrupamento de escritas e dead-letter recuperável no BigQuery

- **Jira**: [CHATR-103](https://iplanrio-pcrj.atlassian.net/browse/CHATR-103) · sub-tasks [CHATR-118](https://iplanrio-pcrj.atlassian.net/browse/CHATR-118) (batch) e [CHATR-126](https://iplanrio-pcrj.atlassian.net/browse/CHATR-126) (dead-letter)
- **Status**: Implementado
- **Data**: 2026-08-20
- **Relacionados**: CHATR-102 (orçamento de tempo das leituras), CHATR-114 (cache do client), [CHATR-119](health-checks-e-preflight.md) (health checks), [CHATR-499](https://iplanrio-pcrj.atlassian.net/browse/CHATR-499) (encerramento sem perda, D22)
- **Escopo**: `src/utils/bigquery.py`, `src/utils/bq_dlq_replay.py` (novo), `src/utils/background.py` (novo), `src/config/env.py`, `src/app.py`, `src/health/checks.py`, `src/health/routes.py`, `src/tools/{search,feedback_tools,equipments_tools,cor_alert_tools}.py`, `k8s/{prod,staging}/resources.yaml`, arquivos de teste.

> **Revisão de 2026-12-17 (CHATR-499).** A [D22](#d22--o-encerramento-não-perde-linha-aceita) revisa a D2 e a D17: o encerramento descrito nelas ainda perdia linha em quatro situações. A D14, a "Limitação conhecida" e a "Configuração" foram atualizadas para a conta nova. O texto original das decisões fica, com a anotação do que deixou de valer.

## Problema

A primeira metade do CHATR-103 já estava em `main` (commit `e8cf883`): buffer por tabela, flush por tamanho e por tempo, client do BigQuery como singleton, retry com backoff e persistência em DLQ. O que sobrou não eram detalhes — eram os dois pontos em que o objetivo da história ("parar de perder registro em silêncio") continuava não sendo atingido.

1. **O buffer se perdia a cada deploy.** A única rede era `atexit`. Mas `src/app.py` já documentava que a uvicorn restaura o handler original do sinal e faz `signal.raise_signal()` ao sair de `serve()` — com o handler default, o processo morre ali, sem passar por `atexit`. Cada rollout levava junto até um lote inteiro por tabela mais o que tivesse acumulado desde o último flush periódico. A perda tinha apenas mudado de lugar.
2. **A DLQ não tinha volta.** Nada lia o que era gravado nela. O critério de aceite do CHATR-126 é "payload fica disponível para reprocessamento manual ou automático"; sem leitor, o dado saía de "perdido em silêncio" para "parado numa lista que ninguém sabe que existe".

Somavam-se três riscos menores: o buffer podia crescer sem teto, a DLQ no Redis podia crescer sem teto (na mesma instância do cache de queries), e as escritas ainda usavam o executor default — justamente o problema que motivou o pool dedicado de leitura no CHATR-102.

## Decisões

### D1 — Flush em handler de sinal, instalado antes da uvicorn

O handler de SIGTERM/SIGINT é instalado no import de `src/utils/bigquery.py`, que acontece antes de `mcp.run()`. A uvicorn o captura como "handler anterior", o restaura ao sair de `serve()` e o re-levanta — e é aí que o flush roda. Depois, delegamos ao handler que estava instalado antes de nós, preservando o código de saída original.

Alternativa descartada: **mover o buffer para o Redis**. Daria durabilidade também contra SIGKILL, mas colocaria um round-trip de rede por linha no caminho de escrita e faria o Redis virar dependência dele — perdendo boa parte do ganho que o batching existe para obter. Com `replicas: 1` e rollout via Argo, SIGTERM é o caso real; SIGKILL só acontece se o pod estourar o `terminationGracePeriod`, e para isso o flush de encerramento usa `max_retries=1`.

**O que continua exposto**: SIGKILL e OOMKill perdem o que estiver em memória (no máximo `BIGQUERY_BATCH_SIZE - 1` linhas por tabela). É aceito conscientemente.

> **Anotação (D22).** "Em memória" inclui também os lotes em voo e os jobs ainda na fila do pool, não só o buffer; a conta por tabela vale só para o buffer.

### D2 — O flush de encerramento troca insistência por prazo

`max_retries=1`, `initial_delay=0` e `timeout=BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS`. O orçamento no shutdown não é "conseguir escrever", é "não estourar o `terminationGracePeriod`": uma tentativa que falha cai direto na DLQ, que é recuperável. Insistir com backoff arriscaria o SIGKILL no meio do caminho — e aí não sobraria nem a DLQ.

O teto de tempo por chamada fecha o outro lado do mesmo risco: sem ele, `insert_rows_json` herda o default do transporte e pode não voltar — pendurando o handler de sinal até o Kubernetes mandar SIGKILL, que é justamente a perda que a DLQ existiria para evitar.

Pelo mesmo motivo, o lock do buffer é adquirido com prazo (`BUFFER_LOCK_TIMEOUT_SECONDS`), nunca indefinidamente: o flush final roda na thread principal, dentro do handler de sinal, e um `acquire()` sem teto ali converteria contenção momentânea em pod que não termina.

> **Revisada pela D22 (CHATR-499).** Duas frases desta decisão deixaram de valer. A primeira é "uma tentativa que falha cai direto na DLQ": `max_retries=1` só limitava o nosso laço, e o retry padrão da lib do BigQuery repetia a requisição por até 10 min. Com o BigQuery fora, o handler ficava preso até o SIGKILL, com a DLQ vazia (P1 da D22). A segunda é "o teto de tempo por chamada fecha o outro lado do mesmo risco": o `timeout` do `insert_rows_json` vale por operação de socket (conectar, cada leitura), não no total. A correção (#279) desliga o retry da lib no flush de encerramento (`requisicao_unica=True`) e o limita ao mesmo `timeout` na operação normal. O prazo também deixou de ser por tabela: `BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS` vale para o flush final inteiro (D22, etapa 4).

### D3 — Reprocessamento automático **e** manual

| | Worker `drain_bigquery_dlq_loop` | CLI `python -m src.utils.bq_dlq_replay` |
|---|---|---|
| Quando | task do lifespan, a cada `BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS` | sob demanda, no pod |
| Para que | recuperar sozinho quando o BigQuery volta | conferir antes de mexer (`--dry-run`), reprocessar após corrigir a causa |
| Diante de erro transitório | para e tenta na próxima varredura | reporta e sai com código 1 |

O worker é conservador de propósito: reprocessar de minuto em minuto enquanto o BigQuery está fora só empilharia falha sobre falha. Isso resolve o caso comum sem intervenção, mas deixa dois casos para gente — e é o que o CLI cobre.

Todo o trabalho bloqueante (Redis síncrono, insert, leitura de arquivo) vai para o pool de escrita. A event loop nunca fica presa numa varredura, mesmo com a DLQ cheia.

### D4 — Entrega ao menos uma vez, nunca no máximo uma vez

O item só sai da DLQ **depois** de o BigQuery confirmar a escrita (`LRANGE` → insert → `LPOP`, não `LPOP` → insert). Uma queda entre a confirmação e a remoção reprocessa o item, ou seja, duplica.

É a troca deliberada: para log, feedback e alerta, registro duplicado é um incômodo de análise; registro perdido é o defeito que esta história inteira existe para eliminar.

Um lock no Redis (`SET NX EX`) serializa o drain entre réplicas — dois drenos simultâneos duplicariam sem necessidade. O lock é best-effort: Redis que não responde ao `SET NX` faz o drain pular a varredura, nunca travar.

### D5 — Payload recusado para sempre sai da frente

Erro 4xx do BigQuery (fora 429) e linha recusada por schema não melhoram com o tempo. Sem tratar isso, um único payload malformado na cabeça da fila bloquearia para sempre todos os que chegaram depois dele.

Esses itens vão para uma chave `bq_dlq_poison:<tabela>` — separados, não descartados —, com o mesmo teto e a mesma validade. `check_bigquery_dlq` distingue os dois casos: pendência comum tende a zerar sozinha; poison exige correção manual, e a mensagem diz isso.

A distinção usa `BigQueryRowRejectedError` (linha recusada por conteúdo) e `ClientError`/`TooManyRequests` do `google.api_core`. Ela também poupa retry inútil no caminho de escrita corrente.

### D6 — Teto e validade em toda fila, com o descarte visível

| Fila | Teto | Validade |
|---|---|---|
| Buffer em memória | `BIGQUERY_BATCH_MAX_BUFFERED_ROWS` (10000) — excedente vai para a DLQ | — |
| DLQ e poison no Redis | `BIGQUERY_DLQ_MAX_ITEMS` (1000), via `LTRIM` | `BIGQUERY_DLQ_TTL_SECONDS` (7 dias) |

O teto do buffer protege o pod: o limite de memória do container é 1536Mi, e um buffer sem teto transformaria "log parado" em OOMKill do servidor inteiro. O excedente não é descartado — vai para a DLQ.

O teto da DLQ protege o **cache**: a DLQ divide instância de Redis com o cache de queries do BigQuery, e sem teto uma indisponibilidade longa viraria falha de escrita derrubando a leitura junto.

Quando o `LTRIM` de fato descarta, sai um `logger.critical` dizendo quantos itens se perderam. Descarte de DLQ é perda definitiva de dado e não pode passar como aviso de rotina.

A validade tem um segundo papel: o payload carrega dado pessoal (`user_id` é telefone; alerta do COR tem endereço e coordenada). O TTL é o que limita essa retenção — o relógio conta a partir da última gravação na chave, não por item.

### D7 — Pool de escrita dedicado

Espelha o `bq-read` do CHATR-102, pelo motivo inverso: o retry dorme entre as tentativas, então uma indisponibilidade do BigQuery segurava cada thread por até ~1,5s **no executor default**, que é o mesmo de qualquer outra chamada bloqueante do app. `BIGQUERY_WRITE_MAX_WORKERS` (4) é pequeno de propósito — escrita de log é assíncrona ao usuário e não precisa de paralelismo alto.

### D8 — O span deixa de mentir sobre durabilidade

Antes, `save_response_in_bq` marcava `success = True` e `row_count = 1` no instante do **enfileiramento**: o trace afirmava escrita bem-sucedida de uma linha que ainda podia terminar na DLQ. Agora cada span carrega `bigquery.write_mode` (`batched`/`direct`) e `bigquery.durable` — em modo `batched`, retornar sem erro significa "aceita no buffer", não "gravada".

`get_bigquery_write_metrics()` expõe os contadores que faltavam para o critério de aceite "o volume de inserts cai de forma mensurável": `rows_enqueued / insert_calls` é a taxa de agrupamento efetiva, e a diferença entre `rows_enqueued` e `rows_written + rows_to_dlq` é o que está em memória naquele instante.

### D9 — Nome de tabela sanitizado antes de virar caminho ou chave

Nomes de tabela vêm de constantes internas, nunca de entrada de usuário. Mas o nome vira nome de arquivo e chave de Redis, e uma travessia de diretório ali seria escrita arbitrária no container. A allowlist (`[A-Za-z0-9_.\-]`) custa nada e fecha a categoria inteira, sem depender de a origem continuar confiável no futuro.

### D10 — Os contadores saem em `/health/detail`

O critério de aceite do CHATR-118 é que o volume de inserts caia "de forma
mensurável". Os contadores existiam desde o batching, mas nada os lia: conferir
a taxa de agrupamento exigia abrir um REPL dentro do pod. Sem saída, o critério
não era verificável — e, pior, um buffer que parou de escoar também reduz
inserts, então "menos chamadas" sozinho não distingue ganho de regressão.

`bigquery_write` entra no corpo de `/health/detail`, ao lado dos checks:
`taxa_agrupamento` (`rows_written / insert_calls`) é o número que responde ao
critério, e `rows_buffered` diz o que está em memória naquele instante.

Fica fora do `health_registry` de propósito — o registry existe para check com
I/O e timeout próprio, e aqui não há chamada de rede nenhuma. Pelo mesmo motivo
o bloco nunca propaga exceção: ele é informativo e não pode ser a razão de a
rota de diagnóstico falhar.

A leitura roda na event loop, e é isso que obriga o lock do buffer a ter prazo
próprio (`METRICS_LOCK_TIMEOUT_SECONDS`, 250ms, contra os 5s do resto do
módulo). O buffer nunca é segurado durante I/O, então a seção crítica é só CPU;
o teto curto garante que a rota não segure a event loop nem no pior caso. Sem o
lock, `rows_buffered` sai como `null` — e não `0`, que faria concluir que não há
linha parada.

### D11 — Alerta do COR de severidade alta ou crítica não passa pelo lote

É o trade-off que o CHATR-118 pede explicitamente. Agrupar é a escolha certa
para o volume, não para a emergência: um alerta de enchente podia ficar até
`BIGQUERY_FLUSH_INTERVAL_SECONDS` no buffer antes de existir em qualquer lugar
consultável — justamente o registro que alguém procura durante a ocorrência.

| Severidade | `cor_alerts` | `cor_alerts_queue` (despacho) |
|---|---|---|
| alta, crítica | direto | direto (já era) |
| baixa, média | em lote | não é enfileirado |

O volume está em baixa/média, e é lá que o batching entrega a redução de custo.
A comparação usa a severidade normalizada (sem acento, minúscula), porque o
valor chega da tool como texto livre.

### D12 — O fallback em arquivo ganha as mesmas proteções do Redis

O caminho em arquivo roda exatamente quando o Redis — a proteção principal —
está fora. Ele tinha três furos que o caminho no Redis já não tinha, e todos no
momento de maior fragilidade:

| Furo | Consequência | Fechado com |
|---|---|---|
| Item recusado por schema era pulado e sumia no rewrite final | Perda definitiva e silenciosa — o defeito que o CHATR-126 existe para eliminar | `dlq_<tabela>.poison.jsonl`, par do `bq_dlq_poison:` do Redis |
| Arquivo sem teto | Enche o disco do container durante indisponibilidade longa | `BIGQUERY_DLQ_MAX_ITEMS`, com `logger.critical` no corte |
| Nada expirava | Disco e, sobretudo, retenção indefinida de dado pessoal | `BIGQUERY_DLQ_TTL_SECONDS` sobre o `mtime` |

Sem variável de ambiente nova: são as mesmas duas do Redis, para não haver dois
modelos mentais para a mesma fila. O relógio do TTL é o `mtime`, que avança a
cada append — um arquivo que ainda recebe escrita não expira, igual à chave do
Redis, cujo `EXPIRE` é renovado a cada gravação.

O teto é conferido por bytes e aplicado por linhas. É custo: contar linhas exige
ler o arquivo inteiro, e este código roda no caminho de falha de escrita, que
pode estar sendo exercitado a cada requisição. Um `stat()` por append é barato;
a leitura completa só acontece quando o arquivo passa de
`BIGQUERY_DLQ_MAX_ITEMS * _DLQ_LINHA_MEDIA_BYTES`. Com linhas bem menores que a
média suposta o arquivo pode passar do teto em número de itens antes da primeira
conferência — mas aí ele é pequeno em bytes, que é o que ameaça o disco.

O arquivo de poison é ignorado pelo reprocessamento (`dlq_*.jsonl` casaria com o
nome dele): são as linhas que o BigQuery já recusou em definitivo, e cada
passagem as devolveria a ele para serem recusadas de novo.

### D13 — Escrita em background com referência forte

`asyncio.create_task` devolve a task, mas a event loop guarda dela apenas
referência **fraca**. Uma task criada e não guardada em lugar nenhum pode ser
coletada antes de terminar — sem erro, sem log e sem rastro.

Os seis call sites de log/feedback/alerta nos tools faziam exatamente isso.
Nenhuma das redes construídas aqui alcança essa perda: agrupamento, retry,
dead-letter e flush no encerramento só entram em ação depois que a corrotina
começa a rodar. Era a mesma perda de registro, um passo antes de toda a
proteção.

`src/utils/background.py` mantém a referência viva até o fim e a solta no
done-callback (segurar para sempre trocaria perda de dado por vazamento de
memória). Consumir o resultado ali serve a um segundo propósito: sem isso, uma
exceção só apareceria no destrutor, como "Task exception was never retrieved" —
sem contexto e fora de ordem.

O padrão já estava em `src/app.py`, nas tasks do lifespan; este módulo é a
versão reutilizável, para call sites que não têm um escopo longo onde segurar a
referência.

### D14 — `terminationGracePeriodSeconds` explícito

O flush de encerramento (D1, D2) depende desse prazo, mas ele estava no default
implícito de 30s. Estourá-lo significa SIGKILL no meio do flush — e aí não sobra
nem a DLQ, que é a rede que este trabalho inteiro construiu.

Agora são 60s declarados em `k8s/prod` e `k8s/staging`: folga sobre o pior caso
observável (4 tabelas × 5s de `BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS`) sem atrasar
rollout, já que o valor é teto e não espera — o pod sai assim que termina.

> **Revisada pela D22 (CHATR-499).** A conta "4 tabelas × 5s" deixou de valer: o flush final agora corre em paralelo, com teto total, e a DLQ tem prazo próprio. O pior caso é ~26 s depois do SIGTERM, ~36 s com os 10 s de `preStop`. Os 60 s continuam com folga e não mudaram. Hoje são três tabelas (`mcp`, `cor_alerts`, `cor_alerts_queue`), não quatro.

### D15 — O poison também ganha volta

O poison era write-only. `_mover_para_poison` e `_mover_linha_para_poison`
escreviam; nada lia de volta — nem o worker de drain, nem o CLI. A única saída
era o TTL expirando, e no Redis isso acontece **sem deixar rastro**.

É o mesmo defeito que a D3 corrigiu para a DLQ principal ("persistir o payload
sem caminho de retorno só troca 'dado perdido' por 'dado parado numa lista que
ninguém lê"), reproduzido um nível abaixo — e com o agravante de que o critério
de aceite do CHATR-126, *payload fica disponível para reprocessamento manual ou
automático*, não era cumprido para esses itens.

São três operações, todas manuais e explícitas, porque as três exigem um
julgamento que nenhum worker pode fazer sozinho:

| Operação | Para quê | Cuidado |
|---|---|---|
| `--poison` | ler o erro do BigQuery e os campos do payload para diagnosticar | não consome, não altera TTL |
| `--requeue-poison` | devolver à DLQ normal depois de corrigir a causa | não valida a correção — se não foi feita, o drain recusa de novo |
| `--purge-poison` | descartar o que se concluiu ser irrecuperável | exige `--confirmar`; sai em `logger.critical` |

O reprocesso não valida se a causa foi de fato corrigida porque não tem como. Se
não foi, o drain recusa o item mais uma vez e ele volta ao poison: o laço é
finito, cada passagem fica no log, e o custo de errar é uma tentativa perdida —
muito menor que o de não haver caminho de volta nenhum.

**O conteúdo do payload não sai por padrão.** A saída do CLI vai para o terminal
do operador e, com frequência, para o scrollback ou para o log de um job;
despejar `user_id` (telefone), endereço e coordenada ali seria tirar o dado
justamente dos lugares onde ele é controlado — Redis com TTL, tabela do
BigQuery. O que sai é o que resolve um erro de schema: a mensagem do BigQuery,
que nomeia o campo recusado, e a lista de campos presentes. Nome de campo é
estrutura, não dado da pessoa. O conteúdo exige `--mostrar-payload`.

### D16 — Poison degrada a partir do primeiro item, agora que há saída

A degradação a partir de 1 item só passou a ser defensável depois da D15. Antes,
"degradado" significava esperar sete dias de TTL, e um único payload malformado
mascarava toda outra degradação no agregado por uma semana — um check
permanentemente vermelho é um check que ninguém lê.

Agora significa "rode `bq_dlq_replay --poison`", e some quando alguém reprocessa
ou descarta. Para que agir não exija investigação prévia, a mensagem carrega os
três dados que o operador teria de descobrir sozinho: a tabela afetada, o prazo
até o TTL apagar o payload e o comando que resolve.

O prazo tem um segundo papel: a expiração no Redis não deixa rastro nenhum.
Sem ele exposto em `get_dlq_depth`, o operador só descobriria o TTL depois de
ele ter vencido — ou seja, depois de o dado já ter sumido.

Alternativas descartadas: **limiar configurável**, que só move o número em que o
mascaramento começa e silencia o caso de um payload isolado — que é exatamente o
que se quer ver; e **tirar o poison do agregado**, que elimina o mascaramento
mas devolve o poison à condição de "aparece só numa linha de log que ninguém
revisita", o problema que o check existe para resolver.

### D17 — O encerramento espera a fila do pool antes de esvaziar o buffer

Faltava um passo entre a D13 (a task de background não pode ser coletada) e a
D1 (o buffer é drenado no sinal). Entre os dois há uma fila: a escrita é
submetida ao pool e só entra no buffer quando a thread de fato executa
`save_*_in_bq`. No encerramento, o que ainda estava nessa fila era cancelado por
`_descartar_pool` (`cancel_futures=True`) — e some sem deixar nada.

Não estava no buffer, então o flush final não a alcançava. Nunca chegou a falhar
no BigQuery, então a DLQ também não a recebia. Era a mesma perda silenciosa,
agora um passo **depois** de toda a proteção construída aqui.

`BigQueryWriter.stop` (antes `_stop_batch_flush_thread`; CHATR-499) passa a ter três passos, e a ordem é o que faz o
encerramento não perder linha:

| Passo | O que faz | Se viesse depois |
|---|---|---|
| 1. `_drenar_pool` | a fila do executor vira linha no buffer | o flush não veria essas linhas |
| 2. `flush` | o buffer vira escrita ou DLQ | — |
| 3. `_descartar_pool` | cancela o que não escoou | cancelaria antes de o dreno rodar |

O prazo (`BIGQUERY_SHUTDOWN_DRAIN_SECONDS`, 3s) é obrigatório pelo mesmo motivo
do lock com teto da D2: esta função roda na thread principal, dentro do handler
de sinal. Esperar sem teto converteria uma escrita pendurada em pod que não
termina — e o SIGKILL seguinte levaria o buffer inteiro, que é a perda maior. O
prazo aumenta o que se salva; não promete salvar tudo.

Teto próprio, e não o `BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS`, porque os orçamentos
são de naturezas diferentes: aquele mede uma chamada de rede, este mede o
escoamento de uma fila local. Somados ao pior caso do flush, cabem com folga nos
60s da D14.

Detalhe de implementação: `ThreadPoolExecutor.shutdown(wait=True)` não aceita
prazo, então a espera vai para uma thread auxiliar e o teto é aplicado sobre um
`Event`. Fechar o pool para novas submissões ali é o comportamento desejado — o
processo está terminando, e o flush seguinte escreve direto, sem passar pelo
executor.

> **Revisada pela D22 (CHATR-499).** O dreno não bastava. Ele só salvava o que o pool escoasse em 3 s: o que sobrasse na fila era cancelado por `cancel_futures=True` (P4), e o lote que a `bq-batch-flusher` ou um worker já tinham tirado do buffer e estavam inserindo não era visto por ninguém (P2 e P3). Agora o `stop()` tem cinco etapas. A espera de 3 s (`BIGQUERY_SHUTDOWN_DRAIN_SECONDS`) cobre o pool **e** a thread de flush, no total. Os jobs `save_*` que nenhum worker começou são executados na própria thread do encerramento, em vez de cancelados. E o lote em voo fica num registro até ser confirmado ou ir à DLQ. A razão desta decisão (esperar a fila antes de esvaziar o buffer) permanece; a D22 acrescenta o que ela não cobria.

### D18 — A primeira varredura da DLQ não espera o intervalo cheio

O intervalo folgado (`BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS`, 300s) existe pela
razão da D3: reprocessar de minuto em minuto enquanto o BigQuery está fora só
empilha falha sobre falha. Essa é uma preocupação da varredura **recorrente**.

Aplicá-la também à primeira invertia o efeito no cenário que mais importa. A DLQ
do Redis sobrevive ao pod: o que ficou parado do processo anterior já está lá
quando este sobe, e segurá-lo por mais cinco minutos não protege de nada — o
BigQuery que derrubou aquele pod não é necessariamente o mesmo de agora.

A primeira varredura passa a acontecer em `min(15s, intervalo)`. Quinze e não
zero para dar lugar ao preflight e à sondagem inicial de dependências: começar
um drain no mesmo instante do boot faria os dois disputarem o pool de escrita
justamente quando ele está sendo criado.

### D19 — A expiração dos arquivos de DLQ deixa de depender do worker

A D12 deu TTL ao fallback em arquivo, mas a varredura que o aplica só era
chamada de dentro de `_replay_dlq_arquivos`. Dois casos ficavam sem limpeza
nenhuma: `BIGQUERY_DLQ_DRAIN_ENABLED=false` e execução local.

Isso não é só higiene de disco. O TTL desses arquivos é o que limita a retenção
do dado pessoal do payload (`user_id` é telefone; alerta do COR tem endereço e
coordenada) — ver D6. Amarrado a um worker que pode estar desligado, ele não era
garantia de nada.

`expirar_arquivos_dlq_async` roda no startup do lifespan, no pool de escrita
(a varredura toca o disco), e nunca propaga exceção: limpeza não pode ser motivo
de o servidor não subir. A chamada dentro do drain continua, para o caso de o
processo ficar de pé por mais tempo que o TTL.

### D20 — O alerta do COR tem prazo de espera, não espera indefinida

A D11 tirou o alerta de alta/crítica do lote para que ele exista numa tabela
consultável durante a ocorrência. O efeito colateral estava do outro lado: a
tool passava a aguardar um insert direto com retry, duas vezes (registro e fila
de despacho). Com o BigQuery fora, são dezenas de segundos de espera para quem
está relatando uma emergência — o oposto do que a D11 pretendia melhorar.

O prazo é `COR_ALERT_WRITE_DEADLINE_SECONDS` (8s) por escrita. Estourado, a tool
responde e a escrita continua.

O mecanismo é `wait_for(shield(task))`, e o `shield` não é detalhe. `wait_for`
sozinho **cancela** a corrotina ao estourar o prazo, e uma escrita cancelada
antes de a thread do pool começar não deixa rastro nenhum: não há linha no
buffer nem item na DLQ, porque ela nunca chegou a falhar no BigQuery. Trocaria
espera longa por perda silenciosa — é a mesma armadilha da D17, por outro
caminho. Com o shield, o prazo vale só para *esperar*.

A task vem de `disparar_em_background` (D13), que a mantém referenciada. Sem
isso, ao descartar o shield o único dono da task sumiria.

`_registrar_com_prazo` devolve se a escrita confirmou dentro do prazo, e o log
de sucesso passa a depender disso. É a D8 aplicada ao log: dizer "registrado"
sobre algo ainda em voo mandaria a investigação de um alerta faltante começar
pelo lugar errado.

### D21 — O item em poison carrega o motivo da recusa definitiva

O campo `error` do item da DLQ guarda a falha que o levou **para a DLQ**, que
não é necessariamente a que o tornou irrecuperável: um item pode entrar por
indisponibilidade do BigQuery e só depois, numa varredura do drain, ser recusado
por schema.

A listagem do poison mostrava esse `error`. Ou seja, a operação que a D15
desenhou para "ler o erro do BigQuery e o campo recusado" podia exibir uma
mensagem de timeout — que não diz nada sobre o que corrigir. O caminho existia e
apontava para o lugar errado.

`_marcar_motivo_do_poison` anota `poison_error` e `poison_at` no item ao movê-lo,
nos dois caminhos (Redis e arquivo). O `error` original é preservado e aparece
como `erro na entrada da DLQ` quando difere: juntos, os dois contam a história
completa. Entrada ilegível volta como está — não há onde anotar, e perdê-la seria
pior que não anotar.

### D22 — O encerramento não perde linha aceita

A D2 e a D17 prometiam que o SIGTERM não levaria linha. Quatro situações, achadas no [CHATR-499](https://iplanrio-pcrj.atlassian.net/browse/CHATR-499), mostraram o contrário. Três foram reproduzidas com o módulo real, cliente falso e SIGTERM; a quarta vem da leitura do código.

| # | No SIGTERM | O que acontecia | Causa |
|---|---|---|---|
| P1 | BigQuery fora do ar | Processo preso até o SIGKILL, buffer perdido, DLQ vazia | O `timeout` do `insert_rows_json` vale por **operação de socket**, não pela requisição inteira, e o retry padrão da lib repete a requisição por até 10 min. O `max_retries=1` da D2 só limitava o nosso laço |
| P2 | Flush periódico no meio do insert | Linha sem confirmação e fora da DLQ | O lote sai do buffer antes do insert, e o encerramento não esperava a `bq-batch-flusher` |
| P3 | Insert no pool passa dos 3 s do dreno | O lote inteiro sem confirmação e fora da DLQ | Passado o prazo, ninguém sabia quais linhas estavam em voo |
| P4 | Job ainda na fila do pool depois dos 3 s | Cancelado, com um warning | `cancel_futures=True` (D17) |

P1 também valia para a operação normal: com o BigQuery fora, cada tentativa podia prender uma das 4 threads de escrita por 10 min, e eram 3 tentativas. O P1 foi corrigido à parte, no #279; a D22 cobre P2 a P4.

**Invariante.** Desde que um job de escrita é aceito pelo writer, a linha está sempre em pelo menos um destes lugares: o job na fila do pool, o buffer, o registro de lotes em voo, o BigQuery (confirmada) ou a DLQ. O lote só sai do registro em voo depois de confirmado no BigQuery ou gravado na DLQ. Linha em dois lugares é duplicata, aceita pela D4. Para isso:

- tirar as linhas do buffer e registrar o lote em voo acontece sob o mesmo lock;
- a escrita direta (alerta do COR alto ou crítico e `cor_alerts_queue`, D11) também entra no registro;
- cada job `save_*` é assumido, de forma atômica, por um worker ou pelo encerramento, e só sai do registro quando a linha chega ao buffer ou ao registro em voo. Se o worker que o assumiu não entregar a linha em 1 s, o encerramento executa o job de novo: duplicata, nunca perda;
- a falha de insert grava a DLQ pelo registro em voo, e não dentro do insert: se o encerramento já levou o lote à DLQ enquanto o insert corria, ele não vai de novo;
- a DLQ que não grava em lugar nenhum (Redis e arquivo falharam) levanta: o lote fica no registro, e o resumo do encerramento conta as linhas como perdidas, em `critical`, em vez de dizer que estão na DLQ;
- replay, profundidade e expiração usam o pool, mas não entram no registro: não carregam linha nova, e o item segue na DLQ até o BigQuery confirmar (D4).

**As cinco etapas de `BigQueryWriter.stop()`.** Cada uma é isolada: exceção em uma, inclusive de log, não impede as seguintes.

| Etapa | O que faz | Teto |
|---|---|---|
| 1. Modo de encerramento | A escrita nova vai só ao buffer, sem rede. O backoff entre tentativas é interrompido: a thread desiste e manda o lote à DLQ (no replay, o item fica na fila) | imediato |
| 2. Espera | Pool e thread de flush | `BIGQUERY_SHUTDOWN_DRAIN_SECONDS` (3 s) no total |
| 3. Jobs não iniciados | Executa, na própria thread do encerramento, os `save_*` que nenhum worker começou. Eles só põem a linha no buffer | desprezível; até 1 s se um job já assumido por um worker ainda estiver chegando ao buffer. Passado esse prazo, o job é executado de novo aqui |
| 4. Flush final | Uma thread daemon por tabela, uma requisição por bloco de até 200 linhas (sem o retry da lib). Falha aqui **não** grava a DLQ na thread: deixa o lote em voo para a etapa 5 | `BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS` (5 s) no total |
| 5. DLQ | Tudo o que sobrou sem confirmação (buffer mais lotes em voo) vai à DLQ, agrupado por tabela em itens de até 200 linhas | `REDIS_DLQ_TIMEOUT_SECONDS` (5 s) por item com o Redis mudo, antes de cair no arquivo |

A espera da etapa 2 reduz duplicata, não evita perda: o que não terminar nela continua em algum lugar da invariante. A ordem entre a 4 e a 5 evita duplicar na DLQ. Uma thread do flush final que estoura o prazo é abandonada (é daemon) e o lote dela continua em voo; se ela mesma gravasse a DLQ, a etapa 5 gravaria de novo. Invertidas, tudo iria à DLQ antes de o BigQuery ser tentado.

**Orçamento.** Os tetos mudaram de natureza: o do flush final deixou de ser por tabela e as tabelas correm em paralelo, então uma tabela lenta não consome o prazo das outras. O pior caso exige o Redis mudo (o socket aceita e não responde); com o Redis saudável a etapa 5 é rápida.

| Parcela | Teto |
|---|---|
| Desligamento gracioso da uvicorn, antes de o handler rodar | 2 s |
| Etapa 2 | 3 s |
| Etapa 3 | até 1 s |
| Etapa 4 | 5 s |
| Etapa 5, com 3 tabelas (`mcp`, `cor_alerts`, `cor_alerts_queue`) e até 200 linhas sem confirmação em cada uma: 3 itens × 5 s | 15 s |
| **Pior caso depois do SIGTERM** | **~26 s** |

Com os 10 s de `preStop`, são ~36 s dentro dos 60 s da D14. O normal é ficar bem abaixo de 200 linhas por tabela (um lote incompleto por tabela mais os lotes dos 4 workers). Cada bloco de 200 linhas a mais soma 5 s se o Redis estiver mudo: com 7 itens a mais (~1 400 linhas, fila do pool acumulada por um BigQuery lento), a conta passa dos 60 s e o SIGKILL leva o resto (risco aceito 2). Nenhuma variável de ambiente nova: as três variáveis são as mesmas, e o que cada uma limita é que mudou (ver "Configuração").

**Segundo sinal.** Durante o encerramento, um segundo SIGTERM ou SIGINT é ignorado. Antes, ele delegava ao handler padrão e matava o processo no meio do flush.

**Rastro.** O `stop()` termina com uma linha de log: linhas gravadas, linhas na DLQ e duração. Sem payload nem valor de campo: o log não é lugar de dado pessoal.

O comportamento é travado por testes em subprocesso, com SIGTERM de verdade (`src/tests/unit/utils/test_bq_sigterm.py`).

Alternativas descartadas:

- **Flush no `AppContext` ou no lifespan**: o teardown não roda no SIGTERM ([CHATR-146](CHATR-146-estado-global.md), C1, reconfirmada no fastmcp 3.4.11).
- **Lifespan ASGI da uvicorn**, que roda antes de o sinal ser re-levantado: exigiria trocar `mcp.run()` por uma montagem própria do app, e não cobre sinal durante o boot nem o modo stdio.
- **Storage Write API**: são cerca de 390 MB por semana, e ela traz gRPC e protobuf sem resolver uma perda que acontece no cliente.
- **Pub/Sub no lugar da DLQ em Redis**: infraestrutura e IAM novos para um volume baixo.

**Riscos aceitos**

1. **Duplicata.** Uma requisição abandonada na etapa 4 pode ser confirmada pelo BigQuery depois de o lote ir à DLQ, e o replay a grava de novo. É a D4: ao menos uma vez. O `insertId` só deduplica em regime de melhor esforço, por cerca de 1 min. Isso inclui `cor_alerts_queue`: o consumidor (o pipeline Prefect `cor_alerts_aggregator`, no repositório `prefect_rj_iplanrio`) filtra o que já foi enviado por `alert_id`, via `cor_alerts_sent`, mas não deduplica as linhas ainda pendentes. Uma duplicata pendente conta duas vezes no cluster (limiar de disparo imediato de 5 relatos, descrição repetida), sem gerar um segundo despacho.
2. **BigQuery e Redis fora ao mesmo tempo no encerramento.** A DLQ cai no arquivo, que fica no disco efêmero do pod (ver "Limitação conhecida") e vai embora com ele. Aqui ainda se perde. Com o Redis mudo, que aceita a conexão e não responde, cada item custa 5 s antes de cair no arquivo, e um acúmulo grande estoura o prazo (ver "Orçamento").
3. **SIGKILL direto** (OOM, nó perdido). Nenhum handler roda, e se perdem o buffer, os lotes em voo e os jobs na fila.

## Limitação conhecida

O fallback em arquivo da DLQ (`DATA_DIR/bq_dlq/*.jsonl`) grava numa camada efêmera: não há volume montado no `k8s/`. No cenário exato em que ele é acionado — Redis fora —, um restart do pod leva o arquivo junto. Ele segue valendo como rede de segurança dentro da vida do pod (o worker de drain o reprocessa), mas **não** é armazenamento durável. Tornar durável exige um PVC, que é decisão de infraestrutura e ficou fora deste escopo.

Com a D22 o encerramento também grava nele o que o BigQuery não confirmou. Se o Redis estiver fora nessa hora, a linha existe só no arquivo, e o pod que termina leva o arquivo junto: é o risco aceito 2 da D22.

O TTL de D12 limita por quanto tempo o payload fica ali, o que resolve a retenção de dado pessoal mesmo sem volume durável — mas não torna o arquivo sobrevivente a restart.

Para reduzir a janela, o `replay_dlq_arquivos` renomeia o arquivo para `.processing` antes de lê-lo: assim `_persist_to_dlq` segue acrescentando ao nome original e o reprocessamento não apaga o que chegou durante a varredura. Sobras de uma execução interrompida são adotadas na varredura seguinte.

## Configuração

Todas as variáveis têm default e `action="ignore"` — nenhuma entra em `REQUIRED_ENV_VARS`, e o comportamento sem configurá-las é o desejado em produção.

| Variável | Default | Papel |
|---|---|---|
| `BIGQUERY_BATCH_SIZE` | 50 | linhas por lote |
| `BIGQUERY_FLUSH_INTERVAL_SECONDS` | 30 | flush periódico (antes era constante no código) |
| `BIGQUERY_BATCH_MAX_BUFFERED_ROWS` | 10000 | teto do buffer em memória |
| `BIGQUERY_WRITE_MAX_WORKERS` | 4 | tamanho do pool `bq-write` |
| `BIGQUERY_WRITE_TIMEOUT_SECONDS` | 10.0 | teto por chamada de insert |
| `BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS` | 5.0 | teto **total** do flush final no encerramento (uma requisição por bloco de até 200 linhas, as tabelas em paralelo; D22, etapa 4) |
| `BIGQUERY_DLQ_MAX_ITEMS` | 1000 | teto por chave da DLQ |
| `BIGQUERY_DLQ_TTL_SECONDS` | 604800 | validade das chaves da DLQ |
| `BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS` | 300 | intervalo do worker de drain |
| `BIGQUERY_DLQ_DRAIN_BATCH` | 100 | itens por varredura |
| `BIGQUERY_DLQ_DRAIN_ENABLED` | true | desliga o drain automático |
| `BIGQUERY_SHUTDOWN_DRAIN_SECONDS` | 3.0 | espera **total** do pool e da thread de flush no encerramento (D22, etapa 2) |
| `COR_ALERT_WRITE_DEADLINE_SECONDS` | 8.0 | prazo que a tool de alerta espera pela escrita |

## Operação

```bash
# o que está parado, sem consumir a fila
kubectl exec -it deploy/mcp -- uv run python -m src.utils.bq_dlq_replay --dry-run

# só a profundidade (também aparece em /health/detail, check `bigquery_dlq`)
kubectl exec -it deploy/mcp -- uv run python -m src.utils.bq_dlq_replay --depth-only

# reprocessar após corrigir a causa
kubectl exec -it deploy/mcp -- uv run python -m src.utils.bq_dlq_replay --limit 500
```

Quando o check apontar item em **poison** — payload que o BigQuery recusou em
definitivo, e que o drain automático nunca reprocessa porque repeti-lo não muda
o desfecho:

```bash
# 1. diagnosticar: erro do BigQuery e campos do payload (conteúdo omitido)
kubectl exec -it deploy/mcp -- uv run python -m src.utils.bq_dlq_replay --poison

# 2a. corrigida a causa (schema ajustado, coluna criada), devolver à DLQ
kubectl exec -it deploy/mcp -- uv run python -m src.utils.bq_dlq_replay \
  --requeue-poison --table rj-iplanrio.brutos_eai_logs.feedback

# 2b. ou, se for irrecuperável, descartar (irreversível, exige --confirmar)
kubectl exec -it deploy/mcp -- uv run python -m src.utils.bq_dlq_replay \
  --purge-poison --table rj-iplanrio.brutos_eai_logs.feedback --confirmar
```

`--mostrar-payload` inclui o conteúdo na listagem. É opt-in porque o payload
carrega dado pessoal; use só quando o erro do BigQuery não bastar.

`check_bigquery_dlq` degrada `/health/detail` quando há item pendente, e não é `critical`: item na DLQ significa log atrasado, não servidor incapaz de atender — derrubar o pod por isso trocaria perda de log por indisponibilidade da aplicação. Item em poison degrada a partir do primeiro e só sai com uma das ações acima — ver D16.
