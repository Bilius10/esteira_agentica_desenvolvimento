"""Task-04 · Etapa ⑤ Checkpoint: aprovação do plano (Feature de UI).

Sem LLM. A esteira pausa e aguarda a decisão do usuário:

* **Aprovar** → ``approved_by = "user"`` e segue para a task-05.
* **Rejeitar** → guarda o feedback e retorna ao Planner (GOTO s4).
* Checkpoint desativado → etapa ``skipped`` e ``approved_by = "auto"``.
"""
from __future__ import annotations

import json
from typing import Optional

from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, STOP, RunContext, register


def _reset_step(ctx: RunContext, step_id: str) -> None:
    step = ctx.run.step(step_id)
    if step is None:
        return
    step.logs = []
    step.extra = {}
    step.status = StepStatus.PENDING
    step.started_at = None
    step.ended_at = None
    ctx.emit_step(step)


@register("s5")
async def checkpoint(ctx: RunContext) -> Optional[str]:
    plan = ctx.run.outputs.get("plan_output.json", {})

    # Checkpoint desativado → pula e aprova em silêncio.
    if not ctx.task_input.settings.checkpoint_enabled:
        plan["approved_by"] = "auto"
        ctx.save_output("plan_output.json", plan)
        ctx.set_status("s5", StepStatus.SKIPPED)
        return CONTINUE

    # Abre o card de aprovação e pausa.
    ctx.set_status("s5", StepStatus.WAITING)
    ctx.set_extra("s5", {"checkpoint": {
        "steps": plan.get("steps", []),
        "branch_name": plan.get("branch_name", ""),
    }})
    ctx.run.status = RunStatus.WAITING
    ctx.emit_run()
    ctx.log("s5", LogLevel.INFO, "Plano aguardando aprovação do usuário...")

    result = await ctx.open_checkpoint()
    decision = (result or {}).get("decision", "approve")
    feedback = (result or {}).get("feedback", "").strip()

    # Volta a execução ao estado corrente.
    ctx.clear_extra("s5", "checkpoint")
    ctx.run.status = RunStatus.RUNNING
    ctx.emit_run()

    if decision == "stop":
        ctx.log("s5", LogLevel.WARN, "Execução cancelada no checkpoint")
        ctx.set_status("s5", StepStatus.ERROR)
        return STOP

    if decision == "reject":
        ctx.plan_feedback = feedback  # type: ignore[attr-defined]
        ctx.log("s5", LogLevel.WARN,
                f"Plano rejeitado — retornando ao Planner" + (f": {feedback}" if feedback else ""))
        _reset_step(ctx, "s5")
        _reset_step(ctx, "s4")
        return GOTO_PREFIX + "s4"

    # Aprovado
    plan["approved_by"] = "user"
    ctx.save_output("plan_output.json", plan)
    ctx.log("s5", LogLevel.OK, "Plano aprovado por: user")
    ctx.set_status("s5", StepStatus.DONE)
    return CONTINUE
