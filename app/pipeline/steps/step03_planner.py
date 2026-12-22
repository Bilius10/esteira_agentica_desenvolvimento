"""Task-03 · Etapa ④ Planejamento (Agent 2: Planner).

Sessão isolada: recebe o conteúdo do ``analyst_context.md`` (injetado no prompt,
com o nome do arquivo de origem) + base cognitiva própria e produz o
``planner_context.md``.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Optional

from app.config import settings
from app.models import LogLevel, PlanOutput, PlanStep, StepStatus
from app.pipeline.retry import retry_agent_call
from app.pipeline.agents.base import (
    cognitive_base_path,
    estimate_tokens,
    extract_json,
    is_simulated,
    resolve_system_prompt,
    run_agent,
)
from app.pipeline.context import planner_to_md
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes.git_ops import workspace_tree

AGENT = "planner"


def slugify(text: str, maxlen: int = 40) -> str:
    text = text.lower()
    text = re.sub(r"[àáâãä]", "a", text)
    text = re.sub(r"[éêè]", "e", text)
    text = re.sub(r"[íî]", "i", text)
    text = re.sub(r"[óôõò]", "o", text)
    text = re.sub(r"[úû]", "u", text)
    text = re.sub(r"[ç]", "c", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:maxlen].strip("-") or "mudanca"


def _test_path_for(path: str) -> str:
    m = re.match(r"(.*/)?([^/]+)\.([a-z]+)$", path)
    if not m:
        return path + ".test"
    folder, name, ext = m.group(1) or "", m.group(2), m.group(3)
    if ext in ("py",):
        return f"{folder}test_{name}.py"
    return f"{folder}__tests__/{name}.test.{ext}"


def _simulate_plan(ctx: RunContext, analyst: dict, feedback: str = "") -> dict:
    ti = ctx.task_input
    files = [f for f in analyst.get("impacted_files", []) if "test" not in f.lower()] or ["src/main.ts"]
    scope = analyst.get("scope", ti.title)

    steps: list[dict] = []
    order = 1
    if feedback:
        steps.append({
            "order": order,
            "action": f"Ajustar o plano conforme feedback do checkpoint: {feedback}",
            "file": files[0],
            "why": "Feedback do usuário na revisão do plano",
        })
        order += 1
    for f in files:
        steps.append({
            "order": order,
            "action": f"Implementar as mudanças em {f}",
            "file": f,
            "why": scope,
        })
        order += 1
    tp = _test_path_for(files[0])
    steps.append({
        "order": order,
        "action": "Escrever testes unitários cobrindo os critérios de aceite",
        "file": tp,
        "why": "Garantir os critérios de aceite da tarefa",
    })

    branch_name = f"feat/{slugify(ti.title)}"
    checklist = "\n".join(f"- [ ] {s['action']} (`{s['file']}`)" for s in steps)
    pr_description = (
        f"## {ti.title}\n\n{scope}\n\n### Mudanças\n{checklist}\n\n"
        f"_Gerado pela esteira agêntica · task {ti.task_id}_"
    )
    return {
        "task_id": ti.task_id,
        "branch_name": branch_name,
        "steps": steps,
        "pr_description": pr_description,
        "approved_by": "",
        "cognitive_base": cognitive_base_path(AGENT),
        "task_ref": ti.task_id,
    }


def _run_plan_real(ctx: RunContext, analyst_md: str, feedback: str = "") -> tuple[dict, int]:
    ti = ctx.task_input
    system = resolve_system_prompt(AGENT, getattr(ctx, "_agent_prompts", None))
    cognitive_base = getattr(ctx, "_cognitive_base", "")
    cb_section = (
        "\n\n## Contexto do projeto (base cognitiva)\n\n" + cognitive_base
        if cognitive_base else ""
    )
    tree_section = ""
    if ctx.workspace and ctx.workspace.exists():
        tree = workspace_tree(ctx.workspace)
        tree_section = (
            "\n\n## Estrutura real do repositório\n"
            "Use APENAS caminhos que existem abaixo — NÃO invente caminhos.\n"
            f"```\n{tree}\n```"
        )
    fb = f"\n\nFeedback do usuário no checkpoint (replaneje atendendo-o): {feedback}" if feedback else ""
    user = (
        "## Contexto do Analyst (origem: analyst_context.md)\n\n"
        + analyst_md
        + tree_section
        + cb_section
        + "\nProduza o plan_output.json conforme sua base cognitiva." + fb
    )
    result = run_agent(ti.model, system, user, effort=ti.effort)
    data = extract_json(result.text) or {}
    data.setdefault("task_id", ti.task_id)
    data.setdefault("task_ref", ti.task_id)
    data["cognitive_base"] = cognitive_base_path(AGENT)
    if not data.get("branch_name"):
        data["branch_name"] = f"feat/{slugify(ti.title)}"
    return data, result.total_tokens


@register("s4")
async def planejar(ctx: RunContext) -> Optional[str]:
    ti = ctx.task_input
    ctx.set_status("s4", StepStatus.RUNNING)
    ctx.log("s4", LogLevel.INFO, "Gerando plano de implementação...")

    # Lê contexto do Analyst (.md) — fallback para JSON se não existir
    analyst_md = ctx.read_context("analyst_context.md")
    analyst = ctx.run.outputs.get("analyst_output.json", {"impacted_files": [], "scope": ti.title})

    if analyst_md:
        ctx.log("s4", LogLevel.INFO,
                f'Lendo contexto: <span class="file">analyst_context.md</span>')

    feedback = getattr(ctx, "plan_feedback", "") or ""
    if feedback:
        ctx.log("s4", LogLevel.INFO, f"Replanejando com feedback do usuário: {feedback}")

    if is_simulated():
        data = _simulate_plan(ctx, analyst, feedback)
        tokens = estimate_tokens(json.dumps(analyst), json.dumps(data))
    else:
        try:
            data, tokens = await retry_agent_call(
                lambda: asyncio.to_thread(
                    _run_plan_real, ctx, analyst_md or json.dumps(analyst, indent=2), feedback),
                max_attempts=settings.max_retries,
                wait_s=settings.retry_wait_s,
                on_retry=lambda a, m, w: ctx.log(
                    "s4", LogLevel.WARN,
                    f"Rate limit/quota — aguardando {w:.0f}s (tentativa {a}/{m})",
                ),
            )
            if not data.get("steps"):
                ctx.log("s4", LogLevel.ERR, "LLM não retornou plano — planejamento não gerado")
                ctx.set_status("s4", StepStatus.ERROR)
                return STOP
        except Exception as exc:
            ctx.log("s4", LogLevel.ERR, f"Falha no LLM ({exc}) — planejamento não gerado")
            ctx.set_status("s4", StepStatus.ERROR)
            return STOP

    plan = PlanOutput(**{**data, "task_id": ti.task_id, "task_ref": ti.task_id})
    ctx.add_tokens(tokens)
    if feedback:
        ctx.plan_feedback = ""  # type: ignore[attr-defined]

    for s in plan.steps:
        ctx.log("s4", LogLevel.INFO,
                f'{s.order}. {s.action} → <span class="file">{s.file}</span>')
    ctx.log("s4", LogLevel.INFO, f"Branch planejada: <span class=\"hi\">{plan.branch_name}</span>")
    ctx.log("s4", LogLevel.OK,
            f"Plano finalizado — {len(plan.steps)} passos — aguardando aprovação")

    plan_data = json.loads(plan.model_dump_json())
    ctx.save_output("plan_output.json", plan_data)
    ctx.save_context("planner_context.md", planner_to_md(plan_data))
    ctx.log("s4", LogLevel.OK,
            f'Contexto salvo: <span class="file">planner_context.md</span>')
    ctx.set_status("s4", StepStatus.DONE)
    return CONTINUE
