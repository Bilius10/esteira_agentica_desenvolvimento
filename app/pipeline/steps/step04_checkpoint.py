"""Task-04 · Etapa ⑤ Checkpoint: aprovação do plano (Feature de UI).

Sem LLM. A esteira pausa e aguarda a decisão do usuário, sem ocupar vaga de execução:

* **Aprovar** → ``approved_by = "user"`` e segue para a implementação.
* **Rejeitar** → guarda o feedback e retorna ao Planner (GOTO s4).
* Checkpoint desativado → etapa ``skipped`` e ``approved_by = "auto"``.
"""
from __future__ import annotations

from typing import Optional

from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, RunContext, register
from app.pipeline.steps.step03_planner import PLAN_FEEDBACK


def _approve(ctx: RunContext, plan: dict, by: str) -> None:
    ctx.save_output("plan_output.json", {**plan, "approved_by": by})
    ctx.set_output(PLAN_FEEDBACK, [])


@register("s5")
async def checkpoint(ctx: RunContext) -> Optional[str]:
    plan = ctx.run.outputs.get("plan_output.json", {})

    if not ctx.task_input.settings.checkpoint_enabled:
        _approve(ctx, plan, "auto")
        ctx.set_status("s5", StepStatus.SKIPPED)
        return CONTINUE

    ctx.set_status("s5", StepStatus.WAITING)
    ctx.set_extra("s5", {"checkpoint": {
        "steps": plan.get("steps", []),
        "branch_name": plan.get("branch_name", ""),
    }})
    ctx.run.status = RunStatus.WAITING
    ctx.emit_run()
    ctx.log("s5", LogLevel.INFO, "Plano aguardando aprovação do usuário...")

    ctx.release_slot()
    answer = await ctx.open_checkpoint()

    # A etapa volta a RUNNING antes de disputar a vaga: se a run for parada na fila,
    # é ela que fica em erro e pode ser retomada.
    ctx.clear_extra("s5", "checkpoint")
    ctx.set_status("s5", StepStatus.RUNNING)
    ctx.run.status = RunStatus.RUNNING
    ctx.emit_run()

    if answer["decision"] == "reject":
        feedback = answer.get("feedback", "").strip() or "Plano rejeitado sem detalhes."
        ctx.set_output(PLAN_FEEDBACK, [*(ctx.run.outputs.get(PLAN_FEEDBACK) or []), feedback])
        ctx.log("s5", LogLevel.WARN, f"Plano rejeitado — retornando ao Planner: {feedback}")
        await ctx.acquire_slot()
        ctx.reset_step("s5")
        ctx.reset_step("s4")
        return GOTO_PREFIX + "s4"

    _approve(ctx, plan, "user")
    ctx.log("s5", LogLevel.OK, "Plano aprovado por: user")
    await ctx.acquire_slot()
    ctx.set_status("s5", StepStatus.DONE)
    return CONTINUE
