"""Fase Ambiente — Preparar ambiente Docker (sem LLM).

Verifica se o repositório clonado contém um Dockerfile. Se sim, executa
``docker build`` para preparar o ambiente de execução. Se não, informa o
erro ao usuário e interrompe a esteira.
"""
from __future__ import annotations

from typing import Optional

from app.config import settings
from app.models import LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes import docker_ops


@register("s6b")
async def preparar_docker(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s6b", StepStatus.RUNNING)

    if not settings.execute or ctx.workspace is None:
        ctx.log("s6b", LogLevel.INFO, "Verificando Dockerfile no repositório...")
        ctx.log("s6b", LogLevel.OK, "Dockerfile encontrado")
        ctx.log("s6b", LogLevel.INFO, "$ docker build -t esteira-<id> .")
        ctx.log("s6b", LogLevel.OK, "Imagem Docker construída com sucesso")
        ctx.set_status("s6b", StepStatus.DONE)
        return CONTINUE

    # Verificar se Docker está instalado
    if not docker_ops.docker_available():
        ctx.log("s6b", LogLevel.ERR,
                "Docker não está instalado neste ambiente. "
                "Instale o Docker para que a esteira possa preparar o ambiente de execução.\n"
                "Veja: https://docs.docker.com/engine/install/")
        ctx.set_status("s6b", StepStatus.ERROR)
        return STOP

    ctx.log("s6b", LogLevel.INFO, "Verificando Dockerfile no repositório...")

    if not docker_ops.has_dockerfile(ctx.workspace):
        ctx.log("s6b", LogLevel.ERR,
                "Dockerfile não encontrado no repositório. "
                "A esteira requer um Dockerfile para preparar o ambiente de execução.")
        ctx.set_status("s6b", StepStatus.ERROR)
        return STOP

    tag = f"esteira-{ctx.run.task_id[:12]}"
    ctx.log("s6b", LogLevel.OK, "Dockerfile encontrado")
    ctx.log("s6b", LogLevel.INFO, f"$ docker build -t {tag} .")

    ok, out = docker_ops.build(ctx.workspace, tag)
    if not ok:
        last_lines = "\n".join(out.strip().splitlines()[-5:])
        ctx.log("s6b", LogLevel.ERR, f"Falha ao construir imagem Docker:\n{last_lines[:500]}")
        ctx.set_status("s6b", StepStatus.ERROR)
        return STOP

    ctx.docker_tag = tag  # type: ignore[attr-defined]
    ctx.log("s6b", LogLevel.OK, f"Imagem Docker construída: {tag}")
    ctx.set_status("s6b", StepStatus.DONE)
    return CONTINUE
