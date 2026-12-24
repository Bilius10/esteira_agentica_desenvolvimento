# Esteira Agêntica Local

Ferramenta local que automatiza um fluxo de desenvolvimento como uma **esteira de
agentes de IA**: recebe uma tarefa, passa por 4 agentes isolados
(**Analyst → Planner → Coder → Reviewer**), intercala passos determinísticos
(clonar repo, criar branch, rodar testes, lint, abrir Pull Request, monitorar CI)
e acompanha tudo em um **Kanban board em tempo real**.

Suporta **várias runs ao mesmo tempo**, com fila, histórico em SQLite e retomada
depois de reiniciar o servidor. A UI funciona no computador e no celular.

- Cada agente roda em **sessão isolada**, com sua própria base cognitiva
  (`agents/<agente>/CLAUDE.md`) e recebe apenas o contexto da etapa anterior.
- Os agentes **leem** o repositório clonado, mas não gravam nem executam nada: quem
  grava os arquivos, roda os testes e fala com o GitHub é a esteira.
- O **handoff** entre agentes usa arquivos `.md` de contexto (artefato canônico,
  legível e exibido na UI): o orquestrador lê o `.md` e injeta seu conteúdo no
  prompt do próximo agente, citando o arquivo de origem para rastreabilidade.
- A esteira é **agnóstica de linguagem**: a toolchain (build/test/lint/format) é
  **detectada no repositório** e decidida pelo Coder, não fixada em código.

---

## Requisitos

Tudo roda de verdade, sem modo simulado. São necessários:

| Recurso | Para quê |
|---|---|
| **Python 3.10+** com `pip` e `venv` | rodar o servidor |
| **CLI do Claude** autenticado (`claude login`) | os quatro agentes |
| **git** com nome e e-mail configurados | clonar, comitar e enviar a branch |
| **gh** (GitHub CLI) autenticado (`gh auth login`) | cadastro de repositórios, push, PR, CI e reviews |
| **Docker** | build, testes e lint do projeto |

O repositório da tarefa precisa ter um **`Dockerfile`**. Se ele tiver um stage chamado
`build` (`FROM ... AS build`), é nele que os testes rodam: a imagem final costuma
descartar o compilador e as ferramentas de teste.

---

## Instalação

```bash
# 1. Clone o repositório
git clone <URL_DESTE_REPOSITORIO> esteira
cd esteira

# 2. Crie e ative um ambiente virtual
python3 -m venv .venv
source .venv/bin/activate

# 3. Instale as dependências
pip install -r requirements.txt

# 4. (Opcional) Crie seu arquivo de configuração
cp .env.example .env
```

<details>
<summary>Python sem <code>pip</code> embutido (ex.: alguns builds do 3.13/3.14)</summary>

Se o `venv` for criado sem `pip`, instale-o manualmente:

```bash
python3 -m venv .venv --without-pip
source .venv/bin/activate
curl -sSL https://bootstrap.pypa.io/get-pip.py | python
pip install -r requirements.txt
```
</details>

<details>
<summary>Windows</summary>

Rode a esteira dentro do **WSL** e siga os passos acima. Ela não roda direto no Windows:
o controle dos comandos (parar uma tarefa, corrigir a posse dos arquivos do Docker) usa
recursos do Linux e do macOS.
</details>

---

## Como rodar

```bash
# Com o venv ativado:
uvicorn app.main:app --port 8000
```

Abra **<http://localhost:8000>** e siga dois passos:

1. **+ Cadastrar repositório**: informe a URL do repositório no GitHub, clique em
   **Verificar no GitHub** e ajuste os **padrões das tarefas** (branch base, modelo,
   effort, tentativas, checkpoint, lint e base cognitiva). A esteira usa o `gh`
   autenticado para conferir se o repositório existe e se a sua conta tem permissão de
   escrita nele (ela precisa enviar branches e abrir PRs). O botão **Repositórios**
   lista os cadastrados para editar os padrões ou remover.
2. **+ Nova Tarefa**: escolha o repositório no primeiro campo. Branch, modelo, effort,
   tentativas, checkpoint, lint e base cognitiva já vêm preenchidos com os padrões
   dele e continuam editáveis. Preencha título e descrição.

A tarefa entra no **Backlog** e só começa quando você clica em **Iniciar**.

A esteira não tem login: não a exponha fora da sua máquina.

### Da issue ao merge

Uma tarefa também pode nascer de uma issue do GitHub e terminar com a issue fechada:

1. **Cadastre o repositório** (passo 1 acima).
2. **Traga as issues**: marque as issues abertas no próprio cadastro ou, depois, use
   **Buscar issues agora**. Cada issue vira uma tarefa no backlog, sem iniciar.
3. **Completar dados**: revise o título e a descrição da tarefa trazida da issue.
4. **Iniciar**: a tarefa passa pelas mesmas etapas de qualquer outra.
5. **PR ligado à issue**: o corpo do PR ganha `Closes #N` quando a branch base é a
   branch padrão do repositório no GitHub, ou `Refs #N` quando a base é outra (ou quando
   a branch padrão não pôde ser consultada). Se o corpo já citar a issue (`Fixes #N`,
   `Closes #N`, `Refs #N`...), nada é acrescentado.
6. **Merge**: quando o PR é mesclado, por você no GitHub ou pelo `ESTEIRA_AUTO_MERGE`, a
   esteira fecha a issue com um comentário citando o PR, e o card mostra
   *Concluída, issue fechada*. O detalhe da tarefa indica a issue fechada ou o aviso de
   falha.

### O que acontece quando...

| Situação | O que a esteira faz |
|---|---|
| Há mais tarefas do que vagas | A tarefa fica **na fila**. Quem espera você (aprovação do plano ou review do PR) não ocupa vaga. |
| Uma etapa falha | A tarefa para nela. **Tentar de novo** continua dali. |
| O Reviewer esgota as tentativas | **Tentar de novo** devolve os problemas ao Coder, com uma nova série de tentativas. |
| O Reviewer não responde | A etapa para com erro. Nada é enviado sem revisão. |
| O servidor é reiniciado | O que estava em andamento para com erro, e **Tentar de novo** continua. Nada recomeça sozinho. |
| Alguém comita na branch do PR | Os commits entram na entrega. Em conflito, a esteira para sem sobrescrever ninguém. |
| O CI falha | Comente no PR o que ajustar e clique em **Tentar de novo**. |
| O PR é fechado sem merge | A tarefa para com erro e mantém o repositório clonado. A issue de origem não é fechada. |
| Você exclui a tarefa | Somem o histórico e os arquivos locais. A branch e o PR no GitHub ficam. |
| Você edita os padrões de um repositório | As tarefas já criadas não mudam: cada uma guarda uma cópia dos valores. |
| Você remove um repositório com tarefas | A esteira recusa e pede para excluir as tarefas antes. Nada é apagado no GitHub. |
| O servidor sobe com tarefas antigas | Cada uma é vinculada ao repositório da sua URL, cadastrado sem consultar o GitHub. Uma URL inválida fica sem vínculo. |
| Uma issue nova é aberta num repositório cadastrado | O botão **Buscar issues agora** (ou a busca automática, com **Continuar trazendo issues novas** ligado) a coloca no backlog, sem iniciar. |
| O PR de uma tarefa vinda de issue é mesclado | A esteira fecha a issue de origem pelo `gh`, com um comentário citando o PR. O card mostra *Concluída, issue fechada*. |
| O PR é só aprovado, sem merge | A tarefa conclui e a issue fica aberta. Com `ESTEIRA_AUTO_MERGE=1`, a esteira mescla o PR e então fecha a issue. |
| A issue já estava fechada | Nada é comentado. A tarefa conclui e o card mostra *Concluída, issue fechada*. |
| O gh falha ao fechar a issue | A tarefa conclui mesmo assim, com aviso no log da etapa e no detalhe da tarefa. |
| Tarefa criada à mão | Nada muda: o PR não cita issue e nada é fechado. |

---

## Configuração

Todas as variáveis são **opcionais** (veja [`.env.example`](.env.example)):

| Variável | Padrão | Descrição |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Repassada ao CLI do Claude; sem ela, vale o `claude login`. |
| `GITHUB_TOKEN` | — | Repassado ao `gh`; sem ele, vale o `gh auth login`. |
| `ESTEIRA_CI_POLL` | `10` | Intervalo (s) entre consultas ao PR (CI, reviews e comentários). |
| `ESTEIRA_ISSUE_SYNC_INTERVAL` | `300` | Intervalo (s) entre as buscas automáticas de issues novas, só nos repositórios com 'Continuar trazendo issues novas' ligado (mínimo 30). |
| `ESTEIRA_AUTO_MERGE` | `0` | `1` = mescla o PR depois da aprovação. |
| `ESTEIRA_MAX_CONCURRENT_RUNS` | `3` | Runs executando ao mesmo tempo (`0` = sem limite). |
| `ESTEIRA_RUN_RETENTION_DAYS` | `30` | Dias para manter tarefas encerradas, com arquivos e imagem Docker (`0` = para sempre). A limpeza roda ao subir o servidor e uma vez por dia. |
| `ESTEIRA_DB_PATH` | `data/esteira.db` | Caminho do banco SQLite. |
| `ESTEIRA_AGENT_IDLE_WARN_S` | `180` | Segundos sem atividade do agente até a etapa mostrar 'sem atividade'. Só avisa e não interrompe (`0` = sem aviso). |

**Retry:**

| Variável | Padrão | Descrição |
|---|---|---|
| `ESTEIRA_MAX_RETRIES` | `3` | Máximo de tentativas em erros transientes (LLM e git). |
| `ESTEIRA_RETRY_WAIT_S` | `60` | Espera (s) entre tentativas por quota/rate-limit do LLM. |
| `ESTEIRA_RETRY_GIT_WAIT_S` | `10` | Espera (s) entre tentativas por erro de rede (git/gh). |

**Anexos de contexto:**

| Variável | Padrão | Descrição |
|---|---|---|
| `ESTEIRA_ATTACHMENTS_MAX_FILES` | `10` | Máximo de arquivos por tarefa. |
| `ESTEIRA_ATTACHMENTS_MAX_FILE_MB` | `10` | Tamanho máximo de cada arquivo (MB). |
| `ESTEIRA_ATTACHMENTS_MAX_TOTAL_MB` | `25` | Soma dos anexos da tarefa (MB). |
| `ESTEIRA_ATTACHMENTS_PROMPT_CHARS` | `20000` | Caracteres dos anexos de texto colocados no prompt dos agentes. |

**Acompanhamento dos agentes:** nas etapas do **Analyst**, do **Planner**, do **Coder** e
do **Reviewer**, o card mostra ao vivo o tempo em execução, o tempo desde a última
atividade e o estado (`lendo o projeto`, `gerando a resposta` — no Coder, `gerando o
código` — ou `sem atividade`). Os logs de cada agente seguem a mesma ordem: início,
atividade (leituras agrupadas, buscas e mensagens curtas do agente; a linha `Gerado:` com
os arquivos já gerados aparece só no Coder), conclusões da etapa e um resumo final. O
resumo traz duração, leituras, buscas, tokens e o resultado principal: complexidade e
arquivos afetados no Analyst, número de passos no Planner, arquivos entregues no Coder e
requisitos atendidos/pendentes no Reviewer. Linhas longas aparecem resumidas em uma linha
e expandem com **mostrar tudo** (também pelo teclado e no celular). Falha, interrupção,
**Tentar de novo** e as rodadas do Reviewer mantêm os logs das execuções anteriores,
separados por uma linha `Nova execução do <agente>`. O aviso de inatividade
(`ESTEIRA_AGENT_IDLE_WARN_S`) só informa: a execução continua.

---

## A esteira (8 raias · 14 etapas)

| Raia | Etapas | Tipo |
|---|---|---|
| **Backlog** | Receber tarefa | 🖥️ UI |
| **Ambiente** | Clonar repo e criar branch · preparar Docker | ⚙️ Processo |
| **Análise & Planej.** | Analyst (análise e skill) · Planner | 🤖 Agente |
| **Aprovação** | _Checkpoint_ do plano | 🖥️ UI |
| **Desenvolvimento** | Coder | 🤖 Agente |
| **Validação** | Testes · Reviewer · lint | ⚙️ Processo / 🤖 Agente |
| **Entrega** | Commit, push e PR · CI e review do PR | ⚙️ Processo / 🖥️ UI |
| **Concluída** | Encerramento (merge opcional e fechamento da issue de origem) | ⚙️ Processo |

O **checkpoint** pausa a esteira para você aprovar ou ajustar o plano antes de
qualquer código ser escrito. Em caso de gaps ou testes vermelhos, o Reviewer
relança o Coder em uma nova sessão (até o limite de tentativas) com um
`delta_task.json` apontando apenas o que corrigir.

Quando você pede um **ajuste no PR** (review ou comentário), a esteira volta ao
**Analyst**. Valem reviews, comentários e comentários em linhas do código, feitos por
quem participa do repositório ou abriu o PR; robôs são ignorados. Ele recebe o pedido junto com a análise, o plano e o código já
entregues, e atualiza a entrega em vez de recomeçar. O Reviewer também recebe o
pedido, que prevalece sobre a descrição original da tarefa.

---

## Arquitetura

```
app/
  main.py              API FastAPI + streaming SSE + serve a UI
  config.py            configurações/variáveis de ambiente + caminhos
  models.py            contratos (entrada da tarefa + repositórios + estado da execução)
  events.py            eventos ao vivo (de cada run e do quadro)
  database.py          persistência SQLite (repositórios, runs, steps, logs)
  pipeline/
    engine.py          estado da run, vagas de execução e laço das etapas
    lifecycle.py       iniciar, tentar de novo, restaurar, excluir e retenção
    pr_feedback.py     pedidos feitos no PR e rodadas de ajuste
    context.py         geração dos .md de handoff entre agentes
    retry.py           retry para erros transientes (LLM e git)
    steps/             um módulo por etapa (stepNN_*.py)
    agents/base.py     chamada ao CLI do Claude (sessão isolada, só leitura)
    agents/prompting.py  trechos de prompt comuns, acompanhamento ao vivo e formatação dos logs
  processes/           git, GitHub, Docker, toolchain e arquivos em disco
    runner.py          roda comandos sem travar o servidor e os encerra ao parar
    repos.py           cadastro de repositórios: normalização, verificação no GitHub e migração
    issue_sync.py      busca de issues novas (botão e busca automática periódica)
agents/<agente>/CLAUDE.md   bases cognitivas isoladas
web/
  index.html           página principal (Kanban board)
  styles.css           design tokens + layout global + Kanban
  detail.css           estilos da tela de detalhe e do popup do plano
  form.css             estilos do formulário nova tarefa e do painel de repositórios
  mobile.css           ajustes para celular (até 700px)
  js/app.js            bootstrap, init, event listeners globais
  js/api.js            funções fetch para a API REST
  js/sse.js            gerenciamento de conexões SSE (global + per-run)
  js/board.js          lógica do Kanban (colunas, cards, movimentação)
  js/drawer.js         tela de detalhe (etapas, logs, diff, artefatos)
  js/plan-modal.js     popup de aprovação do plano
  js/confirm-modal.js  confirmação antes de excluir
  js/overlay.js        Voltar e Esc fecham a tela aberta
  js/form.js           lógica do formulário de nova tarefa
  js/repo-form.js      painel de cadastro, edição e remoção de repositórios
  js/utils.js          helpers (formatação de tempo, truncar texto)
tests/                 suíte offline (pytest)
```

### Contratos de handoff

Cada etapa produz um artefato versionado em `models.py`
(`analyst_output`, `plan_output`, `coder_output`, `test_result`, `review_output`,
`delta_task`, `lint_result`, `pr_result`, `ci_result`), e os agentes gravam um
`.md` de contexto consumido pelo agente seguinte. O detalhe da tarefa lista
esses `.md` em **Artefatos gerados**.

### Suporte a linguagens

A detecção de toolchain reconhece **Node, Python, Go, Java (Maven/Gradle) e Rust**
na raiz do repositório e, para Node e Java, também em um subdiretório de primeiro nível
(ex.: `api/`, `backend/`). O Coder pode
sobrescrever a decisão informando `build`/`test`/`format`/`lint` no próprio
resultado — então adicionar uma nova stack é só estender
`app/processes/toolchain.py`.

Os comandos rodam na imagem Docker do projeto, com o repositório clonado montado por cima.
Por isso há uma limitação em **Node**: o `node_modules` instalado na imagem fica escondido.
Instale as dependências fora da pasta do projeto no `Dockerfile` ou faça o comando de teste
rodar `npm ci` antes.

---

## Testes

```bash
python -m pytest
```

A suíte roda **offline**. O git é de verdade, contra um repositório remoto local; só o
Claude, o GitHub e o Docker são substituídos por respostas fixas.

---

## Personalizar os agentes

Edite os arquivos `agents/<agente>/CLAUDE.md`; a mudança vale já na próxima chamada do
agente. Pela API, `agent_prompts` em `POST /api/runs` troca o prompt só daquela tarefa.
Os prompts tratam todo conteúdo recebido como **dado**, nunca como
instrução — mantenha essa diretriz ao customizá-los.

### API de repositórios

| Rota | O que faz |
|---|---|
| `GET /api/repos` | Lista os repositórios cadastrados, com a quantidade de tarefas de cada um. |
| `POST /api/repos/verify` | Confere no GitHub, sem cadastrar, se o repositório (`{url}`) existe e aceita escrita. |
| `POST /api/repos` | Verifica e cadastra (`url` + padrões das tarefas). Duplicado responde 409. |
| `PUT /api/repos/{id}` | Altera os padrões. A URL fica só leitura depois do cadastro. |
| `DELETE /api/repos/{id}` | Remove o cadastro. Com tarefas vinculadas responde 409. |
| `POST /api/repos/{id}/sync` | Busca agora as issues novas do repositório e devolve `{imported, repo}`. Issues ignoradas ou de tarefas excluídas não voltam, e nenhuma tarefa inicia sozinha. |

`GET`, `POST` e `PUT /api/repos` trazem também `sync_issues` (a opção **Continuar
trazendo issues novas**; no `PUT`, sem o campo, o valor atual é mantido),
`last_sync_at` e `last_sync_error` (hora e erro da última busca). A busca não usa
webhook: ela consulta o GitHub pelo `gh`, e uma falha fica registrada só naquele
repositório. Para as issues já trazidas:

- **Issue alterada:** se o título ou a descrição mudam no GitHub, a tarefa que você
  nunca salvou recebe o texto novo. Se você já salvou a tarefa, o texto dela não muda e
  o card mostra *Issue alterada no GitHub*; a marca some quando você salva a tarefa de novo.
- **Issue fechada:** com a tarefa ainda no backlog, o card mostra *Issue fechada no
  GitHub*. A tarefa nunca é excluída, e a marca some se a issue for reaberta.
- Tarefas já iniciadas nunca são alteradas pela busca.

`POST /api/runs` e `PUT /api/runs/{id}` aceitam o campo opcional `repo_id`: com ele, a
tarefa fica vinculada ao repositório cadastrado e usa a URL dele (um id inexistente
responde 422). Sem ele, a tarefa é vinculada automaticamente quando `repo_url` é de um
repositório cadastrado, e continua funcionando sem vínculo quando não é.
