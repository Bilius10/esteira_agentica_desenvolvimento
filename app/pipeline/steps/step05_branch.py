"""Task-05 · Fase Ambiente — Clonar repo e criar a feature branch (sem LLM).

A branch é criada ANTES do planejamento, então o nome vem do título da tarefa. O sufixo
com o início do ``task_id`` evita que duas tarefas de mesmo título disputem a mesma branch.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

from app import config
from app.config import settings
from app.models import LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.pipeline.retry import retry_git
from app.processes import attachments, git_ops
from app.processes.runner import offload


def _slug(text: str) -> str:
    """Transforma o título em um slug de branch seguro."""
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    return slug[:40].strip("-") or "mudanca"


@register("s6")
async def criar_branch(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s6", StepStatus.RUNNING)
    ctx.workspace = None
    dest = config.WORKSPACES_DIR / ctx.run.task_id
    base = ctx.task_input.base_branch
    ctx.log("s6", LogLevel.INFO, f"$ git clone {ctx.task_input.repo_url} (branch: {base})")
    ok, out = await retry_git(
        lambda: git_ops.clone(ctx.task_input.repo_url, dest, branch=base),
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

    branch = f"feat/{_slug(ctx.task_input.title)}-{ctx.run.task_id[:6]}"
    ctx.log("s6", LogLevel.INFO, f"$ git checkout -b {branch}")
    ok, out = await offload(git_ops.checkout_new_branch, dest, branch)
    if not ok:
        ctx.log("s6", LogLevel.ERR, f"Erro do git: {out.strip()[:300]}")
        ctx.set_status("s6", StepStatus.ERROR)
        return STOP

    # Cada clone novo já nasce com a pasta de serviço dos anexos fora do git.
    await offload(attachments.exclude_service_dir, dest)
    if ctx.task_input.attachments:
        n = len(ctx.task_input.attachments)
        ctx.log("s6", LogLevel.INFO,
                f"{n} anexo(s) serão entregues aos agentes em .esteira/attachments/ (fora do commit)")

    ctx.workspace = dest
    ctx.set_output("_branch", branch)
    ctx.log("s6", LogLevel.OK, f"Branch criada: {branch}")
    ctx.set_status("s6", StepStatus.DONE)
    return CONTINUE
