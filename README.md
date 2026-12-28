# syncjiraodoo

Sincroniza apontamentos de horas do **Jira/Clockwork Pro** para timesheets do
**Odoo Online**, usando apenas a biblioteca padrão do Python (`xmlrpc.client`
para o Odoo, `urllib` para o Jira). Sem dependências externas.

## Início rápido (sem terminal)

1. **Abra o aplicativo:** dê **duplo clique em `Iniciar Sincronizador.command`**
   (macOS) — ou rode `python3 -m sync_jira_odoo.web`. O navegador abre sozinho.
2. **Crie o primeiro acesso:** na primeira abertura, o app pede um e-mail e
   senha para o **usuário administrador**. Depois, todo acesso exige login.
3. **Configure as conexões na própria tela** (seção "Conexões"): endereço e
   credenciais do Jira e do Odoo, com botão *Testar conexões*. Fica salvo no
   `.env` local (fora do git) e carregado automaticamente nas próximas vezes —
   ninguém precisa exportar variáveis.
4. **Clique em "Simular (não grava nada)"** para conferir o que entraria e,
   estando tudo certo, **"▶ Sincronizar agora"**.

A mesma tela edita o de-para de projetos/pessoas e mostra a atividade:
resumo de cada execução, cada apontamento importado no Odoo (com filtro) e o
log técnico.

**⏰ Sincronização automática:** dentro da seção Sincronizar, escolha a
frequência — a cada 30 min / 1 h / 4 h, ou uma vez por dia em um horário
(de Brasília) — e salve. O próprio aplicativo dispara a sincronização
incremental sozinho (agendador interno; nada de cron), mostra a próxima
execução prevista e registra cada rodada no histórico como "automática".
A agenda fica em `.sync_schedule.json` (fora do git) e sobrevive a
reinícios sem duplicar execuções.

**✅ Concluir tarefas:** o botão marca como concluídas no Odoo (state
`1_done`) as tarefas cujas issues já foram finalizadas no Jira
(statusCategory *done*). Só toca tarefas criadas pelo sync (marcador
`[KEY-N]`) e ainda abertas; tarefas manuais nunca são alteradas. Também
disponível como opção nas Opções avançadas da sincronização e na agenda
automática ("concluir tarefas também").

**📅 Fechamento de período:** a aba compara as horas do **Clockwork Pro**
com as do **Odoo** em um dia, semana ou mês — totais, por projeto e por
pessoa — e lista nominalmente cada diferença: falta no Odoo, horas/data/
projeto divergentes, duplicado, só no Odoo (worklog apagado/movido no
Jira), lançado à mão no Odoo e sem destino (ex.: Departamento Dexterity
vazio). Somente leitura; cada fechamento fica gravado em
`.sync_closings.json` (fora do git) e pode ser revisto na própria aba.
Refazer o mesmo período substitui o fechamento anterior.

**Conferência Jira × Odoo:** a seção compara item a item o que está no Jira
com o que foi gravado no Odoo (data, horas, descrição), sem alterar nada —
cada item sai como ✓ ok, ≠ divergente (mostrando o que difere), faltando ou
duplicado. Os problemáticos podem ser marcados e **reimportados com um
clique** (regrava a partir do Jira; aparece como "reimportação" no
histórico e no log de importados, que registra também o id do worklog).

**🐞 Reportar problema:** o botão no topo abre um formulário (título +
descrição) que registra o relato como **issue no GitHub** do projeto, com o
e-mail de quem reportou e o resumo da última execução anexados. Requer
configurar na seção Conexões um token do GitHub (fine-grained, permissão
*Issues: write* no repositório; variáveis `GITHUB_TOKEN` e `GITHUB_REPO`,
repositório padrão `dfg-dexterity/syncjiraodoo`).

## Acesso da equipe (usuário e senha)

- **Todo acesso exige login.** Senhas ficam com hash `scrypt` + salt em
  `.users.json` (permissão 0600, fora do git); sessões expiram em 12 h e
  caem quando o app reinicia.
- **Administradores** veem a seção **Equipe** no app: adicionam pessoas
  (e-mail + senha inicial, opcionalmente administrador) e removem acessos.
  O último administrador não pode ser removido.
- **Recuperação pelo terminal:** `python3 -m sync_jira_odoo.web --add-user
  email@empresa.com.br` cadastra (ou redefine a senha de) um administrador.
- **Para o time acessar na rede interna:** rode o app numa máquina fixa com
  `--host 0.0.0.0` e compartilhe `http://ip-da-maquina:8765`.
- **Para acessar pela internet:** use o kit pronto da seção seguinte —
  nunca exponha a porta 8765 diretamente (HTTP puro, senha em claro).

## Publicar na internet (HTTPS automático)

O repositório traz um kit Docker pronto (`Dockerfile`, `docker-compose.yml`,
`Caddyfile`): o Caddy emite e renova o certificado HTTPS sozinho e repassa o
tráfego ao aplicativo; com HTTPS na frente, o cookie de sessão sai com o
flag `Secure`. Como Jira e Odoo são serviços na nuvem, o app pode morar em
qualquer servidor.

**Passo a passo (VPS de ~US$ 5/mês — Hetzner, DigitalOcean, Lightsail…):**

1. Crie um servidor Ubuntu com Docker instalado
   (`curl -fsSL https://get.docker.com | sh`).
2. No seu DNS, aponte um subdomínio para o IP do servidor
   (ex.: `horas.suaempresa.com.br → A → IP`).
3. No servidor:
   ```bash
   git clone https://github.com/dfg-dexterity/syncjiraodoo.git
   cd syncjiraodoo
   echo "APP_DOMAIN=horas.suaempresa.com.br" > .env.compose
   docker compose --env-file .env.compose up -d --build
   ```
4. Abra `https://horas.suaempresa.com.br`, crie o usuário administrador e
   configure as conexões pela tela. Tudo que persiste (credenciais,
   usuários, de-para, estado e logs) fica no volume `sjo_data`.

**Alternativa sem servidor (túnel):** rodando o app numa máquina do
escritório que fique sempre ligada, um
[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
publica `http://localhost:8765` num domínio seu com HTTPS, sem abrir porta
no roteador. Bom para começar; o VPS é a opção mais estável.

Recomendações para exposição pública: senhas longas para todos os usuários,
mantenha o servidor atualizado e acompanhe a seção Atividade — todo acesso
ao app exige login e toda importação fica registrada.

> O Clockwork Pro grava os apontamentos como **worklogs nativos do Jira**;
> por isso o sync lê a API nativa de worklogs (`/rest/api/3/worklog/*`) e
> cobre tudo que é registrado pelo Clockwork — timers, ajustes manuais e
> lançamentos retroativos.

## Como funciona

Para cada worklog alterado desde a última execução, o sync garante a cadeia
projeto → tarefa → timesheet no Odoo:

| Jira | Odoo | Localizado por |
|---|---|---|
| Projeto (ex.: `CDV`) | `project.project` | marcador `[CDV]` no nome, ou `JIRA_ODOO_PROJECT_MAP` |
| Issue (ex.: `CDV-331`) | `project.task` | marcador `[CDV-331]` no nome |
| Worklog (ex.: id `27279`) | `account.analytic.line` | marcador `[jira-worklog:27279]` na descrição |
| Autor do worklog | `hr.employee` | e-mail (`work_email` ou login do usuário), ou `JIRA_ODOO_EMPLOYEE_MAP` |

Os marcadores tornam a sincronização **idempotente e sem estado no servidor**:
rodar duas vezes não duplica nada; worklogs editados no Jira atualizam o
timesheet correspondente; worklogs apagados podem remover o timesheet
(opt-in via `--delete`). O progresso incremental fica num arquivo local
`.sync_state.json` (fora do versionamento).

## Configuração

Credenciais **somente** por variáveis de ambiente — nunca em arquivos
versionados. Copie `.env.example` para `.env` (ignorado pelo git), preencha e
carregue no shell (`set -a; source .env; set +a`).

| Variável | Obrigatória | Descrição |
|---|---|---|
| `ODOO_URL` | sim | ex.: `https://dexterityit.odoo.com` |
| `ODOO_DB` | sim | ex.: `dexterityit` |
| `ODOO_USER` | sim | login do usuário Odoo |
| `ODOO_API_KEY` | sim | chave de API do Odoo (Preferências → Segurança da Conta) |
| `JIRA_URL` | sim | ex.: `https://dexterityit.atlassian.net` |
| `JIRA_USER` | sim | e-mail da conta Atlassian |
| `JIRA_API_TOKEN` | sim | token de API do Atlassian |
| `JIRA_PROJECT_KEYS` | não | filtro de projetos, ex.: `RDF,TAD,FIAG` (vazio = todos) |
| `JIRA_ODOO_PROJECT_MAP` | não | JSON key Jira → nome exato do projeto no Odoo |
| `JIRA_ODOO_EMPLOYEE_MAP` | não | JSON accountId/e-mail Jira → e-mail do funcionário no Odoo |
| `DEFAULT_EMPLOYEE_EMAIL` | não | funcionário usado quando o autor não for resolvido |
| `MAPPING_FILE` | não | caminho da tabela de-para (padrão: `mapping.json`) |

## Tabela de-para (`mapping.json`)

A forma recomendada de configurar os mapeamentos é o arquivo **`mapping.json`**
(versionável — não contém segredos), editável à mão ou pela interface web:

```json
{
  "restrict_to_mapped_projects": false,
  "projects": [
    { "odoo": "Casa dos Ventos", "jira": ["CDV", "CCDV"] }
  ],
  "users": [
    { "jira": "diego@dexterityit.com.br", "odoo": "diego@dexterityit.com.br",
      "nome": "Diego Gozer" }
  ]
}
```

- **Projetos N:1** — uma linha aceita várias keys Jira apontando para o mesmo
  projeto Odoo (ex.: o projeto greenfield `CDV` e o AMS `CCDV` consolidando em
  "Casa dos Ventos").
- **Usuários** — a coluna `jira` aceita e-mail ou `accountId` (necessário
  quando o perfil Atlassian oculta o e-mail).
- **`restrict_to_mapped_projects`** — com `true`, só os projetos mapeados são
  sincronizados (a menos que `JIRA_PROJECT_KEYS`/`--projects` digam outra coisa).
  Projetos com roteamento por departamento ou por componente contam como mapeados.
- **Três modos, definidos pela categoria** — cada projeto do Jira chega ao
  Odoo de um destes jeitos; quem decide é a categoria do projeto (prefixo do
  nome no Jira), conforme a regra da empresa TI-04-016:

  | Categoria | Modo | No Jira | No Odoo |
  |---|---|---|---|
  | DAMS, PAMS, DEF, DEA, PEF, PEA (e ARQ) | Projeto | Projeto | Projeto — sempre projeto por projeto (linha de `projects` da key) |
  | IMI, IPA | Componente | Projeto + Componente | `"<projeto Jira> \| <centro de custo>"` — o centro de custo vem do de-para de cada (projeto, componente) |
  | ITPR | Departamento | Projeto + Departamento Dexterity | `"<projeto Jira> \| <centro de custo>"` — o departamento da issue é o centro de custo |

  Os centros de custo são as opções do campo "Departamento Dexterity" do
  Jira. Projetos sem prefixo conhecido não têm regra: o modo é escolhido na
  tela.
- **`department_routing`** (ITPR) — o projeto Odoo é decidido pelo campo da
  issue, não pela key:
  `{"field": "Departamento Dexterity", "projects": ["TAD", "RDF"],
  "concat": true, "empty": "erro", "map": []}`. Com `concat`, o projeto Odoo
  é montado como `"<nome do projeto Jira> | <departamento>"`
  (ex.: `ITPR | Tarefas Avulsas | FI - Financeiro`); linhas em `map`
  (`{"departamento", "odoo", "projeto"}`) funcionam como exceções e têm
  precedência.
- **`component_routing`** (IMI/IPA) — de-para (projeto, componente) →
  centro de custo:

  ```json
  {"projects": ["JI", "DU"], "concat": false, "empty": "erro", "map": [
    {"projeto": "JI", "componente": "Dexterity Hub", "centro_custo": "TI - Tecnologia"},
    {"projeto": "JI", "componente": "", "centro_custo": "R&D - Inovação & Melhoria"},
    {"projeto": "DU", "componente": "", "odoo": "Dexterity University"}
  ]}
  ```

  `centro_custo` monta o projeto Odoo `"<nome do projeto Jira> | <centro de
  custo>"`; `odoo` é a exceção (nome exato de outro projeto) e vence o
  centro de custo. A linha com `"componente": ""` vale para a **issue sem
  componente**. Componente sem linha gera aviso e é pulado; issue sem
  componente e sem linha é erro; issue com **mais de um componente** é
  sempre erro (em vermelho, uma vez por issue) — os apontamentos ficam de
  fora até a correção.
- **Arquivos antigos** continuam válidos: `"concat": true` no componente
  (montava `"<projeto Jira> | <componente>"`), exceções globais (linhas sem
  `projeto`) e `"empty": "projeto"` (issue sem valor usa o projeto Odoo da
  linha de `projects` da key). A tela nova grava sempre no formato acima
  (`concat: false`, `empty: "erro"`, linhas com `projeto`). Precedência:
  exceção do projeto → exceção global → centro de custo → montagem antiga.
  Uma key não pode estar nos dois roteamentos.
- Nos modos roteados o projeto Odoo de destino precisa existir — nunca é
  criado automaticamente pela sincronização. Valor sem destino gera aviso e
  é pulado (nada se perde: corrija e rode de novo com `--since` retroativo).
  O Fechamento usa a mesma regra para dizer em qual projeto cada worklog
  deveria estar.
- **Tela 🗺️ De-para** — uma linha por projeto do Jira, agrupada por
  categoria, com o modo travado (🔒) pela categoria. No modo Componente,
  escolha o centro de custo da "issue sem componente" e o de cada
  componente; a tela mostra o projeto Odoo resultante e ✓/✕ antes de salvar.
  A tela busca ao vivo (`GET /api/catalog`, cache de 5 min; botão ↻ força)
  os projetos, componentes e departamentos do Jira e os projetos e
  funcionários do Odoo. Linhas antigas fora da regra aparecem com ⚠ e
  "✨ Aplicar regra da empresa" as coloca no modo da categoria. A faixa
  "⚠ projetos de destino não existem no Odoo" lista o que falta e, para
  administradores, **➕ Criar no Odoo** cria os marcados
  (`POST /api/odoo-projects`, com planilha de horas habilitada; os que já
  existem, mesmo arquivados, são mantidos).
- O arquivo tem precedência sobre `JIRA_ODOO_PROJECT_MAP` /
  `JIRA_ODOO_EMPLOYEE_MAP`, que continuam funcionando.

## Interface web de monitoramento

```bash
python3 -m sync_jira_odoo.web --port 8765
# abra http://127.0.0.1:8765/
```

Na interface você pode:

- **editar as tabelas de-para** de projetos e usuários (com validação) e
  salvar direto no `mapping.json`;
- **testar as conexões** com Odoo e Jira;
- **disparar um dry-run ou a sincronização**, com data inicial opcional e
  propagação de exclusões opt-in;
- **monitorar**: status em tempo real, histórico das últimas execuções
  (criados/atualizados/pulados/removidos/avisos — inclusive das execuções via
  cron, que gravam no mesmo `.sync_history.json`), avisos da última execução
  e o log ao vivo.

A interface não tem autenticação: mantenha-a em `127.0.0.1` ou rede interna.

## Uso

```bash
# 1. Validar credenciais (Odoo version/authenticate + Jira /myself)
python3 -m sync_jira_odoo --test-connection

# 2. Ensaiar sem gravar nada
python3 -m sync_jira_odoo --since 2026-06-01 --dry-run -v

# 3. Sincronizar de verdade
python3 -m sync_jira_odoo --since 2026-06-01

# Execuções seguintes são incrementais (usam .sync_state.json)
python3 -m sync_jira_odoo

# Restringir projetos e propagar exclusões do Jira
python3 -m sync_jira_odoo --projects RDF,TAD --delete
```

Agendamento via cron (a cada 30 min):

```cron
*/30 * * * * cd /opt/syncjiraodoo && set -a && . ./.env && set +a && python3 -m sync_jira_odoo >> sync.log 2>&1
```

## Administração compartilhada

Para outra pessoa administrar a integração, ela precisa de três coisas:

1. **Acesso ao código** — no GitHub: *Settings → Collaborators and teams →
   Add people*, papel **Write** (edita `mapping.json`, abre PRs) ou **Admin**
   (gerencia o repositório).
2. **Credenciais próprias** — nunca compartilhe chaves pessoais:
   - **Odoo:** o ideal é um usuário de serviço (ex.: `integracao@…`) com
     acesso a Projetos, Planilhas de Horas e Funcionários; a pessoa gera a
     chave em *Preferências → Segurança da Conta → Chaves de API*.
   - **Jira:** cada administrador cria seu token em
     <https://id.atlassian.com/manage-profile/security/api-tokens>; a conta
     precisa enxergar todos os projetos mapeados (os worklogs visíveis
     seguem a permissão do token).
   - As credenciais ficam no `.env` da máquina que executa (fora do git).
3. **Acesso à máquina que executa** — para operação realmente compartilhada,
   rode em uma máquina fixa (servidor interno) com cron, em vez do laptop de
   alguém. A interface web (`python3 -m sync_jira_odoo.web`) não tem
   autenticação: mantenha em `127.0.0.1` ou rede interna confiável.

## Arquivos de estado e logs

Todos ficam no diretório de execução, fora do versionamento:

| Arquivo | Conteúdo |
|---|---|
| `.sync_state.json` | ponto de avanço incremental (última execução ok) |
| `.sync_history.json` | resumo das últimas 200 execuções (contadores + avisos) — alimenta o Monitor da interface web |
| `.sync_import_log.jsonl` | um registro por timesheet criado/atualizado/removido no Odoo (últimos 5 000) — seção "Importados no Odoo" da interface web; dry-run não grava |
| `.sync_run.log` (+ `.1`…`.3`) | log completo de execução (cada linha do que o sync fez), rotativo em 2 MB × 3 — `--log-file` muda o caminho, `--log-file ''` desativa |
| `.users.json` | usuários do aplicativo (hash de senha `scrypt` + salt; nunca a senha) |

## Decisões de mapeamento

- **Autor → funcionário:** resolução por `JIRA_ODOO_EMPLOYEE_MAP[accountId]` →
  `JIRA_ODOO_EMPLOYEE_MAP[email]` → `emailAddress` exposto pelo Jira. Se o
  perfil Atlassian ocultar o e-mail, mapeie o `accountId` explicitamente.
  Autores não resolvidos geram aviso e o worklog é pulado (nada é perdido:
  a próxima execução com `--since` retroativo recupera).
- **Data do timesheet:** data local do campo `started` do worklog (respeita o
  fuso do apontamento, ex.: `-03:00`).
- **Horas:** `timeSpentSeconds / 3600`, arredondado a 2 casas.
- **Descrição:** texto do comentário do worklog (ADF achatado para texto puro)
  ou, sem comentário, o resumo da issue.

## Roadmap (app, Notion e Jira sempre iguais)

O que vem por aí no Sincronizador fica em três lugares que dizem a mesma
coisa — processo **TI-14-032** no Notion:

| Onde | O que guarda | Quem manda |
|---|---|---|
| `sync_jira_odoo/roadmap.json` (aba **🚀 Roadmap** do app) | id `S###`, título, descrição, estágio e ordem | o app |
| Base "🗂 Roadmap da solução — Sincronizador de Horas" (Notion) | o mesmo + onda, categoria, tamanho, impacto, prioridade, pré-requisitos, decisão pendente… | o Notion, no que é planejamento |
| Histórias `S### <título>` no épico **JI-1103** (Jira) | o trabalho: status, subtarefas e horas | o Jira, no status |

Estágios do `roadmap.json`: `fazendo`, `planejado`, `avaliacao`, `entregue`
(com `entregue_em` e `pr` opcionais) e `fora` (com `motivo` opcional). **Item
nunca é apagado do arquivo**: entregue vira `entregue`, descartado vira `fora`.

```bash
python3 -m sync_jira_odoo.roadmap_sync --dry   # mostra o que mudaria; não grava
python3 -m sync_jira_odoo.roadmap_sync         # grava as diferenças
```

O que a sincronização faz, e só isso:

- **app → Notion e Jira**: cria a linha e a História do item novo; leva título,
  descrição, estágio e ordem; `fazendo` inicia a História, `entregue` conclui e
  `fora` cancela (com o motivo);
- **Notion → Jira**: a Onda e a Categoria da base viram os rótulos `onda-N` e
  `cat-*` da História;
- **Jira → Notion**: o status e o link da História vão para as colunas
  "Status no Jira" e "Ticket Jira".

Ela nunca apaga nada, nunca reabre História e nunca toca nas outras colunas da
base. Linha ou História sem item no arquivo, estágio que não bate com o status
e ids repetidos saem como **aviso/erro** no relatório. Um **freio** recusa a
rodada inteira (nada é gravado) se ela fosse criar mais de 5 itens ou cancelar
mais de 3 de uma vez — sinal de token ou base errados; `--permitir-massa`
libera quando for isso mesmo.

Credenciais (variáveis de ambiente ou `.env`): `NOTION_TOKEN` (integração
interna do Notion com acesso à base), `JIRA_USER` e `JIRA_API_TOKEN`.
`JIRA_URL` e `NOTION_ROADMAP_DB` são opcionais — o padrão vem do
`roadmap.json`.

O workflow `.github/workflows/roadmap-sync.yml` roda a mesma sincronização a
cada push na `main` que mexe no roadmap, todo dia às 06:17 e sob demanda
(*Run workflow*). Ele usa os secrets `NOTION_TOKEN`, `JIRA_USER` e
`JIRA_API_TOKEN`; sem eles, só avisa. As rodadas automáticas só **gravam** com
a variável do repositório `ROADMAP_SYNC_ESCREVER=1` — sem ela, mostram o plano.

## Testes

```bash
python3 -m unittest discover -t . -s tests
```

Os testes usam dublês em memória — não tocam Jira nem Odoo reais.

## Limitações conhecidas

- Worklogs com restrição de visibilidade no Jira aparecem conforme a
  permissão do token usado.
- Renomear manualmente um projeto/tarefa no Odoo removendo o marcador `[KEY]`
  faz o sync criar um novo registro na próxima execução.
- A exclusão (`--delete`) remove apenas linhas com o marcador
  `[jira-worklog:N]`; timesheets manuais nunca são tocados.
