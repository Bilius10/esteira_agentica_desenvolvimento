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
from app.pipeline import pr_feedback
from app.pipeline.agents.base import (
    cognitive_base_path,
    extract_json,
    load_cognitive_base,
    resolve_system_prompt,
    run_agent_async,
)
from app.pipeline.context import analyst_to_md
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes.runner import offload
from app.processes.git_ops import workspace_tree, read_key_files

AGENT = "analyst"

REWORK_INSTRUCTIONS = (
    "- `scope`: descreva o ajuste pedido e o que já está pronto e deve ser preservado.\n"
    "- `impacted_files`: somente os arquivos que precisam mudar para atender o ajuste.\n"
    "- `constraints`: mantenha as anteriores que continuam válidas, corrija ou remova as "
    "que contradizem o pedido e acrescente o pedido como requisito."
)




def _key_files_section(ctx: RunContext) -> str:
    if not ctx.workspace or not ctx.workspace.exists():
        return ""
    content = read_key_files(ctx.workspace)
    if not content:
        return ""
    return (
        "\n\n## Conteúdo dos arquivos-chave\n"
        "Leia estes arquivos para entender o projeto real.\n\n" + content
    )


async def _run_analyst_real(ctx: RunContext) -> tuple[dict, int]:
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
        + _key_files_section(ctx)
        + cb_section
        + await offload(pr_feedback.rework_section, ctx, REWORK_INSTRUCTIONS)
        + "\nProduza o analyst_output.json conforme sua base cognitiva."
    )
    result = await run_agent_async(ti.model, system, user, effort=ti.effort, ctx=ctx)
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
    adjustments = pr_feedback.rounds(ctx)
    if adjustments:
        ctx.set_extra("s2", {"pr_round": len(adjustments)})
        ctx.log("s2", LogLevel.WARN, f"Ajuste pedido no PR (rodada {len(adjustments)}): {adjustments[-1]}")
        ctx.log("s2", LogLevel.INFO, "Atualizando a análise anterior com base no código já entregue")
    if getattr(ctx, "_cognitive_base", ""):
        ctx.log("s2", LogLevel.INFO, "Base cognitiva disponível — contexto do projeto injetado no prompt")

    try:
        data, tokens = await retry_agent_call(
            lambda: _run_analyst_real(ctx),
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
