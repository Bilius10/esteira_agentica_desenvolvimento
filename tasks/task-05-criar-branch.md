# Task-05: Criar Feature Branch

## Etapa na esteira
⑥ CRIAR FEATURE BRANCH

## Tipo
⚙️ Processo direto — sem LLM  
Execução de CLI: `git checkout -b [branch_name]`

## O que faz
Lê o campo `branch_name` de `plan_output.json` e cria a branch no repositório
local clonado. Nenhum agente LLM é invocado — execução determinística de CLI.

Falha se:
- O repositório não foi clonado/configurado corretamente
- Já existe uma branch com o mesmo nome
- Sem permissão de escrita no repositório

## Entrada
`plan_output.json` — campo `branch_name`

## Saída
Sem JSON de saída. O resultado é registrado como variável de estado do pipeline:
```json
{
  "branch_name":   "string (confirmação da branch criada)",
  "branch_status": "created | already_exists | error",
  "error_msg":     "string | null"
}
```

## Pré-condição
- task-04 concluída (plano aprovado)
- Repositório clonado localmente com credenciais git configuradas

## Atualização obrigatória — Tela de Acompanhamento

### Step s6 — ⑥ Criar feature branch
1. Status: `pending` → `running`
2. Log linha a linha:
   - `INFO  $ git checkout -b [branch_name]`
   - `OK    Branch criada: [branch_name]`
3. Status: `running` → `done` (transição rápida, < 2s)
4. Stats bar: **6 Concluídos**, **0 Em execução**, **5 Aguardando**

### Em caso de erro
1. Status: `running` → `error` (borda vermelha)
2. Log: `ERR   [mensagem de erro do git]`
3. Top bar: status pill → **Erro**
4. Pipeline interrompe; usuário notificado para corrigir a configuração do repositório
