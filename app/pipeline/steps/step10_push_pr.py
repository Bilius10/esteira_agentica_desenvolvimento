"""Task-10 · Etapa ⑪ Push + criar Pull Request (Processo — sem LLM).

Comita, faz push e abre o PR no GitHub com a descrição do Reviewer. Produz
``pr_result.json`` e inicializa o painel de CI (jobs em espera) para a task-11.
"""
from __future__ import annotations

import hashlib
import json
from typing import Optional

from app.config import settings
from app.models import LogLevel, PrResult, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.pipeline.retry import retry_git
from app.processes import git_ops, github
from app.processes.runner import offload


def _commit_message(ctx: RunContext) -> str:
    return f"feat: {ctx.task_input.title}"



@register("s11")
async def push_pr(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s11", StepStatus.RUNNING)
    plan = ctx.run.outputs.get("plan_output.json", {})
    review = ctx.run.outputs.get("review_output.json", {})
    coder = ctx.run.outputs.get("coder_output.json", {})
    branch = getattr(ctx, "branch_name", None) or plan.get("branch_name") or "feat/mudanca"
    files = coder.get("files_changed", []) + coder.get("tests_written", [])
    title = _commit_message(ctx)
    body = review.get("pr_description") or coder.get("pr_description") or title
    base = ctx.task_input.base_branch

    if settings.execute and ctx.workspace is not None:
        # Diagnóstico: branch atual e arquivos pendentes antes de commitar
        _, cur_branch = await offload(git_ops.run_cmd, ["git", "-C", str(ctx.workspace), "branch", "--show-current"])
        _, status_out = await offload(git_ops.run_cmd, ["git", "-C", str(ctx.workspace), "status", "--short"])
        ctx.log("s11", LogLevel.INFO, f"[diag] branch atual: {cur_branch.strip()}")
        ctx.log("s11", LogLevel.INFO, f"[diag] git status: {status_out.strip()[:300] or '(nada pendente)'}")

        ctx.log("s11", LogLevel.INFO, "$ git add -A")
        ctx.log("s11", LogLevel.INFO, f'$ git commit -m "{title}"')
        ok, out = await offload(git_ops.add_commit, ctx.workspace, [], title)
        if not ok:
            existing = ctx.run.outputs.get("pr_result.json")
            if "nothing to commit" in out.lower() and existing and existing.get("pr_url"):
                ctx.log("s11", LogLevel.INFO,
                        "Nenhuma alteração nova — PR já contém as mudanças anteriores.")
                ctx.save_output("pr_result.json", existing)
                ctx.set_status("s11", StepStatus.DONE)
                return CONTINUE
            if "nothing to commit" in out.lower():
                ctx.log("s11", LogLevel.ERR,
                        "Nenhuma alteração encontrada para commitar — verifique se o Coder escreveu os arquivos no workspace correto.")
            else:
                ctx.log("s11", LogLevel.ERR, f"Falha no commit: {out.strip()[:200]}")
            ctx.set_status("s11", StepStatus.ERROR)
            return STOP
        _, log_out = await offload(git_ops.run_cmd, ["git", "-C", str(ctx.workspace), "log", "--oneline", "-3"])
        ctx.log("s11", LogLevel.INFO, f"[diag] git log: {log_out.strip()}")
        sha = await offload(git_ops.head_sha, ctx.workspace)
        ctx.log("s11", LogLevel.INFO, f"$ git push origin {branch}")
        pok, pout = await retry_git(
            lambda: git_ops.push(ctx.workspace, branch),
            max_attempts=settings.max_retries,
            wait_s=settings.retry_git_wait_s,
            on_retry=lambda a, m, w: ctx.log(
                "s11", LogLevel.WARN,
                f"Push falhou (rede) — aguardando {w:.0f}s (tentativa {a}/{m})",
            ),
        )
        if not pok:
            ctx.log("s11", LogLevel.ERR, f"Falha no push: {pout.strip()[:200]}")
            ctx.set_status("s11", StepStatus.ERROR)
            return STOP
        existing = ctx.run.outputs.get("pr_result.json")
        if existing and existing.get("pr_url"):
            # Retry (ex.: ajustes de review) — o push já atualizou o PR aberto.
            ctx.log("s11", LogLevel.INFO, "PR já aberto — push atualizou o PR existente.")
            result = PrResult(task_id=ctx.run.task_id, pr_url=existing["pr_url"],
                              pr_number=existing["pr_number"],
                              branch_name=branch, commit_sha=sha)
        else:
            ctx.log("s11", LogLevel.INFO, f'$ gh pr create --title "{title}" --base {base}')
            prok, url = await github.create_pr_with_retry(
                ctx.workspace, title, body, base, branch,
                max_attempts=4, wait_s=5.0,
                on_retry=lambda a, m, w: ctx.log(
                    "s11", LogLevel.WARN,
                    f"PR create falhou (race condition pós-push) — aguardando {w:.0f}s (tentativa {a}/{m})",
                ),
            )
            if not prok:
                ctx.log("s11", LogLevel.ERR, f"Falha ao criar PR: {url[:200]}")
                ctx.set_status("s11", StepStatus.ERROR)
                return STOP
            result = PrResult(task_id=ctx.run.task_id, pr_url=url,
                              pr_number=github.pr_number_from_url(url),
                              branch_name=branch, commit_sha=sha)
    else:
        ctx.log("s11", LogLevel.ERR, "Workspace não disponível — push/PR não pode ser executado")
        ctx.set_status("s11", StepStatus.ERROR)
        return STOP

    ctx.save_output("pr_result.json", json.loads(result.model_dump_json()))
    ctx.emit_run()
    ctx.log("s11", LogLevel.OK, f"PR criado: {result.pr_url}")
    ctx.set_status("s11", StepStatus.DONE)

    # Inicializa o painel de CI (jobs em espera) — alimenta a task-11.
    ctx.emit_ci({
        "branch_name": branch,
        "pr_url": result.pr_url,
        "status": "pending",
        "jobs": [
            {"name": "build", "status": "wait", "duration_s": 0},
            {"name": "test", "status": "wait", "duration_s": 0},
            {"name": "lint", "status": "wait", "duration_s": 0},
        ],
    })
    return CONTINUE
