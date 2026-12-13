# Tasks — Esteira Agêntica

Cada arquivo descreve uma etapa do pipeline. Toda tarefa inclui uma seção
**"Atualização obrigatória — Tela de Acompanhamento"** com o que a UI deve
refletir ao longo da execução.

| Arquivo                        | Etapa                         | Tipo          |
|-------------------------------|-------------------------------|---------------|
| task-01-receber-tarefa.md     | ① Receber Tarefa              | 🖥️ UI         |
| task-02-analyst.md            | ②③ Analyst (Agent 1)         | 🤖 Agente LLM |
| task-03-planner.md            | ④ Planner (Agent 2)           | 🤖 Agente LLM |
| task-04-checkpoint.md         | ⑤ Checkpoint — Aprovação     | 🖥️ UI         |
| task-05-criar-branch.md       | ⑥ Criar Feature Branch        | ⚙️ Processo   |
| task-06-coder.md              | ⑦ Coder (Agent 3)             | 🤖 Agente LLM |
| task-07-rodar-testes.md       | ⑧ Rodar Testes + Compilar     | ⚙️ Processo   |
| task-08-reviewer.md           | ⑨ Reviewer (Agent 4)          | 🤖 Agente LLM |
| task-09-lint.md               | ⑩ Lint + Format               | ⚙️ Processo   |
| task-10-push-pr.md            | ⑪ Push + Criar PR             | ⚙️ Processo   |
| task-11-ci-monitor.md         | CI Monitor + Desfecho         | 🖥️ UI         |

## JSONs de handoff

```
task_input.json       — saída da task-01, entrada da task-02
analyst_output.json   — saída da task-02, entrada da task-03
plan_output.json      — saída da task-03, entrada da task-04/05/06
coder_output.json     — saída da task-06, entrada da task-07/08
test_result.json      — saída da task-07, entrada da task-08
review_output.json    — saída da task-08 (sucesso), entrada da task-09
delta_task.json       — saída da task-08 (retry), entrada da task-06
lint_result.json      — saída da task-09, entrada da task-10
pr_result.json        — saída da task-10, entrada da task-11
ci_result.json        — saída da task-11 (estado final)
```
