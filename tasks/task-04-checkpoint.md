# Task-04: Checkpoint — Aprovação do Plano

## Etapa na esteira
⑤ CHECKPOINT: APROVAÇÃO DO PLANO

## Tipo
🖥️ Feature de UI  
Nenhum LLM envolvido. Pipeline pausa e aguarda decisão do usuário.

## O que faz
Exibe o plano gerado pelo Planner para revisão humana antes de qualquer escrita
de código. O usuário pode:

- **Aprovar**: pipeline continua para task-05
- **Rejeitar com feedback**: `plan_output.json` é descartado; pipeline retorna
  para a task-03 com o feedback do usuário como input adicional

Quando o toggle "Checkpoint de aprovação" está desativado, esta etapa é pulada
automaticamente (status `skipped`) e o plano é aprovado sem interação.

## Entrada
`plan_output.json` (produzido pela task-03)

## Saída
`plan_output.json` com o campo `approved_by` preenchido:
```json
{
  "approved_by": "user | auto (quando checkpoint desativado)"
}
```
Nenhum novo arquivo é criado — o JSON é mutado no campo `approved_by`.

## Pré-condição
- task-03 concluída — `plan_output.json` disponível
- Toggle "Checkpoint de aprovação" ativo na sidebar (caso contrário, pular)

## Atualização obrigatória — Tela de Acompanhamento

### Step s5 — ⑤ Checkpoint: aprovação do plano (estado de espera)
1. Status: `running` com descrição "Aguardando usuário"
2. Step body abre automaticamente (chevron rotaciona para baixo)
3. **Checkpoint card** renderizado dentro do step body:
   - Header laranja: "⑤ APROVAÇÃO DO PLANO"
   - Corpo: lista numerada com cada passo de `plan_output.json.steps`
     - Número do passo em azul + descrição + arquivo
   - Rodapé com dois botões:
     - **Aprovar** (verde): `approved_by = "user"` → pipeline continua
     - **Rejeitar** (cinza): campo de texto para feedback → retorna ao Planner
4. Top bar: status pill permanece **Executando** com pulso animado
5. Stats bar: **4 Concluídos**, **1 Em execução**, **6 Aguardando**

### Após aprovação
1. Step s5: `running` → `done`
2. Checkpoint card desaparece; log registra: `OK  Plano aprovado por: user`
3. Stats bar: **5 Concluídos**, **0 Em execução**, **5 Aguardando**

### Se toggle "Checkpoint" estiver desativado
1. Step s5: `pending` → `skipped` (badge tracejado cinza, sem log)
2. `approved_by = "auto"` registrado em silêncio
