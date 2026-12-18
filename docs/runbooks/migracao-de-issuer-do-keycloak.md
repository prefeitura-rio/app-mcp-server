# Migração de issuer do Keycloak

Checklist para trocar o realm que emite os tokens OAuth do MCP sem derrubar o
Salesforce. É um procedimento planejado, não a resposta a um alerta.

Em 08 e 09/12/2026 a troca da Identidade Carioca v1 para a v2 foi feita sem
coordenar os dois lados: o MCP passou a aceitar só o realm novo enquanto o
Salesforce ainda mandava token do antigo, e 919 actions do Agentforce falharam
com 401 (CHATR-497). A regra que evita isso: **o MCP aceita os dois realms antes
de o cliente virar, e só deixa de aceitar o antigo depois.**

## O que saber antes

- **Formato das variáveis:** seção
  [Mais de um realm](../../AUTHENTICATION.md#mais-de-um-realm-migração-de-issuer)
  do `AUTHENTICATION.md`.
- **Onde ficam os valores:** Infisical `https://secrets.dados.rio`, projeto
  `superapp-mcp`, ambientes `stg` e `prod`. O cluster sincroniza o secret
  `mcp-secrets` a cada 60 s.
- **Salvar no Infisical já é um deploy.** O Reloader recria os pods a cada
  mudança em qualquer chave do projeto, sem PR nem aprovação.
  - Em produção, o canário leva pelo menos 15 min (pausas de 5 e 10 min). Até o
    fim, pods com a configuração antiga e a nova atendem juntos.
  - Em staging, o blue-green não promove sozinho: a configuração nova só atende
    depois do `promote` (passo 1).
- **O canário não percebe 401.** A análise dele só conta 5xx
  ([failed-canary.md](failed-canary.md)), então uma configuração que recusa todo
  token OAuth é promovida como saudável. Quem confere é você.
- **O token estático esconde o problema.** Quem usa `VALID_TOKENS` continua
  passando; teste sempre com um token do Keycloak.

## Pré-requisitos

- [ ] A imagem em produção é posterior à `v2026.10.26-1` e contém o #283. As
      versões anteriores leem a lista inteira como um issuer só e recusam todos
      os tokens OAuth. Vale também para rollback de imagem durante a migração.
- [ ] O client do Salesforce existe no realm novo, e quem administra o
      Salesforce tem o `client_id` e o `client_secret` dele.
- [ ] O `client_id` do realm novo está em `KEYCLOAK_TRUSTED_CLIENTS`. Se for
      diferente do antigo, os dois ficam na lista até o passo 4.
- [ ] `issuer` e `jwks_uri` foram copiados da configuração pública do realm novo,
      e não digitados:

      ```bash
      curl -s "<issuer>/.well-known/openid-configuration" | jq '{issuer, jwks_uri, token_endpoint}'
      ```

- [ ] Quem edita o Infisical e quem edita o Salesforce combinaram o horário.
- [ ] A migração já foi ensaiada em staging, com estes mesmos passos.

## Passo 1: o MCP aceita os dois realms

- [ ] Anotar os valores atuais das chaves `KEYCLOAK_*`: são o rollback.
- [ ] No Infisical, acrescentar o realm novo **no fim** de `KEYCLOAK_ISSUER` e de
      `KEYCLOAK_JWKS_URI`, na mesma ordem, e salvar as duas chaves **juntas**. Se
      o cluster sincronizar com uma só alterada, as listas ficam com tamanhos
      diferentes e o JWT é desligado para todos os realms.
- [ ] Só em staging, promover depois de o pod de preview subir:

      ```bash
      kubectl argo rollouts promote mcp -n mcp --full
      ```

- [ ] Esperar o rollout terminar:

      ```bash
      kubectl argo rollouts get rollout mcp -n mcp --watch
      ```

- [ ] Conferir que cada pod aceita os dois realms. O esperado é uma linha
      `Autenticação via JWT ativa para 2 issuer(s)` por pod, e nenhuma
      `Configuração do Keycloak inválida`:

      ```bash
      kubectl logs -n mcp -l app=mcp -c mcp --prefix --tail=-1 --max-log-requests=20 \
        | grep -E "Autenticação via JWT ativa|Configuração do Keycloak inválida"
      ```

- [ ] Testar um token do realm novo **antes** de mexer no Salesforce. O esperado
      é `200`. Se der `401`, pare aqui e veja [Se aparecer 401](#se-aparecer-401).
      Rode primeiro esta linha sozinha e digite os três valores, para o segredo
      não ficar no histórico do shell:

      ```bash
      read -r ISSUER; read -r CLIENT_ID; read -rs CLIENT_SECRET
      ```

      Depois, o teste:

      ```bash
      # staging: https://services.staging.app.dados.rio/mcp/mcp
      MCP_URL=https://services.pref.rio/mcp/mcp

      TOKEN=$(curl -s "$ISSUER/protocol/openid-connect/token" \
        -d grant_type=client_credentials \
        --data-urlencode "client_id=$CLIENT_ID" \
        --data-urlencode "client_secret=$CLIENT_SECRET" | jq -r .access_token)

      curl -s -o /dev/null -w '%{http_code}\n' "$MCP_URL" \
        -H "Authorization: Bearer $TOKEN" \
        -H 'Content-Type: application/json' \
        -H 'Accept: application/json, text/event-stream' \
        -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"migracao-issuer","version":"1"}}}'

      unset TOKEN CLIENT_SECRET
      ```

**Rollback:** voltar as duas chaves aos valores anotados, juntas. O Salesforce
ainda usa o realm antigo e não é afetado.

## Passo 2: o Salesforce vira

- [ ] Na External Credential `MCPRioProd` (em staging, `MCPRioStaging_V2`), trocar
      a URL do token para a do realm novo e atualizar `client_id` e
      `client_secret` do principal. Todas as Named Credentials ligadas a ela viram
      juntas.
- [ ] Chamar uma action que use o MCP, como a busca, e conferir que respondeu.
- [ ] Acompanhar os 401 por alguns minutos, com o comando de
      [Se aparecer 401](#se-aparecer-401).

**Rollback:** voltar a External Credential ao realm antigo. O MCP ainda aceita os
dois.

## Passo 3: esperar os tokens antigos vencerem

- [ ] Esperar pelo menos 1 h depois do passo 2. O Salesforce renova o token a cada
      ~31 min (medido em produção em 17/12/2026).
- [ ] Confirmar que nenhum outro client usa o realm antigo: conferir cada
      `client_id` de `KEYCLOAK_TRUSTED_CLIENTS` com quem o administra. O MCP não
      registra o issuer dos tokens aceitos, só o dos recusados, então o log não
      responde isso.

Não deixe a janela aberta além do necessário: enquanto os dois realms valem, quem
administra qualquer um deles consegue criar um client com um `client_id` aceito.

## Passo 4: o MCP deixa de aceitar o realm antigo

- [ ] No Infisical, remover o realm antigo das duas listas e salvar as duas
      chaves juntas. Na mesma edição, tirar o `client_id` antigo de
      `KEYCLOAK_TRUSTED_CLIENTS`, se for outro.
- [ ] Esperar o rollout (em staging, promover) e conferir
      `Autenticação via JWT ativa para 1 issuer(s)`, com o issuer novo, em cada pod.
- [ ] Acompanhar os 401 por 1 h. `unknown_issuer` com o issuer antigo quer dizer
      que sobrou um cliente nele.

**Rollback:** voltar as duas chaves aos valores do passo 1, com os dois realms.

## Se aparecer 401

Cada recusa gera uma linha de log com o motivo, sem o token:

```bash
kubectl logs -n mcp -l app=mcp -c mcp --since=15m --tail=-1 --max-log-requests=20 \
  | grep -o "motivo=.*" | sort | uniq -c | sort -rn
```

O contador `mcp.auth.rejected` traz os mesmos dados em `auth.reason`,
`auth.issuer` e `auth.azp`.

| Motivo | O que é numa migração | O que fazer |
|---|---|---|
| `expired`, até 2 por hora | O Salesforce renovando o token: manda o vencido, recebe 401 e repete com um novo. | Nada; é o normal. |
| `unknown_issuer` | O cliente manda token de um realm que o MCP não aceita. Foi o caso de 08/12. | Voltar a aceitar os dois realms (passo 1). |
| `azp_not_allowed` | O `client_id` do realm novo não está na allowlist. | Acrescentá-lo em `KEYCLOAK_TRUSTED_CLIENTS`. |
| `unknown_kid` ou `invalid_signature` | O JWKS não é o do realm daquele issuer, em geral por ordem trocada nas listas. | Conferir o pareamento das duas listas. |
| `jwks_unavailable` | O pod não conseguiu buscar o JWKS. | Conferir a URL e se o realm responde a partir do cluster. |

Os demais motivos estão em `src/middleware/keycloak_verifier.py` (`MOTIVO_*`).

Se **todos** os tokens OAuth forem recusados, procure antes por
`Configuração do Keycloak inválida` no log de startup: listas de tamanhos
diferentes, entrada vazia ou issuer repetido desligam o JWT inteiro. Nesse caso os
tokens saem como `unknown_issuer`, mesmo os do realm certo.

## Ao trocar a origem do secret

Mudar de onde o `mcp-secrets` é lido (outro Infisical, projeto ou ambiente) tem o
mesmo efeito de editar todas as chaves de uma vez. Foi o que trouxe os 401 de
volta na noite de 08/12: a origem nova ainda tinha os valores do realm antigo.

- [ ] Antes da troca, comparar as duas origens chave a chave, começando pelas
      `KEYCLOAK_*`.
- [ ] Depois, repetir a conferência do log e o teste de token do passo 1.
