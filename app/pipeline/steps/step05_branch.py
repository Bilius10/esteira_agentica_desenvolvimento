"""Task-05 · Etapa ⑥ Criar Feature Branch (Processo — sem LLM).

Lê ``branch_name`` de ``plan_output.json`` e cria a branch no repositório clonado
via ``git checkout -b``. Em modo de execução (ESTEIRA_EXECUTE=1) clona o repo e
executa de verdade; caso contrário, simula (log determinístico, sem efeitos).
"""
from __future__ import annotations

from typing import Optional

from app.config import WORKSPACES_DIR, settings
from app.models import LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes import git_ops


@register("s6")
async def criar_branch(ctx: RunContext) -> Optional[str]:
    plan = ctx.run.outputs.get("plan_output.json", {})
    branch = plan.get("branch_name") or "feat/mudanca"
    ctx.set_status("s6", StepStatus.RUNNING)

    if settings.execute:
        # Garante o repositório clonado.
        if ctx.workspace is None:
            dest = WORKSPACES_DIR / ctx.run.task_id
            ctx.log("s6", LogLevel.INFO, f"$ git clone {ctx.task_input.repo_url} {dest.name}")
            ok, out = git_ops.clone(ctx.task_input.repo_url, dest)
            if not ok:
                ctx.log("s6", LogLevel.ERR, f"Falha ao clonar: {out.strip()[:300]}")
                ctx.set_status("s6", StepStatus.ERROR)
                return STOP
            ctx.workspace = dest

        ctx.log("s6", LogLevel.INFO, f"$ git checkout -b {branch}")
        status, out = git_ops.checkout_new_branch(ctx.workspace, branch)
        ctx.branch_name = branch  # type: ignore[attr-defined]
        ctx.branch_status = status  # type: ignore[attr-defined]
        if status == "created":
            ctx.log("s6", LogLevel.OK, f"Branch criada: {branch}")
            ctx.set_status("s6", StepStatus.DONE)
            return CONTINUE
        if status == "already_exists":
            ctx.log("s6", LogLevel.ERR, f"Branch já existe: {branch}")
        else:
            ctx.log("s6", LogLevel.ERR, f"Erro do git: {out.strip()[:300]}")
        ctx.set_status("s6", StepStatus.ERROR)
        return STOP

    # Modo simulado
    ctx.log("s6", LogLevel.INFO, f"$ git checkout -b {branch}")
    ctx.log("s6", LogLevel.OK, f"Branch criada: {branch}")
    ctx.branch_name = branch  # type: ignore[attr-defined]
    ctx.branch_status = "created"  # type: ignore[attr-defined]
    ctx.set_status("s6", StepStatus.DONE)
    return CONTINUE
