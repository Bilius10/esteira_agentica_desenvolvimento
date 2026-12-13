# Task-10: Push + Criar Pull Request

## Etapa na esteira
⑪ PUSH + CRIAR PULL REQUEST

## Tipo
⚙️ Processo direto — sem LLM  
Execução sequencial de CLI: `git add`, `git commit`, `git push`, `gh pr create`

## O que faz
Comita as mudanças na branch, faz push para o repositório remoto e abre o
Pull Request no GitHub com a descrição gerada pelo Reviewer.

Nenhum agente LLM é invocado — a `pr_description` vem de `review_output.json`
e é passada diretamente para o `gh pr create`.

Passos internos:
1. `git add` nos arquivos de `coder_output.json.files_changed`
2. `git commit -m "[mensagem gerada a partir do título da tarefa]"`
3. `git push origin [branch_name]`
4. `gh pr create --title "..." --body "[pr_description]" --base [base_branch]`

## Entrada
- `review_output.json` — campo `pr_description`
- `coder_output.json` — campo `files_changed`
- `plan_output.json` — campos `branch_name` e `task_id`
- `task_input.json` — campos `repo_url` e `base_branch`

## Saída
`pr_result.json`
```json
{
  "task_id":     "string",
  "pr_url":      "string",
  "pr_number":   "int",
  "branch_name": "string",
  "commit_sha":  "string"
}
```

## Pré-condição
- task-09 concluída (ou pulada/skipped)
- Credenciais GitHub configuradas (`gh auth login` ou `GITHUB_TOKEN`)
- Repositório remoto acessível

## Atualização obrigatória — Tela de Acompanhamento

### Step s11 — ⑪ Push + criar Pull Request
1. Status: `pending` → `running`
2. Log linha a linha:
   - `INFO  $ git add [arquivos]`
   - `INFO  $ git commit -m "[mensagem]"`
   - `INFO  $ git push origin [branch_name]`
   - `INFO  $ gh pr create --title "[título]" ...`
   - `OK    PR criado: [pr_url]`
3. Status: `running` → `done`
4. Stats bar: **11 Concluídos**, **0 Em execução**, **0 Aguardando**
5. **Tab CI / GitHub** atualiza automaticamente:
   - Branch name exibido no header do painel CI
   - Link "Ver no GitHub ↗" com `pr_url` ativo
   - Jobs de CI inicializados em estado `wait` (cinza): `build`, `test`, `lint`
6. Pipeline exibe banner: "PR aberto — aguardando CI..."
