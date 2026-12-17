"""Task-09 · Etapa ⑩ Lint + Format (Processo — sem LLM, best-effort).

Detecta o formatador/linter e aplica sobre os arquivos modificados pelo Coder.
Nunca falha a esteira: se o toolchain não for reconhecido ou o toggle estiver
desativado, a etapa é pulada (``skipped``).
"""
from __future__ import annotations

import json
from typing import Optional

from app.config import settings
from app.models import LintResult, LogLevel, StepStatus
from app.pipeline.agents.base import is_simulated
from app.pipeline.engine import CONTINUE, RunContext, register
from app.processes import toolchain


@register("s10")
async def lint_format(ctx: RunContext) -> Optional[str]:
    coder = ctx.run.outputs.get("coder_output.json", {})
    files = coder.get("files_changed", []) + coder.get("tests_written", [])

    # Toggle desativado → pula sem log.
    if not ctx.task_input.settings.lint_enabled:
        ctx.save_output("lint_result.json", json.loads(
            LintResult(task_id=ctx.run.task_id, skipped=True).model_dump_json()))
        ctx.set_status("s10", StepStatus.SKIPPED)
        return CONTINUE

    ctx.set_status("s10", StepStatus.RUNNING)
    ctx.log("s10", LogLevel.INFO, "Detectando toolchain...")

    # Usa a toolchain DECIDIDA pelo Coder (coder_output.json); detecção como fallback.
    tc = toolchain.resolve(coder, ctx.workspace) if (settings.execute and ctx.workspace) else None
    has_cmds = tc and any(tc.get(k) for k in ("format", "lint"))
    if settings.execute and ctx.workspace and tc and has_cmds:
        from app.processes import git_ops
        name = tc["name"]
        ctx.log("s10", LogLevel.INFO, f"Toolchain encontrado: {name}")
        warnings: list[str] = []
        for f in files:
            if tc.get("format"):
                ctx.log("s10", LogLevel.INFO, f"$ {' '.join(tc['format'])} {f}")
                git_ops.run_cmd(tc["format"] + [f], cwd=ctx.workspace)
            if tc.get("lint"):
                ctx.log("s10", LogLevel.INFO, f"$ {' '.join(tc['lint'])} {f}")
                code, out = git_ops.run_cmd(tc["lint"] + [f], cwd=ctx.workspace)
                if code != 0:
                    warnings.append(out.strip()[:200])
        result = LintResult(task_id=ctx.run.task_id, toolchain=name,
                            files_formatted=files, warnings=warnings)
        ctx.log("s10", LogLevel.OK, f"{len(files)} arquivo(s) formatado(s), {len(warnings)} aviso(s)")
        ctx.set_status("s10", StepStatus.DONE)
    elif settings.execute and ctx.workspace and tc and not has_cmds:
        # Toolchain reconhecido mas sem comandos de format/lint (ex.: Maven, Gradle).
        name = tc.get("name", "desconhecida")
        ctx.log("s10", LogLevel.INFO, f"Toolchain {name}: sem format/lint configurado — etapa pulada")
        result = LintResult(task_id=ctx.run.task_id, toolchain=name, skipped=True)
        ctx.set_status("s10", StepStatus.SKIPPED)
    elif is_simulated() or not settings.execute:
        # Simulado: assume prettier/eslint ou black/ruff conforme extensão.
        name = "prettier + eslint"
        if any(f.endswith(".py") for f in files):
            name = "black + ruff"
        ctx.log("s10", LogLevel.INFO, f"Toolchain encontrado: {name}")
        for f in files[:5]:
            ctx.log("s10", LogLevel.INFO, f"$ format {f}")
        ctx.log("s10", LogLevel.OK, f"{len(files)} arquivo(s) formatado(s), 0 avisos")
        result = LintResult(task_id=ctx.run.task_id, toolchain=name, files_formatted=files)
        ctx.set_status("s10", StepStatus.DONE)
    else:
        # toolchain não reconhecido → pula (best-effort).
        ctx.log("s10", LogLevel.WARN, "Toolchain não reconhecido — etapa pulada")
        result = LintResult(task_id=ctx.run.task_id, toolchain=None, skipped=True)
        ctx.set_status("s10", StepStatus.SKIPPED)

    ctx.save_output("lint_result.json", json.loads(result.model_dump_json()))
    return CONTINUE
