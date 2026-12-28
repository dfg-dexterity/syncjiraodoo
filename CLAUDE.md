# syncjiraodoo — guia para o Claude Code

Sincronizador de Horas: apontamentos do Jira/Clockwork Pro → planilhas de
horas do Odoo. Python só com a biblioteca padrão; testes com
`python3 -m unittest discover -t . -s tests`. App em produção:
https://horas.dexterityit.com.br (servidor Vultr `45.63.77.123`,
`/opt/syncjiraodoo`, Docker + Caddy).

## Processo de registro de cada melhoria (obrigatório)

Toda melhoria ou correção entregue neste repositório segue este roteiro,
na ordem, sem exceção:

1. **Jira — projeto JI ("IMI | Desenvolvimentos Claude")**: criar uma
   **Tarefa** sob o épico **JI-254** "[Sincronizador de Horas] Integração
   Jira/Clockwork → Odoo". **Exceção — item do roadmap**: quando a entrega
   implementa um item `S###` do roadmap, o registro é uma **Subtarefa da
   História do item** (épico JI-1103), não uma Tarefa no JI-254 — ver
   "Roadmap" abaixo. Convenções do projeto:
   - Resumo com prefixo `[Sincronizador de Horas]` + emoji + título curto.
   - Descrição em Markdown com as seções *Objetivo*, *Entregas*,
     *Validação* (quantidade de testes) e *Referências* (link do PR e,
     quando houver, chamado de origem e seção do manual).
   - Labels: `TI` + `melhoria` (ou `bug` para correções). Responsável:
     Diego Gozer (`712020:3a98a142-a5ce-443c-b3f2-32cd080d2583`).
   - Cloud ID / site: `https://dexterityit.atlassian.net`.
2. **Horas**: **sempre perguntar ao Diego** quantas horas apontar em cada
   tarefa (nunca estimar por conta própria) e registrar o worklog na
   tarefa com `addWorklogToJiraIssue`.
3. **Passos manuais do Diego**: sempre que uma entrega depender de uma
   ação que só o Diego pode fazer (atualizar o servidor, criar projetos no
   Odoo, gerar um token, configurar algo pela tela…), criar **uma Tarefa
   por passo** no mesmo épico JI-254, com resumo
   `[Sincronizador de Horas] [Manual step] <o que fazer>`, descrição com
   o passo a passo (comandos prontos para colar) e **data de vencimento
   (`duedate`) igual ao dia da criação**. A única exceção é o "mergear"
   do PR, que não vira tarefa. Nunca deixar um passo manual só na
   conversa.
4. **Notion**: atualizar o manual do usuário **TI-14-005 — Integração
   Jira + Odoo** (página `3abc69371e1780e68214d5e8bac70285`): mapa da
   tela (seção 3) e a seção da funcionalidade afetada.
5. **Teams**: avisar o time no canal **Avisos Gerais** (team
   "Dexterity - Geral", `teamId 16c14e6a-955a-49df-a36e-7b35a0e29098`,
   `channelId 19:a5797f7659e142e5b348c5e2755f272e@thread.tacv2`), no mesmo
   formato usado para o Dexterity Hub / Jira Insights:
   - Título: `📣 ✨ N novidade(s) no Sincronizador de Horas`.
   - Um bullet por melhoria: emoji + **título em negrito** + uma frase de
     explicação para quem usa (não técnica).
   - Link "Abrir o aplicativo" → https://horas.dexterityit.com.br.
   - @menções: Diego Gozer (`98491966-b413-45f4-873e-c4ca9d364ebd`),
     Julian Cidade (`810394eb-feb2-4b97-bb7d-ebe1ab38b765`),
     Marcelo Bernadelli Garcia (`1bf6942b-2c96-4df3-94cc-9df9ba3eb904`),
     Henrique de Lara (`f6de0640-88b3-4407-adb7-46fa2ca0f60c`),
     Jéssica Cavalheiro (`d9773a58-d1b0-47a7-bc2a-dfc484d37ddf`),
     Gabriela Firmiano da Silva (`9d1fc12b-01b0-4e02-9f74-bba5474f2b8f`).

Histórico: o desenvolvimento inicial (PRs #1–#8) foi apontado na TAD-965;
a partir do PR #9 tudo é registrado no épico JI-254.

## Roadmap (app ↔ Notion ↔ Jira) — manter sempre sincronizado

O roadmap do Sincronizador segue o processo **TI-14-032** (página
`444c69371e178143ba06c2a2a47b8741`), espelho do TI-14-024 do Dexterity Hub:

- **App (mestre de id, título, descrição, estágio e ordem)**:
  `sync_jira_odoo/roadmap.json`, mostrado na aba 🚀 Roadmap. Ids `S###`
  (próximo livre: `roadmap.load().proximo_id()`); estágios `fazendo`,
  `planejado`, `avaliacao`, `entregue`, `fora`. **Nunca apagar item**:
  entregue → `entregue` (+ `entregue_em`, `pr`); descartado → `fora`
  (+ `motivo`).
- **Notion (mestre das dimensões de planejamento)**: base "🗂 Roadmap da
  solução — Sincronizador de Horas"
  (`collection://444c6937-1e17-81bd-86f3-000b364f038d`), uma linha por item.
- **Jira (mestre do status e das horas)**: uma **História** `S### <título>`
  por item sob o épico **JI-1103**, com os rótulos `sincronizador-horas`,
  `roadmap-sincronizador`, `roadmap-S###`, `onda-N`, `cat-*` e
  `em-avaliacao` (só enquanto em avaliação), componente "Sincronizador Horas
  JIRA Odoo". **Nunca usar** os rótulos `roadmap`, `dexterity-hub` ou
  `roadmap-R###`: são do Dexterity Hub, cuja sincronização automática roda
  no mesmo projeto JI.

**Regra: toda entrega termina com os três iguais.** Em cada entrega (e sempre
que o Diego pedir um item novo, mudar a prioridade ou desistir de um item):

1. Atualizar o `roadmap.json` no mesmo PR (item novo, estágio, texto).
2. Refletir na hora, via MCP, o que a sincronização faria — sem esperar a CI:
   linha da base do Notion (Nome, Descrição, Estágio, Ordem no app, Status no
   Jira, Ticket Jira, Entrou em / Entregue em / PR / Saiu do app em, Última
   sincronização) e História do Jira (resumo, descrição, rótulos, status:
   `fazendo` → Em andamento, `entregue` → Concluído, `fora` → Cancelado com o
   "Motivo do cancelamento").
3. Item novo: preencher também as dimensões da linha no Notion (Onda,
   Categoria, Área, Telas, Tamanho, Impacto, Valor para, Origem, Sugerido
   por, Pré-requisitos) e criar a História com os rótulos acima.
4. Entrega de item do roadmap: registrar o trabalho como **Subtarefa da
   História** (resumo, descrição, labels e responsável como na Tarefa do
   passo 1 do roteiro), apontar ali as horas que o Diego informar e concluir
   a História. Entrega fora do roadmap: Tarefa no JI-254, como sempre.
5. Conferir com `python3 -m sync_jira_odoo.roadmap_sync --dry` quando houver
   credenciais (aqui a rede para o Jira/Notion é bloqueada; a CI
   `.github/workflows/roadmap-sync.yml` roda a cada push na `main`, todo dia
   e sob demanda). O relatório esperado depois de uma entrega é "nada a
   fazer".

Sugestões de melhoria que surgirem durante o trabalho entram como item
`avaliacao` no `roadmap.json` (com linha e História), não ficam só na
conversa.

## Fluxo de código

- Branch de trabalho: `claude/jira-odoo-sync-test-vos5yi`, recriado a
  partir de `origin/main` após cada merge (`git checkout -B … origin/main`).
- Commits como Diego Gozer (`-c user.name="Diego Gozer"
  -c user.email="logindodiego@gmail.com"`), mensagem em português.
- PR em rascunho; o Diego diz "mergear" e o merge é feito por aqui.
- Depois do merge, a produção é atualizada pelo Diego:
  `cd /opt/syncjiraodoo && git pull && docker compose --env-file .env.compose up -d --build`.
- Credenciais nunca entram no repositório (`.env`, `.users.json` e
  `.sync_*` ficam fora do git).
