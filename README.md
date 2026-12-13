# Esteira Agêntica Local

Ferramenta local que automatiza um fluxo de desenvolvimento como uma **esteira de
agentes**: recebe uma tarefa, passa por 4 agentes LLM isolados (Analyst →
Planner → Coder → Reviewer) com _handoff_ via JSON, intercala passos
determinísticos (criar branch, rodar testes, lint, push + PR) e acompanha tudo
em uma **tela de acompanhamento** em tempo real.

> Cada agente roda em sessão isolada, com sua própria base cognitiva
> (`agents/<agente>/CLAUDE.md`) e recebe apenas o JSON da etapa anterior.

## Stack

- **Backend:** Python + [FastAPI](https://fastapi.tiangolo.com/) com streaming de
  eventos via **SSE** (padrão dominante em projetos de pipeline multi-agente com
  dashboard em tempo real).
- **Agentes:** SDK oficial da Anthropic (`anthropic`). Sem `ANTHROPIC_API_KEY` a
  esteira roda em **modo simulado** (saídas determinísticas, sem gastar tokens).
- **Frontend:** a tela de acompanhamento em HTML/CSS/JS (mockup aprovado),
  conectada ao backend ao vivo.
- **Processos diretos:** `git`, `gh`, detecção de toolchain (`npm`/`pytest`/`go`…)
  e linters, via `subprocess`.

## Como rodar

```bash
python3 -m venv .venv --without-pip
curl -sSL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
.venv/bin/pip install -r requirements.txt

cp .env.example .env     # opcional: preencha ANTHROPIC_API_KEY / GITHUB_TOKEN
.venv/bin/uvicorn app.main:app --port 8000
```

Abra <http://localhost:8000>.

## Esteira (11 etapas)

| # | Etapa | Tipo | Branch |
|---|-------|------|--------|
| ① | Receber tarefa | 🖥️ UI | `task-01-receber-tarefa` |
| ②③ | Analyst (análise + base cognitiva) | 🤖 Agente | `task-02-analyst` |
| ④ | Planner | 🤖 Agente | `task-03-planner` |
| ⑤ | Checkpoint (aprovação do plano) | 🖥️ UI | `task-04-checkpoint` |
| ⑥ | Criar feature branch | ⚙️ Processo | `task-05-criar-branch` |
| ⑦ | Coder (código + testes) | 🤖 Agente | `task-06-coder` |
| ⑧ | Rodar testes + compilar | ⚙️ Processo | `task-07-rodar-testes` |
| ⑨ | Reviewer (completude + retry) | 🤖 Agente | `task-08-reviewer` |
| ⑩ | Lint + format | ⚙️ Processo | `task-09-lint` |
| ⑪ | Push + criar Pull Request | ⚙️ Processo | `task-10-push-pr` |
| — | Monitorar CI + logs | 🖥️ UI | `task-11-ci-monitor` |

As especificações completas estão em [`tasks/`](tasks/) e os mockups originais em
[`docs/`](docs/).

## Arquitetura

```
app/
  main.py              API FastAPI + SSE + serve a UI
  config.py            settings/env + caminhos
  models.py            contratos (task_input + estado de execução)
  events.py            barramento pub/sub por execução
  pipeline/
    engine.py          estado do run, registro de etapas, laço de execução
    steps/             um módulo por etapa (stepNN_*.py)
    agents/            wrapper do SDK Anthropic (sessões isoladas)
  processes/           git, toolchain, lint, github (subprocess)
agents/<agente>/CLAUDE.md   bases cognitivas isoladas
web/                   tela de acompanhamento (HTML/CSS/JS)
```

Cada `task-NN` é uma branch cumulativa (parte da anterior) para revisão isolada.
Nada é commitado em `main`.
