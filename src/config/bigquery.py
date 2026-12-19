"""Leitura, escrita em lote, cache e DLQ do BigQuery.

O agrupamento segue quem consome, não o prefixo: as `REDIS_*` daqui são os
timeouts do cache e da DLQ do BigQuery, e a `COR_ALERT_*` é o prazo da gravação
do alerta. Credencial e projeto ficam em `gcp.py`.
"""

from src.config.base import BaseConfig, Booleano, TextoAparado


class BigQueryConfig(BaseConfig, contexto="bigquery"):
    # Onde ficam as tabelas de log (`mcp`, `cor_alerts`, `cor_alerts_queue`, ...).
    # Separado de `BIGQUERY_PROJECT_ID`: o job pode rodar num projeto e gravar em
    # tabela de outro. Os defaults são as tabelas de sempre.
    BIGQUERY_LOGS_PROJECT_ID: TextoAparado = "rj-iplanrio"
    BIGQUERY_LOGS_DATASET_ID: TextoAparado = "brutos_eai_logs"
    GOOGLE_BIGQUERY_PAGE_SIZE: int = 100
    BIGQUERY_CACHE_TTL_SECONDS: int = 3600
    # Timeout de socket do cliente Redis usado como cache do BigQuery. Baixo de
    # propósito: o cache existe para economizar tempo, então esperar por ele mais
    # do que a própria query custaria é o pior dos mundos. Um Redis que aceita a
    # conexão e não responde precisa falhar rápido e cair para o BigQuery.
    REDIS_CACHE_TIMEOUT_SECONDS: float = 2.0
    # Timeout de socket do cliente Redis síncrono usado pela DLQ de escrita. Mais
    # folgado que o do cache porque a escolha aqui é outra: o cache que desiste cedo
    # cai para o BigQuery, que é a fonte da verdade, enquanto a DLQ que desiste cedo
    # cai para arquivo local — em pod efêmero, isso é perder o registro no próximo
    # restart. Vale esperar um pouco mais para gravar no Redis. Mas precisa ter
    # teto: sem ele, um Redis particionado prende a thread do executor para sempre
    # e o fallback em arquivo nunca chega a rodar.
    REDIS_DLQ_TIMEOUT_SECONDS: float = 5.0
    BIGQUERY_TIMEOUT_SECONDS: float = 10.0
    # Tamanho do pool de threads dedicado às leituras do BigQuery. Separado do
    # executor default de propósito: uma leitura que estourou o prazo mantém a
    # thread ocupada até a query terminar sozinha, e no pool default essas threads
    # são as mesmas que gravam log e alerta do COR. Com pool próprio, a
    # leitura lenta só atrapalha leitura.
    BIGQUERY_READ_MAX_WORKERS: int = 8
    BIGQUERY_BATCH_SIZE: int = 50
    # Intervalo do flush periódico do buffer de escrita. Existe porque o gatilho
    # por tamanho (`BIGQUERY_BATCH_SIZE`) sozinho deixa linha parada em memória
    # quando o volume é baixo: sem este laço, a última linha de um horário de pouco
    # tráfego só chegaria ao BigQuery na próxima rajada. Parametrizado para permitir
    # recalibrar o par (tamanho, intervalo) sem deploy de código.
    BIGQUERY_FLUSH_INTERVAL_SECONDS: float = 30.0
    # Teto de linhas mantidas em memória somando todas as tabelas. É uma trava de
    # segurança contra crescimento sem limite: se o flush parar de escoar (BigQuery
    # fora, thread morta), o buffer cresceria até estourar a memória do pod — e o
    # limite de 1536Mi do container transformaria perda de log em OOMKill do
    # servidor inteiro. Ao bater o teto as linhas mais antigas vão para a DLQ, que
    # é recuperável, em vez de simplesmente somirem.
    BIGQUERY_BATCH_MAX_BUFFERED_ROWS: int = 10000
    # Tamanho do pool de threads dedicado às escritas (log/alerta e drain
    # da DLQ). Mesmo motivo do pool de leitura: o retry com backoff de
    # `_insert_rows_json_raw` segura a thread entre as tentativas, e no
    # executor default essas threads são as mesmas que atendem qualquer outra
    # chamada bloqueante do app. Pequeno de propósito — escrita é assíncrona ao
    # usuário e não precisa de paralelismo alto.
    BIGQUERY_WRITE_MAX_WORKERS: int = 4
    # Prazo de cada operação de socket do insert (conectar, cada leitura): não é
    # teto da chamada inteira, uma resposta que chega aos poucos passa dele. Ainda
    # assim é indispensável. Sem ele, o `insert_rows_json` herda
    # o default do transporte e pode não voltar — o que é grave num ponto
    # específico: o flush de encerramento roda dentro do handler de sinal, e uma
    # chamada pendurada ali segura o processo até o Kubernetes perder a paciência e
    # mandar SIGKILL. Aí não sobra nem o que a DLQ salvaria.
    #
    # Limita também o retry da própria lib, que por padrão repete a requisição por
    # até 10 minutos: com o BigQuery fora, uma tentativa leva no máximo este prazo
    # mais uma última requisição (ver `_insert_rows_json_raw`).
    BIGQUERY_WRITE_TIMEOUT_SECONDS: float = 10.0
    # Teto do flush de encerramento inteiro, com as tabelas em paralelo, e de cada
    # chamada dentro dele — mais curto que o normal porque o
    # orçamento ali é o `terminationGracePeriod` do pod, não a vontade de escrever.
    # Uma tentativa que estoura o prazo cai na DLQ, que é recuperável.
    BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS: float = 5.0
    # Prazo, no encerramento, para o pool de escrita e a thread de flush terminarem o
    # que têm em mãos antes do flush final. O que não terminar não se perde: job que
    # não começou é executado pelo encerramento, e lote preso num insert vai à DLQ.
    # A espera existe para reduzir duplicata, não para evitar perda (CHATR-103, D22).
    #
    # Teto próprio, e não `BIGQUERY_SHUTDOWN_TIMEOUT_SECONDS`, porque os orçamentos
    # são de naturezas diferentes: aquele mede uma chamada de rede, este mede o
    # escoamento de uma fila local. Somados, cabem com folga nos 60s de
    # `terminationGracePeriodSeconds`.
    BIGQUERY_SHUTDOWN_DRAIN_SECONDS: float = 3.0
    # Teto de itens por chave da DLQ no Redis. A DLQ divide instância com o cache
    # de queries: sem teto, uma indisponibilidade longa do BigQuery encheria a
    # memória do Redis e derrubaria o cache junto — falha de escrita virando
    # degradação de leitura.
    BIGQUERY_DLQ_MAX_ITEMS: int = 1000
    # Validade das chaves da DLQ. Além de evitar chave órfã, é o que limita a
    # retenção do dado pessoal que vai no payload (user_id é telefone; alerta do
    # COR carrega endereço e coordenada). O relógio conta a partir da última
    # gravação na chave, não por item.
    BIGQUERY_DLQ_TTL_SECONDS: int = 604800
    # Intervalo entre varreduras do worker que devolve a DLQ ao BigQuery. Folgado
    # porque o cenário que enche a DLQ é indisponibilidade do BigQuery: reprocessar
    # de minuto em minuto só empilharia falha sobre falha enquanto ele não volta.
    BIGQUERY_DLQ_DRAIN_INTERVAL_SECONDS: float = 300.0
    # Quantos itens de DLQ o worker reprocessa por varredura. Limita o tamanho do
    # lote que ocupa uma thread de escrita de cada vez, para o drain não competir
    # com a gravação corrente.
    BIGQUERY_DLQ_DRAIN_BATCH: int = 100
    # Liga/desliga o worker automático de drain. Desligar deixa a DLQ apenas sob
    # reprocessamento manual (`python -m src.utils.bq_dlq_replay`).
    BIGQUERY_DLQ_DRAIN_ENABLED: Booleano = True
    # Prazo que a tool de alerta do COR espera pelo registro no BigQuery antes de
    # responder. Alerta de severidade alta/crítica não passa pelo lote (ver
    # `_SEVERIDADES_SEM_LOTE`), então é insert direto com retry: sem teto, uma
    # indisponibilidade do BigQuery deixaria a tool pendurada por dezenas de
    # segundos — durante a ocorrência, que é justamente quando a resposta importa.
    # Estourado o prazo, a escrita continua em background e a durabilidade fica com
    # retry e DLQ; o que se abre mão é só da confirmação síncrona.
    COR_ALERT_WRITE_DEADLINE_SECONDS: float = 8.0
