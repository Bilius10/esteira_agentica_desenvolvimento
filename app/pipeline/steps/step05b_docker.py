"""Fase Ambiente — Preparar a imagem Docker em que build, testes e lint rodam (sem LLM).

Se o Dockerfile tem um stage ``build``, a imagem para nele: é onde ficam o compilador e
as ferramentas de teste, que a imagem final costuma descartar.
"""
from __future__ import annotations

from typing import Optional

from app.models import LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes import attachments, docker_ops
from app.processes.runner import offload

IMAGE_HASH = "_image_hash"


async def ensure_image(ctx: RunContext, step_id: str) -> tuple[bool, str]:
    """Constrói a imagem se ela não existe ou se o Dockerfile/dependências mudaram."""
    tag = docker_ops.image_tag(ctx.run.task_id)
    current = await offload(docker_ops.sources_hash, ctx.workspace)
    if ctx.run.outputs.get(IMAGE_HASH) == current and await offload(docker_ops.image_exists, tag):
        return True, ""

    target = "build" if docker_ops.has_build_stage(ctx.workspace) else None
    command = "docker build" + (f" --target {target}" if target else "") + f" -t {tag} ."
    ctx.log(step_id, LogLevel.INFO, f"$ {command}")
    # Os anexos não podem entrar no ``COPY . .`` da imagem; o próximo agente refaz a cópia.
    await offload(attachments.remove_from_workspace, ctx.workspace)
    ok, out = await offload(docker_ops.build, ctx.workspace, tag, target=target)
    if ok:
        ctx.set_output(IMAGE_HASH, current)
        ctx.log(step_id, LogLevel.OK, f"Imagem Docker construída: {tag}")
    return ok, out


@register("s6b")
async def preparar_docker(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s6b", StepStatus.RUNNING)

    problem = ""
    if not ctx.workspace:
        problem = "Workspace não disponível — Docker não pode ser preparado"
    elif not docker_ops.docker_available():
        problem = ("Docker não está instalado neste ambiente. Instale-o para que a esteira possa "
                   "preparar o ambiente de execução: https://docs.docker.com/engine/install/")
    elif not docker_ops.has_dockerfile(ctx.workspace):
        problem = ("Dockerfile não encontrado no repositório. "
                   "A esteira requer um Dockerfile para preparar o ambiente de execução.")
    else:
        ctx.log("s6b", LogLevel.OK, "Dockerfile encontrado")
        ok, out = await ensure_image(ctx, "s6b")
        if not ok:
            last_lines = "\n".join(out.strip().splitlines()[-8:])
            problem = f"Falha ao construir imagem Docker:\n{last_lines[-800:]}"

    if problem:
        ctx.log("s6b", LogLevel.ERR, problem)
        ctx.set_status("s6b", StepStatus.ERROR)
        return STOP
    ctx.set_status("s6b", StepStatus.DONE)
    return CONTINUE
