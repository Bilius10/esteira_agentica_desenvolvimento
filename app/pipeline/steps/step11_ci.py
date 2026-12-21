"""Task-11 · Fase Validação (s12) + Concluída (s13).

Depois do PR aberto (s11), a **Validação** monitora o CI e aguarda a decisão de
review do PR no GitHub:

* **CI vermelho** → ❌ validação interrompida (run ERROR).
* **CHANGES_REQUESTED** → pega o texto do review e relança o Agente (GOTO s7).
* **APPROVED** (ou aguardo encerrado) → ✅ segue para a Concluída.

A **Concluída** (s13) encerra a entrega; com ``ESTEIRA_AUTO_MERGE=1`` mescla o PR.
Modo simulado: o CI progride wait→run→done e o review é auto-aprovado.
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from app.config import settings
from app.models import CiResult, LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, STOP, RunContext, register

JOB_NAMES = ["build", "test", "lint"]


def _bucket_to_status(check: dict) -> str:
    bucket = (check.get("bucket") or check.get("state") or "").lower()
    if bucket in ("pass", "success"):
        return "success"
    if bucket in ("fail", "failure", "cancel", "timed_out"):
        return "failure"
    if bucket in ("skipping", "skipped"):
        return "skipped"
    return "in_progress"


async def _ci_sim(ctx: RunContext, pr: dict) -> bool:
    """Roda o CI simulado, emitindo eventos. Retorna True se passou."""
    branch, pr_url = pr["branch_name"], pr["pr_url"]
    jobs = [{"name": n, "status": "wait", "duration_s": 0} for n in JOB_NAMES]

    def emit(status="pending", error=None):
        ci = {"branch_name": branch, "pr_url": pr_url, "status": status, "jobs": jobs}
        if error:
            ci["error"] = error
        ctx.emit_ci(ci)

    emit()
    failed = False
    for i, job in enumerate(jobs):
        job["status"] = "in_progress"
        emit()
        await asyncio.sleep(0.4)
        if settings.force_ci_fail and job["name"] == "test":
            job["status"] = "failure"
            job["duration_s"] = 7
            failed = True
            emit(status="failure", error={
                "job": job["name"],
                "log": "AssertionError: expected 200 but got 401\n  at test/auth.test.ts:42",
            })
            break
        job["status"] = "success"
        job["duration_s"] = 5 + i * 3
        emit()

    if not failed:
        emit(status="success")
    result = CiResult(
        task_id=ctx.run.task_id, pr_number=pr["pr_number"],
        status="failure" if failed else "success",
        jobs=[{"name": j["name"], "status": j["status"], "duration_s": j["duration_s"]} for j in jobs],
        run_url=pr_url + "/checks",
    )
    ctx.save_output("ci_result.json", json.loads(result.model_dump_json()))
    return not failed


async def _ci_real(ctx: RunContext, pr: dict) -> bool:
    """Monitora o CI real até verde/vermelho. Retorna True se não falhou."""
    from app.processes import github

    branch, pr_url, number = pr["branch_name"], pr["pr_url"], pr["pr_number"]
    deadline = 60 * 20  # 20 min
    waited = 0.0
    final = "pending"
    no_checks_count = 0
    jobs: list[dict] = [{"name": n, "status": "wait", "duration_s": 0} for n in JOB_NAMES]

    while waited < deadline:
        checks = github.checks_status(ctx.workspace, number)
        if checks:
            no_checks_count = 0
            jobs = [{
                "name": c.get("name", "check"),
                "status": _bucket_to_status(c),
                "duration_s": 0,
            } for c in checks]
            statuses = {j["status"] for j in jobs}
            if "failure" in statuses:
                final = "failure"
            elif statuses and statuses <= {"success", "skipped"}:
                final = "success"
            else:
                final = "pending"
        else:
            no_checks_count += 1
            if no_checks_count >= 3:
                ctx.log("s12", LogLevel.INFO,
                        "Nenhum check de CI detectado no repositório — prosseguindo sem CI.")
                final = "success"
                jobs = []
                break
        ctx.emit_ci({"branch_name": branch, "pr_url": pr_url, "status": final, "jobs": jobs})
        if final in ("success", "failure"):
            break
        await asyncio.sleep(settings.ci_poll_interval)
        waited += settings.ci_poll_interval

    result = CiResult(task_id=ctx.run.task_id, pr_number=number, status=final,
                      jobs=jobs, run_url=pr_url + "/checks")
    ctx.save_output("ci_result.json", json.loads(result.model_dump_json()))
    return final != "failure"


def _retry_from_review(ctx: RunContext, body: str) -> Optional[str]:
    """Monta o delta a partir do review e relança o Agente (GOTO s7)."""
    retry_max = ctx.task_input.settings.retry_max
    attempt = getattr(ctx, "attempt", 1)
    if attempt >= retry_max:
        ctx.log("s12", LogLevel.ERR,
                f"PR reprovado e limite de tentativas ({retry_max}) atingido.")
        ctx.set_extra("s12", {"fail_badge": True})
        ctx.set_status("s12", StepStatus.ERROR)
        return STOP

    new_attempt = attempt + 1
    gap = body.strip() or "Ajustes solicitados no review do PR."
    ctx.log("s12", LogLevel.WARN, "PR reprovado (CHANGES_REQUESTED) — relançando o Agente.")
    for line in gap.splitlines():
        if line.strip():
            ctx.log("s12", LogLevel.INFO, f"Ajuste do review: {line.strip()[:160]}")
    delta = {"task_id": ctx.run.task_id, "attempt": new_attempt,
             "gaps": [gap], "source": "pr_review"}
    ctx.save_output("delta_task.json", delta)
    ctx.attempt = new_attempt           # type: ignore[attr-defined]
    ctx.delta = delta                   # type: ignore[attr-defined]
    ctx.set_extra("s12", {"retry_badge": attempt})
    ctx.set_status("s12", StepStatus.DONE)
    return GOTO_PREFIX + "s7"


async def _await_review_real(
    ctx: RunContext, pr: dict,
    initial_counts: Optional[dict] = None,
) -> Optional[str]:
    """Aguarda a decisão de review do PR no GitHub.

    Reage a: APPROVED, CHANGES_REQUESTED, MERGED, CLOSED, e também comentários
    simples (COMMENTED review ou PR comment) — cobre o caso do próprio autor do
    PR, que não pode usar Request Changes no GitHub.

    ``initial_counts`` (capturado antes do CI) serve de baseline para detectar
    comentários novos — assim comentários feitos *durante* o CI não são perdidos.
    """
    from app.processes import github

    number = pr["pr_number"]
    waited = 0.0
    interval = max(1.0, settings.ci_poll_interval)
    initial_review_count: Optional[int] = (
        initial_counts["reviews"] if initial_counts else None
    )
    initial_comment_count: Optional[int] = (
        initial_counts["comments"] if initial_counts else None
    )
    consecutive_failures = 0
    ctx.log("s12", LogLevel.INFO, "Aguardando review, comentário ou aprovação no PR...")
    while waited < settings.review_timeout:
        info = github.review_decision(ctx.workspace, number)
        if info is None:
            consecutive_failures += 1
            if consecutive_failures >= 3:
                ctx.log("s12", LogLevel.WARN,
                        f"gh pr view falhou {consecutive_failures}x seguidas — verificando via API direta...")
                owner, repo = github.owner_repo(ctx.task_input.repo_url)
                from app.processes.git_ops import run_cmd
                code, out = run_cmd(
                    [github._gh_path(), "api", f"repos/{owner}/{repo}/pulls/{number}",
                     "--jq", ".state"])
                if code == 0:
                    api_state = out.strip().upper()
                    if api_state == "CLOSED":
                        from app.processes.git_ops import run_cmd as _rc
                        code2, out2 = _rc(
                            [github._gh_path(), "api", f"repos/{owner}/{repo}/pulls/{number}",
                             "--jq", ".merged"])
                        if code2 == 0 and out2.strip() == "true":
                            api_state = "MERGED"
                    if api_state in ("MERGED", "CLOSED"):
                        ctx.log("s12", LogLevel.OK, f"PR {api_state.lower()} (detectado via API).")
                        ctx.set_status("s12", StepStatus.DONE)
                        return CONTINUE
            await asyncio.sleep(interval)
            waited += interval
            continue
        consecutive_failures = 0

        if info["state"] in ("MERGED", "CLOSED"):
            ctx.log("s12", LogLevel.OK, f"PR {info['state'].lower()}.")
            ctx.set_status("s12", StepStatus.DONE)
            return CONTINUE
        if info["decision"] == "APPROVED":
            ctx.log("s12", LogLevel.OK, "PR aprovado no review.")
            ctx.set_status("s12", StepStatus.DONE)
            return CONTINUE
        if info["decision"] == "CHANGES_REQUESTED":
            return _retry_from_review(
                ctx, github.latest_change_request(info["reviews"], info.get("comments")))

        reviews = info.get("reviews") or []
        comments = info.get("comments") or []
        if initial_review_count is None:
            initial_review_count = len(reviews)
            initial_comment_count = len(comments)
        else:
            new_reviews = reviews[initial_review_count:]
            new_comments = comments[initial_comment_count:]
            feedback = ""
            for r in reversed(new_reviews):
                if r.get("body", "").strip():
                    feedback = r["body"].strip()
                    break
            if not feedback:
                for c in reversed(new_comments):
                    if c.get("body", "").strip():
                        feedback = c["body"].strip()
                        break
            if feedback:
                ctx.log("s12", LogLevel.INFO,
                        "Comentário detectado no PR — tratando como pedido de ajuste.")
                return _retry_from_review(ctx, feedback)

        await asyncio.sleep(interval)
        waited += interval

    ctx.log("s12", LogLevel.WARN, "Aguardo de review encerrado sem decisão — prosseguindo.")
    ctx.set_status("s12", StepStatus.DONE)
    return CONTINUE


@register("s12")
async def validar_pr(ctx: RunContext) -> Optional[str]:
    pr = ctx.run.outputs.get("pr_result.json")
    if not pr:
        ctx.set_status("s12", StepStatus.SKIPPED)
        return CONTINUE
    ctx.set_status("s12", StepStatus.RUNNING)

    initial_counts: Optional[dict] = None
    if settings.execute and ctx.workspace is not None:
        from app.processes import github as _gh
        info = _gh.review_decision(ctx.workspace, pr["pr_number"])
        if info:
            initial_counts = {
                "reviews": len(info.get("reviews") or []),
                "comments": len(info.get("comments") or []),
            }

    ci_ok = await (_ci_real(ctx, pr) if (settings.execute and ctx.workspace is not None)
                   else _ci_sim(ctx, pr))
    if not ci_ok:
        ctx.log("s12", LogLevel.ERR, "CI falhou — validação interrompida.")
        ctx.set_extra("s12", {"fail_badge": True})
        ctx.set_status("s12", StepStatus.ERROR)
        return STOP

    if settings.execute and ctx.workspace is not None:
        return await _await_review_real(ctx, pr, initial_counts)

    # Simulado: review auto-aprovado para a demo concluir.
    ctx.log("s12", LogLevel.OK, "PR aprovado (simulado).")
    ctx.set_status("s12", StepStatus.DONE)
    return CONTINUE


@register("s13")
async def concluir(ctx: RunContext) -> Optional[str]:
    pr = ctx.run.outputs.get("pr_result.json")
    ctx.set_status("s13", StepStatus.RUNNING)

    if settings.execute and ctx.workspace is not None and pr and settings.auto_merge:
        from app.processes import github
        ctx.log("s13", LogLevel.INFO, f"$ gh pr merge {pr['pr_number']} --merge")
        ok, out = github.merge_pr(ctx.workspace, pr["pr_number"])
        if ok:
            ctx.log("s13", LogLevel.OK, "PR mesclado.")
        else:
            ctx.log("s13", LogLevel.WARN, f"Merge não realizado: {out[:200]}")
    elif pr:
        ctx.log("s13", LogLevel.INFO, f"PR pronto para merge: {pr.get('pr_url', '')}")

    ctx.log("s13", LogLevel.OK, "Entrega concluída.")
    ctx.set_status("s13", StepStatus.DONE)
    return CONTINUE
