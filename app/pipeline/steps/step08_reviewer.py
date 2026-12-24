"""Task-08 · Etapa ⑨ Analisar completude (Agent 4: Reviewer).

Sessão isolada: recebe a tarefa, o plano, o código entregue e o resultado dos testes. Decide:
* **Completo** → ``review_output.json`` e segue.
* **Com gaps** (e tentativas < máx) → ``delta_task.json`` e relança o Coder (GOTO s7).
* **Última tentativa** → escala para o usuário (a run para; retomar dá nova série ao Coder).

Se o Reviewer não responder, a etapa para com erro: uma entrega nunca é aprovada sem revisão.
"""
from __future__ import annotations

import json
from typing import Optional

from app.models import DeltaTask, LogLevel, ReviewOutput, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.agents.base import cognitive_base_path
from app.pipeline.agents.prompting import (
    attachments_section, call_agent, cognitive_base_section, tree_section,
)
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, STOP, RunContext, register
from app.processes import git_ops
from app.processes.runner import offload

AGENT = "reviewer"


def _requirements(analyst: dict, ti_desc: str) -> list[str]:
    reqs = [c for c in analyst.get("constraints", []) if c and "nenhuma" not in c.lower()]
    if not reqs:
        reqs = [s.strip() for s in ti_desc.split(".") if s.strip()][:4]
    return reqs or ["Implementação conforme a descrição"]


def _code_section(ctx: RunContext) -> str:
    if not ctx.workspace:
        return ""
    changed = pr_feedback.delivered_files(ctx)
    code = git_ops.read_files(ctx.workspace, changed)
    if not code:
        return ""
    return (
        "\n\n## Código real dos arquivos alterados\n"
        "Arquivos alterados na branch (o coder_output cita só os da última "
        "tentativa): " + ", ".join(changed) + "\n"
        "Leia o código para verificar se a implementação atende à tarefa.\n\n" + code
    )


def _prompt(ctx: RunContext) -> str:
    ti, outputs = ctx.task_input, ctx.run.outputs

    def artifact(name: str) -> str:
        return f"\n{name}:\n```json\n{json.dumps(outputs.get(name) or {}, ensure_ascii=False)}\n```"

    return (
        "## Tarefa original (fonte primária — valide contra isto)\n"
        f"**Título:** {ti.title}\n**Descrição:** {ti.description}\n"
        + pr_feedback.request_section(ctx)
        + attachments_section(ctx)
        + "".join(artifact(name) for name in (
            "analyst_output.json", "plan_output.json", "coder_output.json", "test_result.json"))
        + _code_section(ctx)
        + tree_section(ctx)
        + cognitive_base_section(ctx)
        + "\nAvalie a completude confrontando com a TAREFA ORIGINAL"
        + (" somada aos ajustes solicitados no PR. O que foi pedido no PR é decisão do "
           "usuário e NÃO é gap, mesmo que contrarie a descrição original"
           if pr_feedback.rounds(ctx) else "")
        + ", não apenas com o analyst_output."
    )


async def _review(ctx: RunContext, test_result: dict) -> list[str]:
    """Gaps da entrega; lista vazia = completa. Lança se não houve uma revisão de verdade."""
    data = await call_agent(ctx, "s9", AGENT, await offload(_prompt, ctx))
    if not isinstance(data.get("complete"), bool):
        raise RuntimeError("a resposta não disse se a entrega está completa")
    tests_pass = test_result.get("status") == "pass"
    if data["complete"] and tests_pass:
        return []
    gaps = data.get("gaps") or []
    gaps = [str(g) for g in (gaps if isinstance(gaps, list) else [gaps])]
    if not gaps and not tests_pass:
        gaps = test_result.get("errors") or ["Os testes não passaram"]
    if not gaps:
        raise RuntimeError("a entrega foi reprovada sem dizer o que falta")
    return gaps


def _escalate(ctx: RunContext, gaps: list[str], reason: str) -> str:
    ctx.log("s9", LogLevel.ERR, f"{reason} — escalando para o usuário. "
                                "Tentar de novo devolve estes gaps ao Coder.")
    ctx.set_extra("s9", {"escalation": {"gaps": gaps}})
    ctx.set_status("s9", StepStatus.ERROR)
    return STOP


@register("s9")
async def revisar(ctx: RunContext) -> Optional[str]:
    ctx.reset_step("s9")  # avaliação fresca a cada rodada
    attempt = ctx.attempt
    retry_max = max(1, ctx.task_input.settings.retry_max)
    ctx.set_status("s9", StepStatus.RUNNING)
    ctx.log("s9", LogLevel.INFO, "Comparando requisitos da tarefa vs. entregue...")

    coder = ctx.run.outputs.get("coder_output.json", {})
    test_result = ctx.run.outputs.get("test_result.json", {})
    try:
        gaps = await _review(ctx, test_result)
    except Exception as exc:
        ctx.log("s9", LogLevel.ERR, f"Falha no Reviewer ({exc}) — entrega não revisada")
        ctx.set_status("s9", StepStatus.ERROR)
        return STOP

    if not gaps:
        analyst = ctx.run.outputs.get("analyst_output.json", {})
        for r in _requirements(analyst, ctx.task_input.description):
            ctx.log("s9", LogLevel.INFO, f"✓ {r}")
        ctx.log("s9", LogLevel.OK, "Completude: 100% — todos os requisitos entregues")
        review = ReviewOutput(
            task_id=ctx.run.task_id, complete=True, attempt=attempt, gaps=[],
            pr_description=coder.get("pr_description", ""),
            verified_files=coder.get("files_changed", []) + coder.get("tests_written", []),
            cognitive_base=cognitive_base_path(AGENT), task_ref=ctx.run.task_id,
        )
        ctx.save_output("review_output.json", json.loads(review.model_dump_json()))
        ctx.set_status("s9", StepStatus.DONE)
        return CONTINUE

    for g in gaps:
        ctx.log("s9", LogLevel.WARN, f"Gap detectado: {g}")
    if attempt > 1 and test_result.get("env_error"):
        return _escalate(ctx, gaps, "O comando de teste não pôde ser executado em 2 tentativas")
    if attempt >= retry_max:
        return _escalate(ctx, gaps, "Máximo de tentativas atingido")

    # Retry: gera delta_task.json e relança o Coder (sessão nova).
    delta = DeltaTask(
        task_id=ctx.run.task_id, attempt=attempt + 1, gaps=gaps,
        files_to_revisit=coder.get("files_changed", []), task_ref=ctx.run.task_id,
    )
    ctx.save_output("delta_task.json", json.loads(delta.model_dump_json()))
    ctx.log("s9", LogLevel.INFO, "Relançando Agent 3 com delta_task.json (sessão nova)")
    ctx.set_extra("s9", {
        "retry_badge": attempt,
        "retry_banner": {"attempt": attempt, "max": retry_max, "gaps": gaps},
    })
    ctx.set_status("s9", StepStatus.ERROR)
    ctx.reset_step("s7", keep_logs=True)  # a nova execução do Coder aparece depois da anterior
    ctx.reset_step("s8")
    return GOTO_PREFIX + "s7"
