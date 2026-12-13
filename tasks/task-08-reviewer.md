# Task-08: Reviewer

## Etapa na esteira
⑨ ANALISAR COMPLETUDE

## Tipo
🤖 Agente LLM — Agent 4: Reviewer  
Sessão isolada. Nunca é o mesmo agente que codou.

## O que faz
Compara a tarefa original contra o que foi entregue + resultado dos testes.
Decide se a entrega está **completa** ou se há **gaps** que exigem retry.

Regras obrigatórias desta sessão:
- Confrontar **cada requisito** da tarefa original contra o código entregue
- Nunca ignorar falhas de teste (mesmo que `test_result.status = fail`)
- Máximo de 3 tentativas no total — na 3ª falha, escalar para o usuário
- **Nunca** sugerir editar o próprio código: apenas identificar gaps e relançar

Decisão possível:
- **Completo** → produz `review_output.json` com `complete: true`
- **Com gaps** → produz `delta_task.json` e relança task-06 (sessão nova)
- **3 falhas** → escalada para o usuário via tela de erro

## Entrada
Três JSONs concatenados no contexto:
1. `analyst_output.json` — escopo e requisitos originais
2. `coder_output.json` — o que foi entregue
3. `test_result.json` — resultado dos testes

## Saída

### Se completo
`review_output.json`
```json
{
  "task_id":        "string",
  "complete":       true,
  "attempt":        "int",
  "gaps":           "[] (vazio)",
  "pr_description": "string (refinado do coder_output)",
  "verified_files": "string[]",
  "task_ref":       "string"
}
```

### Se gaps (retry)
`delta_task.json`
```json
{
  "task_id":           "string",
  "attempt":           "int (incrementado)",
  "gaps":              "string[] (descrição clara de cada gap)",
  "files_to_revisit":  "string[]",
  "original_plan_ref": "string (path do plan_output.json)",
  "task_ref":          "string"
}
```

## Pré-condição
- task-07 concluída — `test_result.json` disponível
- `agents/reviewer/CLAUDE.md` existente no repositório
- Número de tentativas < 3

## Atualização obrigatória — Tela de Acompanhamento

### Step s9 — ⑨ Analisar completude
1. Status: `pending` → `running`
2. Log linha a linha:
   - `INFO  Comparando requisitos da tarefa vs. entregue...`
   - Para cada requisito: `INFO  ✓ [requisito]` ou `WARN  ✗ [requisito não atendido]`
   - `OK    Completude: [N]% — [status]`

### Se completo
3. Status: `running` → `done`
4. Stats bar: **9 Concluídos**, **0 Em execução**, **2 Aguardando**

### Se gaps detectados (retry)
3. Status: `running` → `error` com badge "RETRY #N"
4. Log adicional:
   - `WARN  Gap detectado: [descrição]` (uma linha por gap)
   - `INFO  Relançando Agent 3 com delta_task.json (sessão nova)`
5. **Banner de retry** exibido no step s9 body:
   - Título: "Tentativa N de 3 — gaps identificados"
   - Lista dos gaps com destaque em amarelo
   - Indicador visual de volta ao step s7 (seta tracejada)
6. Steps s7 e s8 retornam ao estado `pending` para nova rodada

### Se 3ª tentativa falhou
3. Status: `running` → `error` (borda vermelha permanente)
4. Top bar: status pill → **Erro**
5. **Painel de escalada** exibido:
   - Título: "❌ Máximo de tentativas atingido"
   - Lista de todos os gaps não resolvidos
   - Botão: "Ver diff parcial" + botão "Encerrar e exportar logs"
