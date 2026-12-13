# Task-03: Planner

## Etapa na esteira
④ PLANEJAMENTO

## Tipo
🤖 Agente LLM — Agent 2: Planner  
Sessão isolada. Recebe apenas `analyst_output.json` + system prompt próprio.

## O que faz
Recebe o output do Analyst e, com base na sua base cognitiva isolada
(`agents/planner/CLAUDE.md`), elabora um plano de implementação passo a passo.

O plano deve responder: **o que fazer, onde mexer, como e por quê** — formatado
de forma que o Coder consiga executar sem ambiguidade.

Também gera o `branch_name` seguindo a convenção do projeto e um rascunho de
`pr_description` para o Pull Request final.

A sessão termina após a produção do JSON.

## Entrada
`analyst_output.json` (produzido pela task-02)

## Saída
`plan_output.json`
```json
{
  "task_id":        "string",
  "branch_name":    "string (ex: feat/jwt-auth-api-users)",
  "steps": [
    {
      "order":  "int",
      "action": "string (descrição clara da ação)",
      "file":   "string (path relativo)",
      "why":    "string (justificativa)"
    }
  ],
  "pr_description": "string (markdown)",
  "approved_by":    "string (vazio até o checkpoint)",
  "cognitive_base": "string (path: agents/planner/CLAUDE.md)",
  "task_ref":       "string"
}
```

## Pré-condição
- task-02 concluída — `analyst_output.json` disponível
- `agents/planner/CLAUDE.md` existente no repositório

## Atualização obrigatória — Tela de Acompanhamento

### Step s4 — ④ Planejamento
1. Status: `pending` → `running`
2. Log aparece linha a linha:
   - `INFO  Gerando plano de implementação...`
   - Para cada passo do plano: `INFO  N. [action] → [file]`
   - `OK    Plano finalizado — N passos — aguardando aprovação`
3. Status: `running` → `done`
4. Stats bar: **4 Concluídos**, **0 Em execução**, **7 Aguardando**
5. Step s5 (Checkpoint) muda automaticamente para `running` ao final desta etapa
