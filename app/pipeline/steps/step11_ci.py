"""Task-11 · Fase Validação (s12) + Concluída (s13).

Depois do PR aberto (s11), a **Validação** monitora o CI e aguarda a decisão de
review do PR no GitHub:

* **CI vermelho** → ❌ validação interrompida (run ERROR).
* **Ajuste pedido no PR** (review ou comentário) → volta ao Analyst (GOTO s2), que
  atualiza a análise anterior em vez de recomeçar.
* **APPROVED** (ou aguardo encerrado) → ✅ segue para a Concluída.

A **Concluída** (s13) encerra a entrega; com ``ESTEIRA_AUTO_MERGE=1`` mescla o PR.
Monitora CI real e aguarda review no GitHub.
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from app.config import settings
from app.models import CiResult, LogLevel, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, STOP, RunContext, register
from app.processes.runner import offload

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
        checks = await offload(github.checks_status, ctx.workspace, number)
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


# Etapas refeitas quando o PR pede ajuste (clone e Docker são reaproveitados).
REWORK_STEPS = ["s2", "s3", "s4", "s5", "s7", "s8", "s9", "s10", "s11", "s12"]


def _restart_from_review(ctx: RunContext, feedback: str, info: dict) -> str:
    """Registra o pedido do PR e reabre a esteira no Analyst (GOTO s2)."""
    pr_feedback.register_round(ctx, feedback, {
        "reviews": len(info.get("reviews") or []),
        "comments": len(info.get("comments") or []),
    })
    delta = {"task_id": ctx.run.task_id, "attempt": 1,
             "gaps": [feedback], "source": "pr_review"}
    ctx.save_output("delta_task.json", delta)
    ctx.attempt = 1                     # type: ignore[attr-defined]
    ctx.delta = delta                   # type: ignore[attr-defined]
    for step_id in REWORK_STEPS:
        ctx.reset_step(step_id)
    return GOTO_PREFIX + "s2"


def _requested_changes(info: dict, baseline: dict, handled_before: bool) -> str:
    """Texto do que foi pedido no PR desde ``baseline``; vazio se nada novo.

    O GitHub mantém CHANGES_REQUESTED até um novo review. Depois de uma rodada já
    tratada, só um review novo conta — senão o mesmo pedido se repetiria sem fim.
    """
    from app.processes import github

    reviews = info.get("reviews") or []
    comments = info.get("comments") or []
    new_reviews = reviews[baseline["reviews"]:]
    new_comments = comments[baseline["comments"]:]
    bodies = [e["body"].strip() for e in [*new_reviews, *new_comments] if e.get("body", "").strip()]
    if bodies:
        return "\n\n".join(bodies)

    if handled_before:
        requested = any(r.get("state") == "CHANGES_REQUESTED" for r in new_reviews)
        return "Ajustes solicitados no review do PR." if requested else ""
    if info["decision"] == "CHANGES_REQUESTED":
        return (github.latest_change_request(reviews, comments)
                or "Ajustes solicitados no review do PR.")
    return ""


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
    handled = pr_feedback.seen(ctx)
    baseline = handled or initial_counts
    consecutive_failures = 0
    ctx.log("s12", LogLevel.INFO, "Aguardando review, comentário ou aprovação no PR...")
    while True:
        info = await offload(github.review_decision, ctx.workspace, number)
        if info is None:
            consecutive_failures += 1
            if consecutive_failures >= 3:
                ctx.log("s12", LogLevel.WARN,
                        f"gh pr view falhou {consecutive_failures}x seguidas — verificando via API direta...")
                owner, repo = github.owner_repo(ctx.task_input.repo_url)
                from app.processes.git_ops import run_cmd
                code, out = await offload(
                    run_cmd, [github._gh_path(), "api", f"repos/{owner}/{repo}/pulls/{number}",
                     "--jq", ".state"])
                if code == 0:
                    api_state = out.strip().upper()
                    if api_state == "CLOSED":
                        from app.processes.git_ops import run_cmd as _rc
                        code2, out2 = await offload(
                            _rc, [github._gh_path(), "api", f"repos/{owner}/{repo}/pulls/{number}",
                             "--jq", ".merged"])
                        if code2 == 0 and out2.strip() == "true":
                            api_state = "MERGED"
                    if api_state in ("MERGED", "CLOSED"):
                        ctx.log("s12", LogLevel.OK, f"PR {api_state.lower()} (detectado via API).")
                        ctx.set_status("s12", StepStatus.DONE)
                        return CONTINUE
            await asyncio.sleep(interval)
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

        if baseline is None:
            baseline = {"reviews": len(info["reviews"]), "comments": len(info["comments"])}
        feedback = _requested_changes(info, baseline, handled_before=handled is not None)
        if feedback:
            return _restart_from_review(ctx, feedback, info)

        await asyncio.sleep(interval)


@register("s12")
async def validar_pr(ctx: RunContext) -> Optional[str]:
    pr = ctx.run.outputs.get("pr_result.json")
    if not pr:
        ctx.set_status("s12", StepStatus.SKIPPED)
        return CONTINUE
    ctx.set_status("s12", StepStatus.RUNNING)

    initial_counts: Optional[dict] = None
    from app.processes import github as _gh
    info = await offload(_gh.review_decision, ctx.workspace, pr["pr_number"])
    if info:
        initial_counts = {
            "reviews": len(info.get("reviews") or []),
            "comments": len(info.get("comments") or []),
        }

    if ctx.workspace is None:
        ctx.log("s12", LogLevel.ERR, "Workspace não disponível — CI não pode ser monitorado")
        ctx.set_status("s12", StepStatus.ERROR)
        return STOP
    ci_ok = await _ci_real(ctx, pr)
    if not ci_ok:
        ctx.log("s12", LogLevel.ERR, "CI falhou — validação interrompida.")
        ctx.set_extra("s12", {"fail_badge": True})
        ctx.set_status("s12", StepStatus.ERROR)
        return STOP

    return await _await_review_real(ctx, pr, initial_counts)


@register("s13")
async def concluir(ctx: RunContext) -> Optional[str]:
    pr = ctx.run.outputs.get("pr_result.json")
    ctx.set_status("s13", StepStatus.RUNNING)

    if settings.execute and ctx.workspace is not None and pr and settings.auto_merge:
        from app.processes import github
        ctx.log("s13", LogLevel.INFO, f"$ gh pr merge {pr['pr_number']} --merge")
        ok, out = await offload(github.merge_pr, ctx.workspace, pr["pr_number"])
        if ok:
            ctx.log("s13", LogLevel.OK, "PR mesclado.")
        else:
            ctx.log("s13", LogLevel.WARN, f"Merge não realizado: {out[:200]}")
    elif pr:
        ctx.log("s13", LogLevel.INFO, f"PR pronto para merge: {pr.get('pr_url', '')}")

    ctx.log("s13", LogLevel.OK, "Entrega concluída.")
    ctx.set_status("s13", StepStatus.DONE)
    return CONTINUE
