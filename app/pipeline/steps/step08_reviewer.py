"""Task-08 · Etapa ⑨ Analisar completude (Agent 4: Reviewer).

Sessão isolada: recebe analyst_output + coder_output + test_result. Decide:
* **Completo** → ``review_output.json`` e segue.
* **Com gaps** (e tentativas < máx) → ``delta_task.json`` e relança o Coder (GOTO s7).
* **3ª falha** → escala para o usuário (painel de erro, pipeline para).
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from app.config import settings
from app.models import DeltaTask, LogLevel, ReviewOutput, StepStatus
from app.pipeline.retry import retry_agent_call
from app.pipeline import pr_feedback
from app.pipeline.agents.base import (
    cognitive_base_path,
    extract_json,
    resolve_system_prompt,
    run_agent_async,
)
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, STOP, RunContext, register
from app.processes.runner import offload
from app.processes.git_ops import workspace_tree, read_changed_files

AGENT = "reviewer"


def _requirements(analyst: dict, ti_desc: str) -> list[str]:
    reqs = [c for c in analyst.get("constraints", []) if c and "nenhuma" not in c.lower()]
    if not reqs:
        reqs = [s.strip() for s in ti_desc.split(".") if s.strip()][:4]
    return reqs or ["Implementação conforme a descrição"]


async def _decide(ctx: RunContext, analyst: dict, coder: dict, test_result: dict) -> tuple[bool, list[str]]:
    tests_pass = test_result.get("status") == "pass"
    try:
        system = resolve_system_prompt(AGENT, getattr(ctx, "_agent_prompts", None))
        cognitive_base = getattr(ctx, "_cognitive_base", "")
        cb_section = (
            "\n\n## Contexto do projeto (base cognitiva)\n\n" + cognitive_base
            if cognitive_base else ""
        )
        tree_section = ""
        if ctx.workspace and ctx.workspace.exists():
            tree = workspace_tree(ctx.workspace)
            tree_section = f"\n\n## Estrutura real do repositório\n```\n{tree}\n```"
        # Task original para validação cruzada
        ti = ctx.task_input
        task_original = (
            "## Tarefa original (fonte primária — valide contra isto)\n"
            f"**Título:** {ti.title}\n"
            f"**Descrição:** {ti.description}\n"
        )

        # Plano aprovado
        plan = ctx.run.outputs.get("plan_output.json", {})
        plan_section = ""
        if plan:
            plan_section = (
                "\n\nplan_output.json:\n```json\n"
                + json.dumps(plan, ensure_ascii=False)
                + "\n```"
            )

        # Código real dos arquivos alterados
        code_section = ""
        changed = await offload(pr_feedback.delivered_files, ctx)
        if changed and ctx.workspace and ctx.workspace.exists():
            code_content = read_changed_files(ctx.workspace, changed)
            if code_content:
                code_section = (
                    "\n\n## Código real dos arquivos alterados\n"
                    "Arquivos alterados na branch (o coder_output cita só os da última "
                    "tentativa): " + ", ".join(changed) + "\n"
                    "Leia o código para verificar se a implementação atende à tarefa.\n\n"
                    + code_content
                )

        user = (
            task_original
            + pr_feedback.request_section(ctx)
            + "\nanalyst_output.json:\n```json\n" + json.dumps(analyst, ensure_ascii=False)
            + "\n```\ncoder_output.json:\n```json\n" + json.dumps(coder, ensure_ascii=False)
            + "\n```\ntest_result.json:\n```json\n" + json.dumps(test_result, ensure_ascii=False)
            + "\n```"
            + plan_section
            + code_section
            + tree_section + cb_section
            + "\nAvalie a completude confrontando com a TAREFA ORIGINAL"
            + (" somada aos ajustes solicitados no PR. O que foi pedido no PR é decisão do "
               "usuário e NÃO é gap, mesmo que contrarie a descrição original"
               if pr_feedback.rounds(ctx) else "")
            + ", não apenas com o analyst_output."
        )
        # Offload só da chamada bloqueante do CLI; as emissões (add_tokens/log)
        # ficam no event loop, pois a fila do SSE não é thread-safe.
        result = await retry_agent_call(
            lambda: run_agent_async(
                ctx.task_input.model, system, user,
                effort=ctx.task_input.effort, ctx=ctx,
            ),
            max_attempts=settings.max_retries,
            wait_s=settings.retry_wait_s,
            on_retry=lambda a, m, w: ctx.log(
                "s9", LogLevel.WARN,
                f"Rate limit/quota — aguardando {w:.0f}s (tentativa {a}/{m})",
            ),
        )
        ctx.add_tokens(result.total_tokens)
        data = extract_json(result.text) or {}
        complete = bool(data.get("complete")) and tests_pass
        gaps = [] if complete else (data.get("gaps") or (["Testes não passaram"] if not tests_pass else ["Gaps identificados"]))
        return complete, gaps
    except Exception as exc:
        ctx.log("s9", LogLevel.WARN, f"Falha no LLM do Reviewer ({exc}) — usando resultado dos testes")
        return tests_pass, ([] if tests_pass else [f"Testes falharam (reviewer indisponível: {exc})"])


@register("s9")
async def revisar(ctx: RunContext) -> Optional[str]:
    ctx.reset_step("s9")  # avaliação fresca a cada rodada
    attempt = getattr(ctx, "attempt", 1)
    retry_max = ctx.task_input.settings.retry_max
    ctx.set_status("s9", StepStatus.RUNNING)
    ctx.log("s9", LogLevel.INFO, "Comparando requisitos da tarefa vs. entregue...")

    analyst = ctx.run.outputs.get("analyst_output.json", {})
    coder = ctx.run.outputs.get("coder_output.json", {})
    test_result = ctx.run.outputs.get("test_result.json", {"status": "pass"})
    reqs = _requirements(analyst, ctx.task_input.description)

    complete, gaps = await _decide(ctx, analyst, coder, test_result)
    if complete:
        for r in reqs:
            ctx.log("s9", LogLevel.INFO, f"✓ {r}")
        ctx.log("s9", LogLevel.OK, "Completude: 100% — todos os requisitos entregues")
        verified = coder.get("files_changed", []) + coder.get("tests_written", [])
        review = ReviewOutput(
            task_id=ctx.run.task_id, complete=True, attempt=attempt, gaps=[],
            pr_description=coder.get("pr_description", ""), verified_files=verified,
            cognitive_base=cognitive_base_path(AGENT), task_ref=ctx.run.task_id,
        )
        ctx.save_output("review_output.json", json.loads(review.model_dump_json()))
        ctx.set_status("s9", StepStatus.DONE)
        return CONTINUE

    # Há gaps.
    for g in gaps:
        ctx.log("s9", LogLevel.WARN, f"Gap detectado: {g}")

    # Escalar cedo se nenhum teste rodou — retry não vai resolver (ex.: pré-requisito ausente).
    tests_run = test_result.get("tests_run", 0) or 0
    if attempt > 1 and tests_run == 0:
        ctx.log("s9", LogLevel.ERR,
                "Nenhum teste rodou em 2+ tentativas — provável bloqueio de pré-requisito. Escalando.")
        ctx.set_extra("s9", {"escalation": {"gaps": gaps, "reason": "zero_tests_on_retry"}})
        ctx.set_status("s9", StepStatus.ERROR)
        return STOP

    if attempt >= retry_max:
        # 3ª falha → escalada.
        ctx.log("s9", LogLevel.ERR, "Máximo de tentativas atingido — escalando para o usuário")
        ctx.set_extra("s9", {"escalation": {"gaps": gaps}})
        ctx.set_status("s9", StepStatus.ERROR)
        return STOP

    # Retry: gera delta_task.json e relança o Coder (sessão nova).
    new_attempt = attempt + 1
    delta = DeltaTask(
        task_id=ctx.run.task_id, attempt=new_attempt, gaps=gaps,
        files_to_revisit=coder.get("files_changed", []),
        original_plan_ref="plan_output.json", task_ref=ctx.run.task_id,
    )
    ctx.save_output("delta_task.json", json.loads(delta.model_dump_json()))
    ctx.log("s9", LogLevel.INFO, "Relançando Agent 3 com delta_task.json (sessão nova)")
    ctx.set_extra("s9", {
        "retry_badge": attempt,
        "retry_banner": {"attempt": attempt, "max": retry_max, "gaps": gaps},
    })
    ctx.set_status("s9", StepStatus.ERROR)

    # Prepara o retry e volta ao Coder.
    ctx.attempt = new_attempt  # type: ignore[attr-defined]
    ctx.delta = json.loads(delta.model_dump_json())  # type: ignore[attr-defined]
    ctx.reset_step("s7")
    ctx.reset_step("s8")
    return GOTO_PREFIX + "s7"
