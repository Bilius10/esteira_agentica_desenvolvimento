"""Task-03 · Etapa ④ Planejamento (Agent 2: Planner).

Sessão isolada: recebe o conteúdo do ``analyst_context.md`` (injetado no prompt,
com o nome do arquivo de origem) + base cognitiva própria e produz o
``planner_context.md``.

Enquanto o agente trabalha, ``ActivityReporter`` mostra ao vivo o que ele lê e busca; os
logs seguem a ordem início, atividade, conclusões e resumo (também ao falhar ou parar).
"""
from __future__ import annotations

import json
from typing import Optional

from app.models import LogLevel, PlanOutput, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.agents.base import cognitive_base_path
from app.pipeline.agents.prompting import (
    GENERATING_ANSWER, ActivityReporter, attachments_section, call_agent, cognitive_base_section,
    context_line, esc, file_span, key_files_section, mark_execution, planner_result, tree_section,
)
from app.pipeline.context import planner_to_md
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes.runner import offload

AGENT = "planner"

# Ajustes pedidos no checkpoint desde a última aprovação (gravados pela etapa s5).
PLAN_FEEDBACK = "_plan_feedback"

REWORK_INSTRUCTIONS = (
    "Planeje SOMENTE os passos incrementais que o ajuste exige, citando os arquivos que já "
    "existem. Não inclua passos para recriar o que já está pronto. Inclua os testes que "
    "precisam ser alterados ou acrescentados. Em `pr_description`, descreva a entrega "
    "completa já com o ajuste."
)


def _rejected_plan_section(ctx: RunContext) -> str:
    """Plano recusado e tudo o que o usuário pediu para mudar nele."""
    feedbacks = ctx.run.outputs.get(PLAN_FEEDBACK) or []
    if not feedbacks:
        return ""
    requests = "\n".join(f"{i}. {text}" for i, text in enumerate(feedbacks, 1))
    return (
        "\n\n## Plano rejeitado pelo usuário\n\n" + ctx.read_context("planner_context.md")
        + "\n\n## Feedback do usuário no checkpoint (do mais antigo ao mais recente)\n" + requests
        + "\n\nReplaneje a partir do plano rejeitado: atenda a todos os pedidos e mantenha o "
          "que não foi criticado."
    )


def _build(ctx: RunContext, data: dict) -> PlanOutput:
    """Monta o plano a partir da resposta; lança se ela não serve (o modelo corrige)."""
    if not data.get("steps"):
        raise RuntimeError("a resposta não trouxe os passos do plano")
    ti = ctx.task_input
    # A branch já existe (etapa s6): o plano mostra o nome real, não o que o modelo sugerir.
    return PlanOutput(**{**data, "task_id": ti.task_id, "task_ref": ti.task_id,
                         "branch_name": ctx.branch_name, "approved_by": "",
                         "cognitive_base": cognitive_base_path(AGENT)})


async def _plan(ctx: RunContext, activity: ActivityReporter) -> PlanOutput:
    data = await call_agent(
        ctx, "s4", AGENT,
        "## Contexto do Analyst (origem: analyst_context.md)\n\n"
        + ctx.read_context("analyst_context.md")
        + await offload(attachments_section, ctx)
        + tree_section(ctx)
        + key_files_section(ctx)
        + cognitive_base_section(ctx)
        + await offload(pr_feedback.rework_section, ctx, REWORK_INSTRUCTIONS)
        + _rejected_plan_section(ctx)
        + "\nProduza o plan_output.json conforme sua base cognitiva.",
        activity=activity,
        validate=lambda d: _build(ctx, d),
    )
    return _build(ctx, data)


def _step_line(order: int, action: str, file: str) -> str:
    line = f"{order}. {esc(action)}"
    return f"{line} → {file_span(file)}" if file else line


@register("s4")
async def planejar(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s4", StepStatus.RUNNING)
    mark_execution(ctx, "s4", "Planner")

    # Início: o que o agente recebe.
    ctx.log("s4", LogLevel.INFO, context_line("analyst_context.md"))
    feedbacks = ctx.run.outputs.get(PLAN_FEEDBACK) or []
    if feedbacks:
        ctx.log("s4", LogLevel.INFO, f"Replanejando com feedback do usuário: {esc(feedbacks[-1])}")

    activity = ActivityReporter(ctx, "s4", generating=GENERATING_ANSWER, show_files=False)
    try:
        activity.start()
        plan = await _plan(ctx, activity)

        # Conclusões, antes do resumo.
        for s in plan.steps:
            ctx.log("s4", LogLevel.INFO, _step_line(s.order, s.action, s.file))
        plan_data = json.loads(plan.model_dump_json())
        ctx.save_output("plan_output.json", plan_data)
        ctx.save_context("planner_context.md", planner_to_md(plan_data))
        ctx.log("s4", LogLevel.OK, f"Plano finalizado — {len(plan.steps)} passos")
        ctx.log("s4", LogLevel.OK, 'Contexto salvo: <span class="file">planner_context.md</span>')
        activity.finish("ok", result=planner_result(len(plan.steps)))
    except Exception as exc:
        activity.finish("erro")
        ctx.log("s4", LogLevel.ERR, f"Falha no Planner ({esc(exc)}) — planejamento não gerado")
        ctx.set_status("s4", StepStatus.ERROR)
        return STOP
    finally:
        # Interrupção (CancelledError) não passa pelo except: o resumo sai mesmo assim.
        activity.finish("interrompido")

    ctx.set_status("s4", StepStatus.DONE)
    return CONTINUE
