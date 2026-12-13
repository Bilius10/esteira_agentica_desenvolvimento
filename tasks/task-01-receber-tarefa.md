# Task-01: Receber Tarefa

## Etapa na esteira
① RECEBER TAREFA

## Tipo
🖥️ Feature de UI

## O que faz
Coleta todas as informações necessárias para iniciar a esteira. Valida os campos
obrigatórios e monta o objeto de entrada que será repassado para os agentes
seguintes. Nenhum LLM é invocado nesta etapa.

## Entrada
Preenchimento direto pelo usuário via interface:
- Título da tarefa
- Descrição detalhada (o que fazer, critérios de aceite)
- Arquivos de contexto adicionais (`.md`, `.txt`) — opcional
- URL do repositório GitHub
- Branch base (`main`, `develop`, etc.)
- Modelo Claude a usar
- Configurações: checkpoint ativo, lint automático, retry automático (máx 3x)

## Saída
`task_input.json`
```json
{
  "task_id":     "string (uuid gerado na UI)",
  "title":       "string",
  "description": "string",
  "attachments": "string[] (paths ou conteúdo inline)",
  "repo_url":    "string",
  "base_branch": "string",
  "model":       "string",
  "settings": {
    "checkpoint_enabled": "bool",
    "lint_enabled":       "bool",
    "retry_max":          "int"
  }
}
```

## Pré-condição
Nenhuma. É a primeira etapa da esteira.

## Atualização obrigatória — Tela de Acompanhamento

### Ao clicar em "Iniciar execução"
1. Top bar: status pill muda de **Aguardando** (cinza) para **Executando** (amarelo pulsante)
2. Campo `task-name` no top bar exibe o título da tarefa digitado
3. Step `s1 — ① Receber tarefa`:
   - Status: `pending` → `running` → `done` (transição rápida, < 1s)
   - Log expandido mostra: `task_id` gerado e campos validados
4. Stats bar atualiza: **1 Concluído**, **0 Em execução**, **10 Aguardando**
5. Botão da sidebar muda de "▶ Iniciar execução" para "⏹ Parar execução" (vermelho)
