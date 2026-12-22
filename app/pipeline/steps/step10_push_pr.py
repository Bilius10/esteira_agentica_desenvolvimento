"""Task-10 · Etapa ⑪ Push + criar Pull Request (Processo — sem LLM).

Comita os arquivos da entrega, envia a branch e abre o PR. Cada parte pode ser repetida:
se o push ou o PR falhar, tentar de novo continua de onde parou. Produz ``pr_result.json``.
"""
from __future__ import annotations

import json
from typing import Optional

from app.config import settings
from app.models import LogLevel, PrResult, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.pipeline.retry import retry_git
from app.processes import git_ops, github
from app.processes.runner import offload


class DeliveryError(Exception):
    """A entrega não pôde ser enviada; a mensagem vai para o log da etapa."""


async def _commit(ctx: RunContext, branch: str, title: str) -> None:
    repo, base = ctx.workspace, ctx.task_input.base_branch
    coder = ctx.run.outputs.get("coder_output.json", {})
    files = coder.get("files_changed", []) + coder.get("tests_written", [])

    current = await offload(git_ops.current_branch, repo)
    if not branch or current != branch or branch == base:
        raise DeliveryError(f"o workspace está na branch '{current}', e não na branch da tarefa '{branch}'")
    await offload(git_ops.stage, repo, files)
    ctx.log("s11", LogLevel.INFO, f'$ git commit -m "{title}"')
    ok, out = await offload(git_ops.commit_staged, repo, title)
    if not ok:
        raise DeliveryError(f"falha no commit: {out.strip()[:300]}")
    if await offload(git_ops.commits_ahead, repo, base) == 0:
        raise DeliveryError("nenhuma alteração para enviar — o Coder não mudou nenhum arquivo versionado")


async def _push(ctx: RunContext, branch: str) -> str:
    """Envia a branch e devolve o commit que ficou no topo dela."""
    ctx.log("s11", LogLevel.INFO, f"$ git push origin {branch}")
    before = await offload(git_ops.head_sha, ctx.workspace)
    ok, out = await retry_git(
        lambda: git_ops.push(ctx.workspace, branch),
        max_attempts=settings.max_retries,
        wait_s=settings.retry_git_wait_s,
        on_retry=lambda a, m, w: ctx.log(
            "s11", LogLevel.WARN,
            f"Push falhou (rede) — aguardando {w:.0f}s (tentativa {a}/{m})"),
    )
    if not ok:
        raise DeliveryError(f"falha no push: {out.strip()[:400]}")
    sha = await offload(git_ops.head_sha, ctx.workspace)
    if sha != before:
        ctx.log("s11", LogLevel.WARN, "A branch tinha commits novos no GitHub — incorporados à entrega")
    return sha


async def _pull_request(ctx: RunContext, branch: str, title: str) -> str:
    """URL do PR da tarefa, criando-o na primeira entrega."""
    existing = (ctx.run.outputs.get("pr_result.json") or {}).get("pr_url")
    if existing:
        ctx.log("s11", LogLevel.INFO, "PR já aberto — o push atualizou o PR existente")
        return existing
    outputs, base = ctx.run.outputs, ctx.task_input.base_branch
    body = (outputs.get("review_output.json", {}).get("pr_description")
            or outputs.get("coder_output.json", {}).get("pr_description") or title)
    ctx.log("s11", LogLevel.INFO, f'$ gh pr create --title "{title}" --base {base}')
    ok, url = await github.create_pr_with_retry(
        ctx.workspace, title, body, base, branch,
        max_attempts=4, wait_s=5.0,
        on_retry=lambda a, m, w: ctx.log(
            "s11", LogLevel.WARN,
            f"O GitHub ainda não processou o push — aguardando {w:.0f}s (tentativa {a}/{m})"),
    )
    if not ok:
        raise DeliveryError(f"falha ao criar PR: {url[:300]}")
    return url


@register("s11")
async def push_pr(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s11", StepStatus.RUNNING)
    branch = ctx.branch_name
    title = f"feat: {ctx.task_input.title}"
    try:
        if ctx.workspace is None:
            raise DeliveryError("o repositório clonado desta tarefa não existe mais")
        await _commit(ctx, branch, title)
        sha = await _push(ctx, branch)
        url = await _pull_request(ctx, branch, title)
    except DeliveryError as exc:
        ctx.log("s11", LogLevel.ERR, f"Entrega não enviada: {exc}")
        ctx.set_status("s11", StepStatus.ERROR)
        return STOP

    result = PrResult(task_id=ctx.run.task_id, pr_url=url, pr_number=github.pr_number_from_url(url),
                      branch_name=branch, commit_sha=sha)
    ctx.save_output("pr_result.json", json.loads(result.model_dump_json()))
    ctx.emit_run()
    ctx.log("s11", LogLevel.OK, f"PR pronto: {url}")
    ctx.set_status("s11", StepStatus.DONE)
    return CONTINUE
