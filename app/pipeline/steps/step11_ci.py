"""Task-11 · Fase Validação (s12) + Concluída (s13).

Depois do PR aberto (s11), a **Validação** acompanha o CI e o review no GitHub, sem ocupar
vaga de execução:

* **Ajuste pedido no PR** (review, comentário ou comentário em linha) → volta ao Analyst
  (GOTO s2), que atualiza a análise anterior em vez de recomeçar. Vale também para pedidos
  feitos com a run parada ou com o CI vermelho.
* **CI vermelho** sem pedido → a run para com erro.
* **APPROVED** ou **MERGED** → segue para a Concluída.
* **CLOSED** sem merge → a run para com erro e mantém o workspace.

A **Concluída** (s13) encerra a entrega; com ``ESTEIRA_AUTO_MERGE=1`` mescla o PR.
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from app.config import settings
from app.models import CiResult, LogLevel, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, STOP, RunContext, register
from app.pipeline.retry import retry_git
from app.processes import git_ops, github
from app.processes.runner import offload

CI_TIMEOUT_S = 20 * 60
FAILURES_TO_WARN = 3

# Etapas refeitas quando o PR pede ajuste (clone e Docker são reaproveitados).
REWORK_STEPS = ["s2", "s3", "s4", "s5", "s7", "s8", "s9", "s10", "s11", "s12"]


def _fail(ctx: RunContext, message: str) -> str:
    ctx.log("s12", LogLevel.ERR, message)
    ctx.set_status("s12", StepStatus.ERROR)
    return STOP


# ──────────────────────────── CI ────────────────────────────
def _bucket_to_status(check: dict) -> str:
    bucket = (check.get("bucket") or check.get("state") or "").lower()
    if bucket in ("pass", "success"):
        return "success"
    if bucket in ("fail", "failure", "cancel", "timed_out"):
        return "failure"
    if bucket in ("skipping", "skipped"):
        return "skipped"
    return "in_progress"


async def _wait_ci(ctx: RunContext, pr: dict) -> bool:
    """Acompanha o CI até terminar. Retorna False se algum check falhou."""
    waited = 0.0
    empty_polls = 0
    status = "pending"
    jobs: list[dict] = []
    ctx.log("s12", LogLevel.INFO, "Acompanhando o CI do PR...")
    while status == "pending" and waited < CI_TIMEOUT_S:
        checks = await offload(github.checks_status, ctx.workspace, pr["pr_number"])
        if checks:
            jobs = [{"name": c.get("name", "check"), "status": _bucket_to_status(c),
                     "log_url": c.get("link", "")} for c in checks]
            statuses = {j["status"] for j in jobs}
            if "failure" in statuses:
                status = "failure"
            elif statuses <= {"success", "skipped"}:
                status = "success"
        elif checks is not None:
            # Os checks levam alguns segundos para aparecer depois do push.
            empty_polls += 1
            if empty_polls >= 3:
                status = "success"
        if status == "pending":
            await asyncio.sleep(settings.ci_poll_interval)
            waited += settings.ci_poll_interval

    if status == "failure":
        for job in jobs:
            if job["status"] == "failure":
                ctx.log("s12", LogLevel.ERR, f"CI: {job['name']} falhou {job['log_url']}".rstrip())
    elif status == "pending":
        ctx.log("s12", LogLevel.WARN, "O CI não terminou em 20 minutos — seguindo para o review")
    elif jobs:
        ctx.log("s12", LogLevel.OK, f"CI aprovado — {len(jobs)} check(s)")
    else:
        ctx.log("s12", LogLevel.INFO, "O repositório não tem CI — seguindo para o review")

    result = CiResult(task_id=ctx.run.task_id, pr_number=pr["pr_number"], status=status,
                      jobs=jobs, run_url=pr["pr_url"] + "/checks")
    ctx.save_output("ci_result.json", json.loads(result.model_dump_json()))
    return status != "failure"


# ──────────────────────────── review ────────────────────────────
async def _start_round(ctx: RunContext, pr: dict, request: str, info: dict) -> str:
    """Registra o pedido do PR e reabre a esteira no Analyst (GOTO s2).

    O pedido só é dado como lido depois que há vaga e o workspace está em dia com o PR:
    se algo falhar antes disso, tentar de novo o encontra outra vez.
    """
    ctx.clear_extra("s12", "awaiting_review")
    ctx.log("s12", LogLevel.INFO, "Ajuste pedido no PR — voltando ao Analyst")
    await ctx.acquire_slot()
    ok, out = await retry_git(
        lambda: git_ops.sync_with_remote(
            ctx.workspace, pr["branch_name"], ctx.task_input.base_branch, pr["commit_sha"]),
        max_attempts=settings.max_retries,
        wait_s=settings.retry_git_wait_s,
        on_retry=lambda a, m, w: ctx.log(
            "s12", LogLevel.WARN, f"Fetch falhou (rede) — aguardando {w:.0f}s (tentativa {a}/{m})"),
    )
    if not ok:
        return _fail(ctx, f"Não foi possível atualizar o workspace com o PR: {out.strip()[:300]}")

    pr_feedback.register_round(ctx, request, pr_feedback.seen_ids(info))
    ctx.save_output("delta_task.json", {
        "task_id": ctx.run.task_id, "attempt": 1, "gaps": [request], "source": "pr_review"})
    for step_id in REWORK_STEPS:
        ctx.reset_step(step_id)
    return GOTO_PREFIX + "s2"


async def _react(ctx: RunContext, pr: dict, info: Optional[dict]) -> Optional[str]:
    """Age sobre a situação do PR. None = nada mudou, continuar acompanhando."""
    if info is None:
        return None
    if info["state"] == "MERGED":
        ctx.log("s12", LogLevel.OK, "PR mesclado.")
        ctx.set_status("s12", StepStatus.DONE)
        return CONTINUE
    if info["state"] == "CLOSED":
        return _fail(ctx, "O PR foi fechado sem merge. Reabra-o e tente de novo, ou exclua a tarefa.")
    if info["decision"] == "APPROVED":
        return None  # vale depois do CI, em _wait_review
    request = pr_feedback.pending_request(ctx, info)
    return await _start_round(ctx, pr, request, info) if request else None


async def _wait_review(ctx: RunContext, pr: dict) -> str:
    """Aguarda a decisão no GitHub, sem limite de tempo."""
    ctx.log("s12", LogLevel.INFO, "Aguardando review, comentário ou aprovação no PR...")
    ctx.set_extra("s12", {"awaiting_review": True})
    ctx.emit_run()
    failures = 0
    while True:
        info = await offload(github.review_decision, ctx.workspace, pr["pr_number"])
        if info is None:
            failures += 1
            if failures == FAILURES_TO_WARN:
                ctx.log("s12", LogLevel.WARN, "Sem resposta do GitHub — continuo tentando")
        else:
            if failures >= FAILURES_TO_WARN:
                ctx.log("s12", LogLevel.INFO, "Conexão com o GitHub restabelecida")
            failures = 0
            if info["decision"] == "APPROVED" and info["state"] == "OPEN":
                ctx.log("s12", LogLevel.OK, "PR aprovado no review.")
                ctx.set_status("s12", StepStatus.DONE)
                return CONTINUE
            signal = await _react(ctx, pr, info)
            if signal:
                return signal
        await asyncio.sleep(settings.ci_poll_interval)


@register("s12")
async def validar_pr(ctx: RunContext) -> Optional[str]:
    pr = ctx.run.outputs.get("pr_result.json")
    if not pr:
        ctx.set_status("s12", StepStatus.SKIPPED)
        return CONTINUE
    ctx.set_status("s12", StepStatus.RUNNING)
    if ctx.workspace is None:
        return _fail(ctx, "O repositório clonado desta tarefa não existe mais")
    ctx.release_slot()  # daqui em diante é só consulta ao GitHub

    async def check_pr() -> Optional[str]:
        return await _react(ctx, pr, await offload(github.review_decision, ctx.workspace, pr["pr_number"]))

    signal = await check_pr()  # pedidos feitos enquanto a run estava parada
    if signal:
        return signal
    if not await _wait_ci(ctx, pr):
        signal = await check_pr()
        if signal:
            return signal
        ctx.set_extra("s12", {"fail_badge": True})
        return _fail(ctx, "O CI falhou. Para a esteira corrigir, comente no PR o que ajustar e "
                          "clique em Tentar de novo.")
    return await _wait_review(ctx, pr)


@register("s13")
async def concluir(ctx: RunContext) -> Optional[str]:
    pr = ctx.run.outputs.get("pr_result.json")
    ctx.set_status("s13", StepStatus.RUNNING)

    if pr and settings.auto_merge and ctx.workspace is not None:
        ctx.log("s13", LogLevel.INFO, f"$ gh pr merge {pr['pr_number']} --merge")
        ok, out = await offload(github.merge_pr, ctx.workspace, pr["pr_number"])
        if ok:
            ctx.log("s13", LogLevel.OK, "PR mesclado.")
        else:
            ctx.log("s13", LogLevel.WARN, f"Merge não realizado: {out[:200]}")
    elif pr:
        ctx.log("s13", LogLevel.INFO, f"PR: {pr.get('pr_url', '')}")

    ctx.log("s13", LogLevel.OK, "Entrega concluída.")
    ctx.set_status("s13", StepStatus.DONE)
    return CONTINUE
