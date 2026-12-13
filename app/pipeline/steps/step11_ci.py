"""Task-11 · CI Monitor + Desfecho (Feature de UI, pós-pipeline).

Não é um agente nem uma etapa do pipeline de agentes: roda após a abertura do PR
(task-10), monitora os checks de CI do GitHub e decide o desfecho final:

* **CI verde** → ✅ entrega concluída (run DONE).
* **CI falhou** → ❌ card de erro + run ERROR.

Modo real: polling via ``gh pr checks``. Modo simulado: jobs progridem
wait → run → done em sequência.
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from app.config import settings
from app.models import CiResult, StepStatus
from app.pipeline.engine import CONTINUE, STOP, RunContext, register_post_hook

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


async def _monitor_sim(ctx: RunContext, pr: dict) -> Optional[str]:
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
        # Demo de falha: o job 'test' falha quando ESTEIRA_CI_FAIL=1.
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

    status = "failure" if failed else "success"
    if not failed:
        emit(status="success")  # desfecho final: CI verde
    result = CiResult(
        task_id=ctx.run.task_id, pr_number=pr["pr_number"], status=status,
        jobs=[{"name": j["name"], "status": j["status"], "duration_s": j["duration_s"]} for j in jobs],
        run_url=pr_url + "/checks",
    )
    ctx.save_output("ci_result.json", json.loads(result.model_dump_json()))
    return STOP if failed else CONTINUE


async def _monitor_real(ctx: RunContext, pr: dict) -> Optional[str]:
    from app.processes import github

    branch, pr_url, number = pr["branch_name"], pr["pr_url"], pr["pr_number"]
    deadline = 60 * 20  # 20 min
    waited = 0.0
    final = "pending"
    jobs: list[dict] = [{"name": n, "status": "wait", "duration_s": 0} for n in JOB_NAMES]

    while waited < deadline:
        checks = github.checks_status(ctx.workspace, number)
        if checks:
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
        ci = {"branch_name": branch, "pr_url": pr_url, "status": final, "jobs": jobs}
        ctx.emit_ci(ci)
        if final in ("success", "failure"):
            break
        await asyncio.sleep(settings.ci_poll_interval)
        waited += settings.ci_poll_interval

    result = CiResult(task_id=ctx.run.task_id, pr_number=number, status=final,
                      jobs=jobs, run_url=pr_url + "/checks")
    ctx.save_output("ci_result.json", json.loads(result.model_dump_json()))
    return STOP if final == "failure" else CONTINUE


@register_post_hook
async def monitorar_ci(ctx: RunContext) -> Optional[str]:
    pr = ctx.run.outputs.get("pr_result.json")
    if not pr:
        return CONTINUE
    if settings.execute and ctx.workspace is not None:
        return await _monitor_real(ctx, pr)
    return await _monitor_sim(ctx, pr)
