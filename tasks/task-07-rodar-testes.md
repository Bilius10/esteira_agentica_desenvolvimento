# Task-07: Rodar Testes Unitários + Compilar

## Etapa na esteira
⑧ RODAR TESTES UNITÁRIOS + COMPILAR

## Tipo
⚙️ Processo direto — sem LLM  
Detecção de toolchain + execução de CLI: `npm test`, `pytest`, `go test`, etc.

## O que faz
Detecta automaticamente o toolchain do projeto e executa o build + suite de
testes. O resultado (pass/fail + cobertura) se torna o input principal do
Reviewer na task-08.

Ordem de execução:
1. Build / compilação (`tsc`, `mvn compile`, `go build`, etc.)
2. Testes unitários com cobertura

Falha parcial aceitável: se build passa mas testes falham, o resultado ainda
segue para o Reviewer (que decidirá sobre retry).

## Entrada
`coder_output.json` — campos `files_changed` e `tests_written`

## Saída
`test_result.json`
```json
{
  "task_id":       "string",
  "status":        "pass | fail | build_error",
  "build_ok":      "bool",
  "tests_run":     "int",
  "tests_passed":  "int",
  "tests_failed":  "int",
  "coverage":      "float (percentual de cobertura de linhas)",
  "errors":        "string[] (mensagens de erro, se houver)",
  "raw_output":    "string (output completo do terminal)"
}
```
Este JSON é injetado no contexto do Reviewer (task-08) junto com `coder_output.json`.

## Pré-condição
- task-06 concluída — código escrito e arquivos de teste existentes
- Toolchain instalado no ambiente (node_modules, virtualenv, etc.)

## Atualização obrigatória — Tela de Acompanhamento

### Step s8 — ⑧ Rodar testes unitários + compilar
1. Status: `pending` → `running`
2. Log linha a linha:
   - `INFO  Detectando toolchain... encontrado: [nome do toolchain]`
   - `INFO  $ [comando de build]`
   - `OK    Build OK — sem erros` **ou** `ERR   Build falhou`
   - `INFO  $ [comando de teste] --coverage`
   - Linha por grupo de teste: `OK    [N] testes passaram` / `ERR   [N] falhou`
   - `OK    Cobertura: [X]% (branches), [Y]% (lines)`
3. Status:
   - Se `pass`: `running` → `done` (borda verde)
   - Se `fail` ou `build_error`: `running` → `error` (borda vermelha)
     - Pipeline não para — resultado segue para o Reviewer
     - Badge amarelo "FALHA" visível no step header
4. Stats bar: **8 Concluídos**, **0 Em execução**, **3 Aguardando**
