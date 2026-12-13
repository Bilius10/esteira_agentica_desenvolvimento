# Task-11: Monitorar CI + Exibir Logs

## Etapa na esteira
CI MONITOR + EXIBIR LOGS (feature de UI pós-pipeline)

## Tipo
🖥️ Feature de UI  
Nenhum LLM envolvido. Polling na GitHub API ou recebimento de webhook.

## O que faz
Após a abertura do PR (task-10), monitora os checks de CI do GitHub em tempo
real e exibe o resultado na tela. Esta etapa não faz parte do pipeline de
agentes — é uma feature de acompanhamento que roda de forma independente.

Mecanismo recomendado:
- Polling na GitHub Checks API a cada 10s enquanto status for `in_progress`
- Ou webhook do GitHub (preferível para produção)

Decide o estado final da esteira:
- **CI verde** → ✅ ENTREGA CONCLUÍDA — usuário notificado para revisão e merge
- **CI falhou** → ❌ CI FALHOU — log de erro exibido; usuário decide próximo passo

## Entrada
`pr_result.json` — campos `pr_number` e `pr_url`

## Saída
`ci_result.json`
```json
{
  "task_id":   "string",
  "pr_number": "int",
  "status":    "success | failure | pending",
  "jobs": [
    {
      "name":       "string",
      "status":     "success | failure | skipped | in_progress",
      "duration_s": "int",
      "log_url":    "string"
    }
  ],
  "run_url":   "string"
}
```

## Pré-condição
- task-10 concluída — `pr_result.json` disponível com `pr_number`
- Repositório tem CI configurado (GitHub Actions ou outro)
- Token GitHub com escopo `repo` para leitura de checks

## Atualização obrigatória — Tela de Acompanhamento

### Tab CI / GitHub — durante o monitoramento
1. Cada job atualiza seu status visualmente em tempo real:
   - `wait` (cinza) → `run` (amarelo pulsante) → `done` (verde) ou `fail` (vermelho)
2. Duração de cada job exibida ao lado do nome quando concluído
3. Click no job expande o log direto do GitHub (via link `log_url`)
4. Header do painel CI: título da branch + link "Ver no GitHub ↗" ativo

### Desfecho: CI verde ✅
1. Top bar: status pill → **Concluído** (verde, sem pulso)
2. Toast de notificação: "✅ Entrega concluída — PR pronto para revisão"
3. Botão na sidebar: "Ver PR no GitHub" (link externo)
4. Stats bar: exibe tempo total da esteira + total de tokens consumidos

### Desfecho: CI falhou ❌
1. Top bar: status pill → **Erro** (vermelho)
2. Tab CI destaca o job que falhou com borda vermelha
3. **Card de erro** exibido:
   - Título: "❌ CI falhou em: [nome do job]"
   - Trecho do log de erro (primeiras 20 linhas)
   - Botão: "Ver log completo no GitHub ↗"
   - Botão: "Exportar logs da esteira"
4. Usuário decide: corrigir manualmente ou relançar a esteira
