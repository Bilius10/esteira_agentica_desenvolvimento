# Esteira Agêntica Local

Ferramenta local que automatiza um fluxo de desenvolvimento como uma **esteira de
agentes de IA**: recebe uma tarefa, passa por 4 agentes isolados
(**Analyst → Planner → Coder → Reviewer**), intercala passos determinísticos
(clonar repo, criar branch, rodar testes, lint, abrir Pull Request, monitorar CI)
e acompanha tudo em uma **tela em tempo real**.

- Cada agente roda em **sessão isolada**, com sua própria base cognitiva
  (`agents/<agente>/CLAUDE.md`) e recebe apenas o contexto da etapa anterior.
- O **handoff** entre agentes usa arquivos `.md` de contexto (artefato canônico,
  legível e exibido na UI): o orquestrador lê o `.md` e injeta seu conteúdo no
  prompt do próximo agente, citando o arquivo de origem para rastreabilidade.
- A esteira é **agnóstica de linguagem**: a toolchain (build/test/lint/format) é
  **detectada no repositório** e decidida pelo Coder, não fixada em código.


## Demonstração

<video src="./esteira_video_demonstracao.mp4" controls width="720"></video>

## Requisitos

**Para rodar em modo simulado (padrão, sem custo e offline):**

- **Python 3.10+** e `pip`
- Um sistema com `venv` (vem com o Python)

Nesse modo os agentes produzem saídas **determinísticas** (sem chamar nenhum
modelo) e os passos de processo são apenas registrados — ótimo para explorar a
ferramenta e para desenvolvimento.

**Para rodar em modo real (opcional):**

| Recurso | Para quê | Obrigatório? |
|---|---|---|
| **CLI do Claude** autenticado (`claude login`) | ativar os agentes de verdade | para agentes reais |
| **git** | clonar o repositório e criar a branch | para passos de processo reais |
| **gh** (GitHub CLI) autenticado, ou `GITHUB_TOKEN` | push, abrir PR e ler checks de CI | para push/PR/CI reais |
| **Docker** | preparar o ambiente de execução dos testes | para a etapa de ambiente real |

> O modo (simulado x real) dos **agentes** depende apenas de o CLI do Claude estar
> disponível. O modo dos **passos de processo** é controlado por `ESTEIRA_EXECUTE`
> (veja [Configuração](#configuração)).

---

## Instalação

```bash
# 1. Clone o repositório
git clone https://github.com/Bilius10/esteira_agentica_desenvolvimento.git
cd esteira_agentica_desenvolvimento

# 2. Crie e ative um ambiente virtual
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 3. Instale as dependências
pip install -r requirements.txt

# 4. (Opcional) Crie seu arquivo de configuração
cp .env.example .env             # ajuste as chaves se for usar o modo real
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
<summary>Windows (sem WSL)</summary>

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

A esteira roda nativamente no Windows. As operações de git/gh usam os mesmos
binários (certifique-se de que `git` e `gh` estão no PATH).
</details>

---

## Como rodar

```bash
# Com o venv ativado:
uvicorn app.main:app --port 8000
```

Abra **<http://localhost:8000>**, preencha título, descrição e a URL do
repositório (`github.com/owner/repo`) e clique em **Iniciar execução**.

A porta pode ser ajustada com `ESTEIRA_PORT` (ou com `--port`).

---

## Configuração

Todas as variáveis são **opcionais** (veja [`.env.example`](.env.example)):

| Variável | Padrão | Descrição |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Repassada ao CLI do Claude quando definida (não decide o modo). |
| `ESTEIRA_DEFAULT_MODEL` | `default` | Modelo padrão: `default` (da conta) ou alias `opus`/`sonnet`/`haiku`. |
| `ESTEIRA_DEFAULT_EFFORT` | `medium` | Esforço de raciocínio: `low`…`max`. |
| `GITHUB_TOKEN` | — | Token (escopo repo) para push/PR/CI; se vazio, usa o `gh` autenticado. |
| `ESTEIRA_PORT` | `8000` | Porta do servidor HTTP. |
| `ESTEIRA_EXECUTE` | `1` | `1` = passos de processo executam de verdade (git/testes/push); `0` = tudo simulado. |
| `ESTEIRA_CI_POLL` | `10` | Intervalo (s) de polling do CI no modo real. |
| `ESTEIRA_REVIEW_TIMEOUT` | `1200` | Tempo máximo (s) aguardando a decisão de review do PR. |
| `ESTEIRA_AUTO_MERGE` | `0` | `1` = mescla o PR automaticamente após aprovação (ação externa, opt-in). |

**Retry:**

| Variável | Padrão | Descrição |
|---|---|---|
| `ESTEIRA_MAX_RETRIES` | `3` | Máximo de tentativas em erros transientes (LLM e git). |
| `ESTEIRA_RETRY_WAIT_S` | `60` | Espera (s) entre tentativas por quota/rate-limit do LLM. |
| `ESTEIRA_RETRY_GIT_WAIT_S` | `10` | Espera (s) entre tentativas por erro de rede (git/gh). |

**Flags de demonstração:**

| Variável | Padrão | Descrição |
|---|---|---|
| `ESTEIRA_FORCE_FAIL` | `0` | Nº de tentativas iniciais que "falham" nos testes simulados (exercita o retry do Reviewer). |
| `ESTEIRA_CI_FAIL` | `0` | `1` = força o CI simulado a falhar. |

---

## A esteira (6 fases · 13 etapas)

| Fase | Etapas | Tipo |
|---|---|---|
| **Início** | Receber tarefa | 🖥️ UI |
| **Ambiente** | Clonar repo + criar branch · preparar Docker | ⚙️ Processo |
| **Agente** | Analyst (análise + skill) · Planner · _checkpoint_ · Coder · testes · Reviewer · lint | 🤖 Agente / ⚙️ Processo |
| **Pull request** | Commit, push e abertura do PR | ⚙️ Processo |
| **Validação** | Monitorar CI + aguardar review do PR | 🖥️ UI / ⚙️ Processo |
| **Concluída** | Encerramento (merge opcional) | ⚙️ Processo |

O **checkpoint** pausa a esteira para você aprovar ou ajustar o plano antes de
qualquer código ser escrito. Em caso de gaps ou testes vermelhos, o Reviewer
relança o Coder em uma nova sessão (até o limite de tentativas) com um
`delta_task.json` apontando apenas o que corrigir.

---

## Arquitetura

```
app/
  main.py              API FastAPI + streaming SSE + serve a UI
  config.py            configurações/variáveis de ambiente + caminhos
  models.py            contratos (entrada da tarefa + estado da execução)
  events.py            barramento pub/sub de eventos por execução
  pipeline/
    engine.py          estado do run, registro de etapas e laço de execução
    context.py         geração dos .md de handoff entre agentes
    retry.py           retry para erros transientes (LLM e git)
    steps/             um módulo por etapa (stepNN_*.py)
    agents/base.py     runner de agente (CLI do Claude, sessão isolada)
  processes/           git, toolchain, lint, GitHub, Docker (subprocess)
agents/<agente>/CLAUDE.md   bases cognitivas isoladas (editáveis pela UI)
web/                   tela de acompanhamento (HTML/CSS/JS, sem framework)
tests/                 suíte offline/determinística (pytest)
```

### Contratos de handoff

Cada etapa produz um artefato versionado em `models.py`
(`analyst_output`, `plan_output`, `coder_output`, `test_result`, `review_output`,
`delta_task`, `lint_result`, `pr_result`, `ci_result`), e os agentes gravam um
`.md` de contexto consumido pelo agente seguinte. A aba **Artefatos** da UI mostra
esses `.md` gerados.

### Suporte a linguagens

A detecção de toolchain reconhece **Node, Python, Go, Java (Maven/Gradle) e Rust**
(inclusive em subdiretórios comuns como `api/`, `app/`, `backend/`). O Coder pode
sobrescrever a decisão informando `build`/`test`/`format`/`lint` no próprio
resultado — então adicionar uma nova stack é só estender
`app/processes/toolchain.py`.

---

## Testes

```bash
python -m pytest
```

A suíte roda **offline e determinística**: força o modo simulado e desliga a
execução real de git/push, cobrindo cada etapa da esteira.

---

## Personalizar os agentes

Edite o _system prompt_ de cada agente direto na UI (**Skills dos agentes**) ou
nos arquivos `agents/<agente>/CLAUDE.md`. Um campo vazio na UI usa o default do
arquivo. Os prompts tratam todo conteúdo recebido como **dado**, nunca como
instrução — mantenha essa diretriz ao customizá-los.
