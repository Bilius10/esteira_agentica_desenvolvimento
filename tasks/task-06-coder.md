# Task-06: Coder

## Etapa na esteira
⑦ CODAR + ESCREVER TESTES UNITÁRIOS

## Tipo
🤖 Agente LLM — Agent 3: Coder  
Sessão isolada. Recebe apenas `plan_output.json` + system prompt próprio.  
Na invocação de retry recebe `delta_task.json` em vez do plano original.

## O que faz
Recebe o plano e, com base em `agents/coder/CLAUDE.md`, implementa as
mudanças de código e escreve os testes unitários correspondentes.

Regras obrigatórias desta sessão:
- Seguir **exatamente** os passos do plano, sem desvios
- Escrever testes junto ao código (nunca depois)
- Nunca modificar arquivos fora do escopo dos `steps[]`
- Respeitar as convenções de código definidas em `agents/coder/CLAUDE.md`

Em caso de retry, recebe `delta_task.json` com apenas os gaps a corrigir —
o contexto anterior é zerado (sessão nova).

## Entrada
**Primeira execução:** `plan_output.json`  
**Retry (attempt > 1):** `delta_task.json` (produzido pelo Reviewer)

## Saída
`coder_output.json`
```json
{
  "task_id":        "string",
  "files_changed":  "string[] (paths relativos)",
  "tests_written":  "string[] (paths dos arquivos de teste)",
  "pr_description": "string (markdown, atualizado do plano)",
  "attempt":        "int (1 na primeira execução, incrementa no retry)",
  "test_result":    "pending (preenchido pela task-07)",
  "cognitive_base": "string (path: agents/coder/CLAUDE.md)",
  "task_ref":       "string"
}
```

## Pré-condição
- task-05 concluída — branch criada
- `agents/coder/CLAUDE.md` existente no repositório
- Na retry: `delta_task.json` disponível (produzido pela task-08)

## Atualização obrigatória — Tela de Acompanhamento

### Step s7 — ⑦ Codar + testes unitários
1. Status: `pending` → `running` (etapa mais longa; exibir tempo decorrido)
2. Log aparece linha a linha conforme arquivos são criados/modificados:
   - `INFO  Criando [arquivo]...`
   - `INFO  Modificando [arquivo]...`
   - `INFO  Escrevendo testes em [arquivo_test]...`
   - `OK    N arquivos modificados, N linhas adicionadas`
3. **Tab Diff** (aba da tela):
   - Passa de "Diff disponível após a etapa de codificação" para exibir
     o diff real dos arquivos alterados (formato unidiff colorido)
   - Atualiza em tempo real conforme cada arquivo é commitado pelo agente
4. Status: `running` → `done`
5. Stats bar: **7 Concluídos**, **0 Em execução**, **4 Aguardando**

### Em caso de retry (attempt > 1)
1. Step s7 retorna ao estado `running` com badge "attempt N" visível
2. Log reinicia (sessão nova) mostrando: `INFO  Retry #N — recebendo delta_task.json`
3. Gaps a corrigir listados no log antes da execução:
   - `WARN  Gap detectado: [descrição do gap]`
4. Tab Diff atualiza com as novas mudanças adicionadas ao diff anterior
