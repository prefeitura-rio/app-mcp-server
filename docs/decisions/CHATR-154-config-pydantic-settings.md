# Configuração em pydantic-settings, dividida por contexto

- **Épico**: [CHATR-154](https://iplanrio-pcrj.atlassian.net/browse/CHATR-154)
- **Status**: em andamento; entregues a fase 1 (CHATR-155), exceto `GOVBR_*`, a fase 2 (CHATR-156), a fase 3 (CHATR-157), a
  fase 4 (CHATR-158) e a fase 5 (CHATR-159)
- **Data**: 2026-12-19

O desenho completo e as 8 fases estão no card. Este documento registra as
decisões à medida que cada fase é entregue.

## Fase 1: variáveis sem consumidor (CHATR-155)

Variável que ninguém lê não é migrada: sai antes, para não ganhar módulo, tipo e
teste à toa.

| Variável | Decisão | Motivo |
| --- | --- | --- |
| `EAI_GATEWAY_API_URL`, `EAI_GATEWAY_API_TOKEN` | Removidas | Resíduo do `engine/`, removido no CHATR-128 |
| `PROJECT_ID`, `GCS_BUCKET` | Removidas | Idem. Não confundir com `BIGQUERY_PROJECT_ID` e `WORKFLOWS_GCS_BUCKET`, que estão em uso |
| `SHORT_MEMORY_TIME_LIMIT`, `SHORT_MEMORY_TOKEN_LIMIT` | Removidas | Idem |
| `MCP_SERVER_URL`, `MCP_API_TOKEN` | Saem de `env.py` | Só o `debug_mcp_server.py` usa, e ele não vai na imagem. O script lê as duas com `os.getenv` |
| `LOG_LEVEL` | Mantida | Era código morto quando o card foi escrito; hoje define o nível do log em `src/utils/log.py` |
| `SGRC_URL`, `SGRC_AUTHORIZATION_HEADER`, `SGRC_BODY_TOKEN` | Mantidas | Nenhum código nosso lê, mas o pacote `prefeitura_rio` lê as três do `os.environ` ao abrir chamado |
| `GOVBR_*` (7) | Pendente | Sem consumidor desde o commit `ec32be2`, mas o comentário no código sugere um fluxo planejado. Falta confirmar com quem as adicionou |

Nenhuma das removidas era obrigatória, então `REQUIRED_ENV_VARS` e o preflight
não mudam. Se ainda existirem no Infisical ou no `.env` local, passam a ser
ignoradas; apagá-las de lá é um passo separado.

## Fase 2: infraestrutura base (CHATR-156)

Só o mecanismo. Nenhum contexto foi declarado e nenhum consumidor mudou: o
`env.py` continua sendo a fonte de tudo.

| Arquivo | Papel |
| --- | --- |
| `src/config/base.py` | `BaseConfig`, registro dos contextos, `get_config()` e `validate_all()` |
| `src/config/loader.py` | `load_dotenv()` único, que exporta para `os.environ` |
| `src/config/settings.py` | Fachada: `settings.<contexto>.<VARIAVEL>` |

Um contexto novo declara `class RedisConfig(BaseConfig, contexto="redis")` e tem
o módulo listado em `MODULOS_DE_CONTEXTO`.

Decisões:

- **A fachada fica no `settings.py` atual.** Um `__getattr__` de módulo convive
  com a `class Settings` e as constantes, então não foi preciso nome provisório.
  A fase 7 só retira o que não é configuração.
- **Variável vazia conta como ausente.** Vale o default ou, se for obrigatória, é
  reportada como faltante. Desde a fase 4, valor só com espaços também, como o
  preflight já fazia.
- **Listas chegam como texto ao validador** (`enable_decoding=False`). O padrão
  do pydantic-settings é decodificar JSON, e as nossas são separadas por vírgula.
- **O valor recebido não aparece** em mensagem de erro, no `validate_all()` nem
  no `repr` do objeto, porque pode ser um segredo. Quem escrever um validador
  próprio não deve pôr o valor na mensagem.
- **Sem `env_file`.** O `.env` entra só pelo `os.environ`, que é onde o pacote
  `prefeitura_rio` lê as `SGRC_*`.

## Fase 3: um `.env` só (CHATR-157)

Havia dois: `src/config/.env`, lido pelo python-dotenv e exportado para
`os.environ`, e um `.env` na raiz, lido por um parser próprio em
`src/utils/infisical.py` que não exportava. Fica o primeiro, carregado pelo
`src/config/loader.py`. O parser próprio foi removido.

Precedência: **ambiente do processo > `src/config/.env` > default do código**.

Exceção conhecida: `DEBUG` e `LOG_LEVEL` são lidas no import de `src`, antes do
carregamento, então só valem pelo ambiente do processo. Já era assim, e se
resolve quando as duas virarem campos de um contexto.

Decisões:

- **Quem carrega é o preflight e o `env.py`**, e não `src/__init__.py`. Lá
  rodaria antes do `conftest.py`, e as credenciais locais ganhariam dos valores
  falsos dos testes.
- **O caminho é relativo ao diretório corrente**, como antes. Os testes que não
  podem ver credencial real rodam de um diretório vazio.

Bibliotecas que leem `os.environ` direto, e por isso dependem da exportação:

| Biblioteca | O que lê |
| --- | --- |
| `prefeitura_rio` | `SGRC_*`, só na hora de abrir o chamado. Coberto por teste |
| OpenTelemetry | Opções `OTEL_*` que não passamos no código |
| Clientes do Google (`google-auth`, `storage`, `bigquery`, `genai`) | Credencial padrão, projeto e emuladores, quando não informados no código |
| `fastmcp` | `FASTMCP_*`. Também lê por conta própria um `.env` na raiz, só para essas variáveis |
| `httpx` | Proxy e certificados (`SSL_CERT_FILE`) |
| `langchain_core`, `langsmith` | Tracing do LangSmith |

## Fase 4: os contextos (CHATR-158)

91 variáveis em 18 módulos. O `env.py` virou um shim que reexporta tudo, e
nenhum consumidor mudou.

| Módulo | Variáveis | Quem consome |
| --- | --- | --- |
| `runtime.py` | 8 | `app.py`, `main.py`, vários |
| `auth.py` | 4 | `middleware/`, `app.py` |
| `gcp.py` | 5 | `utils/bigquery.py`, `utils/gcs_storage.py` |
| `bigquery.py` | 21 | `utils/bigquery.py`, `cor_alert_tools.py` |
| `redis.py` | 2 | `context.py`, `multi_step_service/core/` |
| `gemini.py` | 4 | `google_search/` |
| `search.py` | 3 | `tools/search.py` |
| `geo.py` | 4 | equipamentos, alerta do COR, poda |
| `rmi.py` | 5 | `utils/rmi_oauth2.py`, `tools/memory.py` |
| `pgm.py` | 6 | `tools/divida_ativa.py`, `tools/pgm_token.py`, poda |
| `sgrc.py` | 3 | só o pacote `prefeitura_rio` |
| `observability.py` | 6 | `observability/`, `utils/error_interceptor.py` |
| `health.py` | 5 | `health/` (a partir da fase 6) |
| `short_url.py` | 2 | `utils/short_url.py` |
| `rock_in_rio.py` | 2 | `tools/rock_in_rio/` (a partir da fase 6) |
| `workflows/iptu.py` | 9 | `iptu_pagamento/` |
| `workflows/poda.py` | 1 | `poda_de_arvore/` |
| `workflows/equipments.py` | 1 | equipamentos |

O que mudou em relação ao card, escrito em agosto:

- **`short_url.py` é um contexto próprio.** O encurtador deixou de ser do IPTU e
  virou utilitário compartilhado (CHATR-176).
- **`rock_in_rio.py` é novo.** As duas variáveis surgiram depois do levantamento.
- **`DIVIDA_ATIVA_USE_FAKE_API` não foi declarada.** Só existe o nome, numa
  constante que ninguém usa.
- **`GOVBR_*` ficam no `env.py`**, sem contexto, até a confirmação da fase 1.

Decisões:

- **`BIGQUERY_PROJECT_ID` fica em `gcp.py`**, porque a obrigatoriedade dela e a
  das chaves depende de `GOOGLE_AUTH_MODE`. Cada uma é validada no próprio campo:
  um validador do modelo só roda quando todos os campos passam, e a faltante
  ficaria fora do relatório.
- **`IS_LOCAL` só liga com o texto exato `true`.** O modo local afrouxa a
  autenticação, então não se aceita mais formas do que antes.
- **`health.py` e `rock_in_rio.py` toleram valor inválido**, com aviso no log.
  São ajuste fino e não devem derrubar o boot.
- **`DEBUG` e `LOG_LEVEL` estão declaradas, mas ainda são lidas por
  `class Settings`**, até a fase 7.

### Diferença de comportamento

O `env.py` antigo e o novo foram comparados em 1.168 combinações de valor. Com as
variáveis preenchidas e válidas, ou ausentes, tipo e valor são os mesmos. Muda:

| Caso | Antes | Agora |
| --- | --- | --- |
| Opcional em branco | Texto em branco, ou erro se fosse número | Default |
| Obrigatória em branco, fora do preflight | Passava | Erro. O preflight já reprovava |
| Faltante ou inválida no import do `env.py` | Erro na primeira | Um erro só, com todas |

## Fase 5: preflight sem lista duplicada (CHATR-159)

O preflight chama `validate_all()`. Saíram `REQUIRED_ENV_VARS`,
`REQUIRED_ENV_VARS_BY_AUTH_MODE`, o teste de sincronia e os checks separados de
`GOOGLE_AUTH_MODE` e `GEMINI_SEARCH_MODELS`, que os contextos já validam.

Tornar uma variável obrigatória agora é só não dar default ao campo.

Uma linha por problema, com o contexto na frente:

```
[gcp] Variável de ambiente obrigatória ausente ou vazia: WORKFLOWS_GCS_BUCKET
[redis] REDIS_TTL_SECONDS inválida: Input should be a valid integer, ...
```

Decisões:

- **Valor inválido também entra no relatório.** Antes, um número malformado
  passava pelo preflight e derrubava o import do `env.py` com um traceback.
- **Os checks que não são de presença ficam como estavam:** formato da chave do
  GCP, credencial do ADC, tokens vazios, `REDIS_URL` e arquivos de dados. Eles
  seguem lendo o ambiente direto, porque o health check os chama em runtime.
- **`HEALTH_*`, `READINESS_*` e `EXTERNAL_TABLES_*` passam pelo boot, mas não o
  derrubam:** valor inválido vira o default, com aviso.
