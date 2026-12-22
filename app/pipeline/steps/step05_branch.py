"""Task-05 · Fase Ambiente — Clonar repo e criar a feature branch (sem LLM).

A branch é criada no Ambiente, ANTES do Agente planejar, então o nome é derivado
do título da tarefa (``feat/<slug>``) — não do ``plan_output.json`` (que ainda não
existe nesta altura). Em modo de execução (ESTEIRA_EXECUTE=1) clona o repo e roda
de verdade; caso contrário, simula (log determinístico, sem efeitos).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

from app.config import WORKSPACES_DIR, settings
from app.models import LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.pipeline.retry import retry_git
from app.processes import git_ops


def _slug(text: str) -> str:
    """Transforma o título em um slug de branch seguro."""
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    return slug[:40].strip("-") or "mudanca"


@register("s6")
async def criar_branch(ctx: RunContext) -> Optional[str]:
    # Nome da branch derivado do título (o plano ainda não foi feito).
    branch = f"feat/{_slug(ctx.task_input.title)}"
    ctx.set_status("s6", StepStatus.RUNNING)

    if settings.execute:
        # Garante o repositório clonado.
        if ctx.workspace is None:
            dest = WORKSPACES_DIR / ctx.run.task_id
            ctx.log("s6", LogLevel.INFO, f"$ git clone {ctx.task_input.repo_url} {dest.name}")
            ok, out = retry_git(
                lambda: git_ops.clone(ctx.task_input.repo_url, dest),
                max_attempts=settings.max_retries,
                wait_s=settings.retry_git_wait_s,
                on_retry=lambda a, m, w: ctx.log(
                    "s6", LogLevel.WARN,
                    f"Clone falhou (rede) — aguardando {w:.0f}s (tentativa {a}/{m})",
                ),
            )
            if not ok:
                ctx.log("s6", LogLevel.ERR, f"Falha ao clonar: {out.strip()[:300]}")
                ctx.set_status("s6", StepStatus.ERROR)
                return STOP
            ctx.workspace = dest

        # Checkout da base_branch se diferente do default (ex.: multi_runs).
        base = ctx.task_input.base_branch
        if base and base not in ("main", "master"):
            ctx.log("s6", LogLevel.INFO, f"$ git fetch origin {base} && git checkout {base}")
            code_f, out_f = git_ops.run_cmd(
                ["git", "-C", str(ctx.workspace), "fetch", "origin", base], timeout=60,
            )
            if code_f != 0:
                ctx.log("s6", LogLevel.ERR, f"Falha ao fetch da base {base}: {out_f.strip()[:300]}")
                ctx.set_status("s6", StepStatus.ERROR)
                return STOP
            code_c, out_c = git_ops.run_cmd(
                ["git", "-C", str(ctx.workspace), "checkout", "-b", base, f"origin/{base}"],
            )
            if code_c != 0:
                ctx.log("s6", LogLevel.ERR, f"Falha ao checkout da base {base}: {out_c.strip()[:300]}")
                ctx.set_status("s6", StepStatus.ERROR)
                return STOP
            ctx.log("s6", LogLevel.OK, f"Base: {base}")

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
