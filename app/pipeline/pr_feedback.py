"""Rodadas de ajuste pedidas no PR: o que o usuário pediu e o que já foi entregue.

Um pedido no PR reabre a esteira no Analyst. Os agentes recebem o pedido junto com
a análise, o plano e o código anteriores, para editar a entrega em vez de refazê-la.
"""
from __future__ import annotations

from app.pipeline.context import pr_feedback_to_md
from app.pipeline.engine import RunContext
from app.processes import git_ops

OUTPUT = "pr_feedback.json"
CONTEXT = "pr_feedback.md"


def rounds(ctx: RunContext) -> list[str]:
    return ctx.run.outputs.get(OUTPUT, {}).get("rounds", [])


def register_round(ctx: RunContext, feedback: str, seen: dict[str, int]) -> list[str]:
    """Registra um novo pedido. ``seen`` marca até onde o PR já foi lido."""
    all_rounds = [*rounds(ctx), feedback]
    ctx.save_output(OUTPUT, {
        "rounds": all_rounds,
        "seen": seen,
        "previous_analysis": ctx.read_context("analyst_context.md"),
        "previous_plan": ctx.read_context("planner_context.md"),
    })
    ctx.save_context(CONTEXT, pr_feedback_to_md(all_rounds))
    return all_rounds


def seen(ctx: RunContext) -> dict[str, int] | None:
    return ctx.run.outputs.get(OUTPUT, {}).get("seen")


def delivered_files(ctx: RunContext) -> list[str]:
    """Arquivos da entrega inteira, não só os da última tentativa do Coder."""
    coder = ctx.run.outputs.get("coder_output.json", {})
    files = coder.get("files_changed", []) + coder.get("tests_written", [])
    if ctx.workspace:
        files = files + git_ops.changed_files(ctx.workspace, ctx.task_input.base_branch)
    return list(dict.fromkeys(files))


def request_section(ctx: RunContext) -> str:
    """Pedidos do PR para o prompt; vazio quando não houve ajuste."""
    if not rounds(ctx):
        return ""
    return "\n\n" + pr_feedback_to_md(rounds(ctx))


def rework_section(ctx: RunContext, instructions: str) -> str:
    """Pedidos do PR + análise, plano e código já entregues; vazio fora de um ajuste."""
    if not rounds(ctx):
        return ""
    data = ctx.run.outputs[OUTPUT]
    code = ""
    if ctx.workspace and ctx.workspace.exists():
        code = git_ops.read_workspace_files(ctx.workspace, delivered_files(ctx))
    return (
        request_section(ctx)
        + "\n\n# MODO AJUSTE DE PR\n"
        "A tarefa já foi implementada e o PR está aberto. Atenda a rodada mais recente "
        "editando o que existe; NÃO recomece do zero.\n"
        + instructions
        + "\n\n## Análise anterior\n\n" + data["previous_analysis"]
        + "\n\n## Plano anterior (já implementado)\n\n" + data["previous_plan"]
        + ("\n\n## Código já entregue na branch\n\n" + code if code else "")
    )
