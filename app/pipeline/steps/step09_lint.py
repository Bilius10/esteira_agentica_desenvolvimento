"""Task-09 · Etapa ⑩ Lint + Format (Processo — sem LLM, best-effort).

Aplica o formatador e o linter do projeto aos arquivos entregues, dentro da imagem Docker.
Nunca falha a esteira: sem comando configurado, ou se a imagem não tiver as ferramentas,
a etapa é pulada (``skipped``) e o log diz por quê.
"""
from __future__ import annotations

import json
from typing import Optional

from app.models import LintResult, LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, RunContext, register
from app.processes import docker_ops, toolchain
from app.processes.runner import offload


async def _run_tools(ctx: RunContext, tc: dict, files: list[str]) -> LintResult:
    result = LintResult(task_id=ctx.run.task_id, toolchain=tc.get("name"), skipped=True)
    for kind in ("format", "lint"):
        cmd = toolchain.file_command(tc[kind], files) if tc.get(kind) else None
        if not cmd:
            continue
        ctx.log("s10", LogLevel.INFO, f"$ {' '.join(cmd)}")
        code, out = await offload(docker_ops.run_in_container, docker_ops.image_tag(ctx.run.task_id),
                                  cmd, mount=ctx.workspace, timeout=300)
        name = " ".join(tc[kind][:2])
        if toolchain.tool_missing(code, out):
            result.unavailable.append(name)
            ctx.log("s10", LogLevel.WARN, f"{name}: não está instalado na imagem do projeto")
            continue
        result.skipped = False
        if kind == "format" and code == 0:
            result.files_formatted = files
        if code != 0:
            result.warnings.append(out.strip()[-500:])
            ctx.log("s10", LogLevel.WARN, f"{name} apontou problemas:\n{out.strip()[-500:]}")
    return result


@register("s10")
async def lint_format(ctx: RunContext) -> Optional[str]:
    coder = ctx.run.outputs.get("coder_output.json", {})
    files = coder.get("files_changed", []) + coder.get("tests_written", [])
    result = LintResult(task_id=ctx.run.task_id, skipped=True)

    if ctx.task_input.settings.lint_enabled:
        ctx.set_status("s10", StepStatus.RUNNING)
        tc = toolchain.resolve(coder, ctx.workspace) if ctx.workspace else None
        if tc and (tc.get("format") or tc.get("lint")):
            result = await _run_tools(ctx, tc, files)
            if result.skipped:
                ctx.log("s10", LogLevel.INFO, "Nenhuma ferramenta de format/lint se aplicou — etapa pulada")
            else:
                ctx.log("s10", LogLevel.OK, f"Format/lint aplicado — {len(result.warnings)} aviso(s)")
        else:
            ctx.log("s10", LogLevel.INFO, "O projeto não tem format/lint configurado — etapa pulada")

    ctx.save_output("lint_result.json", json.loads(result.model_dump_json()))
    ctx.set_status("s10", StepStatus.SKIPPED if result.skipped else StepStatus.DONE)
    return CONTINUE
