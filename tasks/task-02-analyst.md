# Task-02: Analyst

## Etapas na esteira
② LEITURA E ANÁLISE DA TAREFA  
③ BASE COGNITIVA ISOLADA

## Tipo
🤖 Agente LLM — Agent 1: Analyst  
Sessão isolada. Nenhum histórico compartilhado com outros agentes.

## O que faz
Recebe `task_input.json` como único contexto inicial (junto com
`agents/analyst/CLAUDE.md` como system prompt). Em uma única sessão:

1. Lê e interpreta a descrição da tarefa
2. Identifica escopo, arquivos impactados e dependências
3. Lê sua base cognitiva isolada (`agents/analyst/CLAUDE.md`) com as regras de
   análise, padrões do projeto e heurísticas de escopo
4. Produz `analyst_output.json` com tudo que o Planner precisará

A sessão termina após a produção do JSON — nenhum estado é carregado para a próxima etapa.

## Entrada
`task_input.json` (produzido pela task-01)

## Saída
`analyst_output.json`
```json
{
  "task_id":        "string",
  "scope":          "string (descrição do escopo identificado)",
  "impacted_files": "string[]",
  "dependencies":   "string[] (libs, módulos, serviços externos)",
  "constraints":    "string[] (limitações, restrições de negócio)",
  "cognitive_base": "string (path: agents/analyst/CLAUDE.md)",
  "task_ref":       "string (task_id espelhado para rastreabilidade)"
}
```

## Pré-condição
- task-01 concluída com sucesso
- `agents/analyst/CLAUDE.md` existente no repositório

## Atualização obrigatória — Tela de Acompanhamento

### Step s2 — ② Leitura e análise da tarefa
1. Status: `pending` → `running` (badge amarelo pulsante)
2. Log aparece linha a linha conforme o agente processa:
   - `INFO  Lendo tarefa: "[título]"`
   - `INFO  Escopo identificado: [arquivos]`
   - `INFO  Dependências detectadas: [lista]`
   - `OK    Análise concluída — complexidade: [baixa|média|alta] — N arquivos afetados`
3. Status: `running` → `done`
4. Tokens counter na stats bar incrementa

### Step s3 — ③ Leitura da base cognitiva
1. Status: `pending` → `running` imediatamente após s2 concluir
2. Log aparece linha a linha:
   - `INFO  Lendo agents/analyst/CLAUDE.md`
   - `INFO  Padrão encontrado: [padrão relevante]`
   - `INFO  Convenção detectada: [convenção]`
   - `OK    Base cognitiva carregada — N regras relevantes`
3. Status: `running` → `done`
4. Stats bar: **3 Concluídos**, **0 Em execução**, **8 Aguardando**
