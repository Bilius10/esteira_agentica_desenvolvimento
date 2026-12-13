# Task-09: Lint + Format

## Etapa na esteira
⑩ LINT + FORMAT (best-effort)

## Tipo
⚙️ Processo direto — sem LLM  
Detecção automática de toolchain + execução de CLI.

## O que faz
Detecta o formatador e linter do projeto e aplica sobre os arquivos modificados
pelo Coder. Execução **best-effort**: se o toolchain não for reconhecido, a
etapa é pulada sem bloquear o pipeline.

Ordem de execução:
1. Detectar toolchain (Prettier, ESLint, Black, Ruff, gofmt, etc.)
2. Formatar (`--write`)
3. Lint (`--fix` onde disponível)

Nunca falha o pipeline — apenas registra avisos se houver erros de lint
não-auto-corrigíveis.

## Entrada
`coder_output.json` — campo `files_changed`

## Saída
`lint_result.json`
```json
{
  "task_id":          "string",
  "toolchain":        "string | null (nome detectado ou null se não encontrado)",
  "skipped":          "bool",
  "files_formatted":  "string[]",
  "warnings":         "string[] (erros não auto-corrigíveis)",
  "errors":           "string[] (apenas se lint bloqueante configurado)"
}
```

## Pré-condição
- task-08 concluída com `complete: true` em `review_output.json`
- Toggle "Lint automático" ativo na sidebar (caso contrário, pular)

## Atualização obrigatória — Tela de Acompanhamento

### Step s10 — ⑩ Lint + format (best-effort)
1. Status: `pending` → `running`
2. Log linha a linha:
   - `INFO  Detectando toolchain...`
   - Se encontrado: `INFO  Toolchain encontrado: [nome]`
   - `INFO  $ [comando de format] [arquivo]`
   - `INFO  $ [comando de lint] [arquivo]`
   - `OK    N arquivos formatados, N avisos`
3. Status: `running` → `done` (mesmo com warnings)
4. Se toolchain não encontrado:
   - `WARN  Toolchain não reconhecido — etapa pulada`
   - Status: `running` → `skipped` (badge tracejado)
5. Stats bar: **10 Concluídos**, **0 Em execução**, **1 Aguardando**

### Se toggle "Lint automático" desativado
1. Step s10: `pending` → `skipped` (sem log, sem execução)
