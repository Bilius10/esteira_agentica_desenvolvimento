"""Task-01 · Etapa ① Receber Tarefa.

Feature de UI, sem LLM. Valida os campos obrigatórios e consolida o
``task_input.json`` (já gerado na criação do run). Aqui apenas registramos a
validação e a transição rápida pending → running → done.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from app.models import LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, RunContext, register


@register("s1")
async def receber_tarefa(ctx: RunContext) -> Optional[str]:
    ti = ctx.task_input
    ctx.set_status("s1", StepStatus.RUNNING)
    ctx.log("s1", LogLevel.INFO, f'task_id gerado: <span class="hi">{ti.task_id}</span>')
    ctx.log("s1", LogLevel.INFO, f"Título validado: \"{ti.title}\"")
    ctx.log("s1", LogLevel.INFO, f'Repositório: <span class="file">{ti.repo_url}</span> · base: {ti.base_branch}')
    ctx.log("s1", LogLevel.INFO, f"Modelo: {ti.model}")

    s = ti.settings
    ctx.log(
        "s1", LogLevel.INFO,
        f"Config: checkpoint={'on' if s.checkpoint_enabled else 'off'} · "
        f"lint={'on' if s.lint_enabled else 'off'} · retry_max={s.retry_max}",
    )
    if ti.attachments:
        ctx.log("s1", LogLevel.INFO, f"{len(ti.attachments)} arquivo(s) de contexto anexado(s)")

    await asyncio.sleep(0.4)  # transição rápida (< 1s), como no spec
    ctx.log("s1", LogLevel.OK, "Entrada validada — task_input.json pronto")
    ctx.set_status("s1", StepStatus.DONE)
    return CONTINUE
