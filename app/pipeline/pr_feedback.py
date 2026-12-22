"""Rodadas de ajuste pedidas no PR: o que o usuário pediu e o que já foi entregue.

Um pedido no PR reabre a esteira no Analyst. Os agentes recebem o pedido junto com
a análise, o plano e o código anteriores, para editar a entrega em vez de refazê-la.
"""
from __future__ import annotations

from typing import Any, Iterator

from app.pipeline.context import pr_feedback_to_md
from app.pipeline.engine import RunContext
from app.processes import git_ops

OUTPUT = "pr_feedback.json"
CONTEXT = "pr_feedback.md"

_KINDS = ("reviews", "comments", "inline")
_NOT_A_REQUEST = ("APPROVED", "DISMISSED")


# ──────────────────────────── ler pedidos do PR ────────────────────────────
def _entries(info: dict) -> Iterator[tuple[str, int, dict[str, Any]]]:
    """Tudo o que foi publicado no PR. Um review ainda em rascunho não conta."""
    for kind in _KINDS:
        for index, entry in enumerate(info.get(kind) or []):
            if entry.get("state") != "PENDING":
                yield kind, index, entry


def seen_ids(info: dict) -> dict[str, list[str]]:
    return {"ids": [entry["id"] for _, _, entry in _entries(info)]}


def _is_seen(seen: dict[str, Any], kind: str, index: int, entry: dict[str, Any]) -> bool:
    if "ids" in seen:
        return entry["id"] in seen["ids"]
    return index < seen.get(kind, 0)  # runs antigas guardavam só a quantidade lida


def pending_request(ctx: RunContext, info: dict) -> str:
    """O que foi pedido no PR e ainda não virou rodada; vazio se não há nada novo.

    Só contam pedidos de quem participa do repositório: o texto vira instrução para
    os agentes, e um robô de revisão comentando a cada push reabriria a esteira sem fim.
    """
    seen = ctx.run.outputs.get(OUTPUT, {}).get("seen", {})
    parts: list[str] = []
    changes_requested = False
    for kind, index, entry in _entries(info):
        if not entry["trusted"] or entry["state"] in _NOT_A_REQUEST or _is_seen(seen, kind, index, entry):
            continue
        changes_requested |= entry["state"] == "CHANGES_REQUESTED"
        body = entry["body"].strip()
        if not body:
            continue
        if kind == "inline":
            where = f"`{entry['path']}`" + (f", linha {entry['line']}" if entry.get("line") else "")
            body = f"Em {where}: {body}"
        parts.append(body)
    if not parts and changes_requested:
        return "Ajustes solicitados no review do PR."
    return "\n\n".join(parts)


# ──────────────────────────── rodadas ────────────────────────────
def rounds(ctx: RunContext) -> list[str]:
    return ctx.run.outputs.get(OUTPUT, {}).get("rounds", [])


def register_round(ctx: RunContext, feedback: str, seen: dict[str, Any]) -> None:
    """Registra um novo pedido. ``seen`` marca o que já foi lido no PR."""
    all_rounds = [*rounds(ctx), feedback]
    ctx.save_output(OUTPUT, {
        "rounds": all_rounds,
        "seen": seen,
        "previous_analysis": ctx.read_context("analyst_context.md"),
        "previous_plan": ctx.read_context("planner_context.md"),
    })
    ctx.save_context(CONTEXT, pr_feedback_to_md(all_rounds))


# ──────────────────────────── trechos dos prompts ────────────────────────────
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
        code = git_ops.read_files(ctx.workspace, delivered_files(ctx))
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
