"""Task-02 · Etapas ② Leitura e análise + ③ Skill do agente (Agent 1: Analyst).

Sessão isolada: o Analyst recebe apenas o ``task_input.json`` e sua skill
(``agents/analyst/CLAUDE.md``) e produz o ``analyst_context.md``.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Optional

from app.config import settings
from app.models import AnalystOutput, LogLevel, StepStatus
from app.pipeline.retry import retry_agent_call
from app.pipeline.agents.base import (
    cognitive_base_path,
    estimate_tokens,
    extract_json,
    is_simulated,
    load_cognitive_base,
    resolve_system_prompt,
    run_agent,
)
from app.pipeline.context import analyst_to_md
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes.git_ops import workspace_tree

AGENT = "analyst"

_HINTS = [
    (r"\bjwt|token|auth|login|autentica", ["src/middleware/auth.ts"], ["jsonwebtoken"]),
    (r"\bendpoint|rota|route|/api/|api\b", ["src/api/handler.ts"], []),
    (r"\bbanco|database|db|query|sql|repos", ["src/db/repository.ts"], []),
    (r"\bvalida", ["src/validators/schema.ts"], ["express-validator"]),
    (r"\bupload|arquivo|file", ["src/services/files.ts"], []),
]


def _simulate_analyst(ctx: RunContext) -> dict:
    ti = ctx.task_input
    text = (ti.title + " " + ti.description).lower()
    files: list[str] = []
    deps: list[str] = []
    for pattern, f, d in _HINTS:
        if re.search(pattern, text):
            files += f
            deps += d
    if not files:
        files = ["src/main.ts"]
    files = list(dict.fromkeys(files))
    deps = list(dict.fromkeys(deps))
    constraints = [
        s.strip() for s in re.split(r"[.\n]", ti.description)
        if re.search(r"\bdeve\b|\bmust\b|\bprecisa\b|\d", s)
    ][:5]
    n = len(files)
    complexity = "baixa" if n <= 2 and not deps else ("alta" if n > 5 else "média")
    scope = ti.description.strip().split(".")[0][:200] or ti.title
    return {
        "task_id": ti.task_id,
        "scope": scope,
        "impacted_files": files,
        "dependencies": deps,
        "constraints": constraints or ["(nenhuma restrição explícita detectada)"],
        "complexity": complexity,
        "cognitive_base": cognitive_base_path(AGENT),
        "task_ref": ti.task_id,
    }


def _run_analyst_real(ctx: RunContext) -> tuple[dict, int]:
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
    user = (
        "task_input.json:\n```json\n"
        + json.dumps(json.loads(ti.model_dump_json()), indent=2, ensure_ascii=False)
        + "\n```"
        + tree_section
        + cb_section
        + "\nProduza o analyst_output.json conforme sua base cognitiva."
    )
    result = run_agent(ti.model, system, user, effort=ti.effort)
    data = extract_json(result.text) or {}
    data.setdefault("task_id", ti.task_id)
    data.setdefault("task_ref", ti.task_id)
    data["cognitive_base"] = cognitive_base_path(AGENT)
    return data, result.total_tokens


@register("s2")
async def analisar_tarefa(ctx: RunContext) -> Optional[str]:
    ti = ctx.task_input
    ctx.set_status("s2", StepStatus.RUNNING)
    ctx.log("s2", LogLevel.INFO, f'Lendo tarefa: "{ti.title}"')
    if getattr(ctx, "_cognitive_base", ""):
        ctx.log("s2", LogLevel.INFO, "Base cognitiva disponível — contexto do projeto injetado no prompt")

    if is_simulated():
        data = _simulate_analyst(ctx)
        tokens = estimate_tokens(ti.title, ti.description, json.dumps(data))
    else:
        try:
            data, tokens = await retry_agent_call(
                lambda: asyncio.to_thread(_run_analyst_real, ctx),
                max_attempts=settings.max_retries,
                wait_s=settings.retry_wait_s,
                on_retry=lambda a, m, w: ctx.log(
                    "s2", LogLevel.WARN,
                    f"Rate limit/quota — aguardando {w:.0f}s (tentativa {a}/{m})",
                ),
            )
            if not data.get("impacted_files"):
                ctx.log("s2", LogLevel.ERR, "LLM não retornou escopo — análise não gerada")
                ctx.set_status("s2", StepStatus.ERROR)
                return STOP
        except Exception as exc:
            ctx.log("s2", LogLevel.ERR, f"Falha no LLM ({exc}) — análise não gerada")
            ctx.set_status("s2", StepStatus.ERROR)
            return STOP

    out = AnalystOutput(**{**data, "task_id": ti.task_id, "task_ref": ti.task_id})
    ctx.analyst = out  # type: ignore[attr-defined]
    ctx.add_tokens(tokens)

    ctx.log("s2", LogLevel.INFO, "Escopo identificado: " + ", ".join(
        f'<span class="file">{f}</span>' for f in out.impacted_files))
    if out.dependencies:
        ctx.log("s2", LogLevel.INFO, "Dependências detectadas: " + ", ".join(out.dependencies))
    ctx.log("s2", LogLevel.OK,
            f"Análise concluída — complexidade: {out.complexity} — "
            f"{len(out.impacted_files)} arquivo(s) afetado(s)")
    ctx.set_status("s2", StepStatus.DONE)
    return CONTINUE


@register("s3")
async def ler_skill_agente(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s3", StepStatus.RUNNING)
    custom = bool((getattr(ctx, "_agent_prompts", None) or {}).get(AGENT, "").strip())
    if custom:
        ctx.log("s3", LogLevel.INFO, "Skill customizada pelo usuário em uso (ignora o CLAUDE.md default)")
    else:
        ctx.log("s3", LogLevel.INFO, f'Lendo skill do agente: <span class="file">{cognitive_base_path(AGENT)}</span>')

    base = resolve_system_prompt(AGENT, getattr(ctx, "_agent_prompts", None))
    headings = [h.strip("# ").strip() for h in base.splitlines() if h.startswith("## ")]
    if headings:
        ctx.log("s3", LogLevel.INFO, f"Seção da skill: {headings[0]}")
        if len(headings) > 1:
            ctx.log("s3", LogLevel.INFO, f"Convenção detectada: {headings[1]}")
    rules = base.count("- ") + base.count("1.")
    ctx.log("s3", LogLevel.OK, f"Skill do agente carregada — {max(1, rules)} diretrizes (CLAUDE.md)")

    out = getattr(ctx, "analyst", None)
    if out is not None:
        data = json.loads(out.model_dump_json())
        ctx.save_output("analyst_output.json", data)
        ctx.save_context("analyst_context.md", analyst_to_md(data))
        ctx.log("s3", LogLevel.OK,
                f'Contexto salvo: <span class="file">{ctx.context_dir / "analyst_context.md"}</span>')

    ctx.set_status("s3", StepStatus.DONE)
    return CONTINUE
