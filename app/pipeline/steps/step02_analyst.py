"""Task-02 · Etapas ② Leitura e análise + ③ Skill do agente (Agent 1: Analyst).

Sessão isolada: o Analyst recebe apenas o ``task_input.json`` e sua skill
(``agents/analyst/CLAUDE.md``) e produz o ``analyst_context.md``.

Enquanto o agente trabalha, ``ActivityReporter`` mostra ao vivo o que ele lê e busca; os
logs seguem a ordem início, atividade, conclusões e resumo (também ao falhar ou parar).
"""
from __future__ import annotations

import json
from typing import Optional

from app.models import AnalystOutput, LogLevel, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.agents.base import cognitive_base_path, resolve_system_prompt
from app.pipeline.agents.prompting import (
    GENERATING_ANSWER, ActivityReporter, analyst_result, attachments_section, call_agent,
    cognitive_base_section, esc, file_list, key_files_section, mark_execution, tree_section,
)
from app.pipeline.context import analyst_to_md
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes.runner import offload

AGENT = "analyst"

REWORK_INSTRUCTIONS = (
    "- `scope`: descreva o ajuste pedido e o que já está pronto e deve ser preservado.\n"
    "- `impacted_files`: somente os arquivos que precisam mudar para atender o ajuste.\n"
    "- `constraints`: mantenha as anteriores que continuam válidas, corrija ou remova as "
    "que contradizem o pedido e acrescente o pedido como requisito."
)


def _build(ctx: RunContext, data: dict) -> AnalystOutput:
    """Monta a análise a partir da resposta; lança se ela não serve (o modelo corrige)."""
    if not data.get("impacted_files"):
        raise RuntimeError("a resposta não trouxe os arquivos impactados")
    ti = ctx.task_input
    return AnalystOutput(**{**data, "task_id": ti.task_id, "task_ref": ti.task_id,
                            "cognitive_base": cognitive_base_path(AGENT)})


async def _analyze(ctx: RunContext, activity: ActivityReporter) -> AnalystOutput:
    ti = ctx.task_input
    task = json.loads(ti.model_dump_json(exclude={"agent_prompts"}))
    data = await call_agent(
        ctx, "s2", AGENT,
        "task_input.json:\n```json\n" + json.dumps(task, indent=2, ensure_ascii=False) + "\n```"
        + await offload(attachments_section, ctx)
        + tree_section(ctx)
        + key_files_section(ctx)
        + cognitive_base_section(ctx)
        + await offload(pr_feedback.rework_section, ctx, REWORK_INSTRUCTIONS)
        + "\nProduza o analyst_output.json conforme sua base cognitiva.",
        activity=activity,
        validate=lambda d: _build(ctx, d),
    )
    return _build(ctx, data)


@register("s2")
async def analisar_tarefa(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s2", StepStatus.RUNNING)
    mark_execution(ctx, "s2", "Analyst")

    # Início: o que o agente recebe.
    ctx.log("s2", LogLevel.INFO, f'Lendo tarefa: "{esc(ctx.task_input.title)}"')
    adjustments = pr_feedback.rounds(ctx)
    if adjustments:
        ctx.set_extra("s2", {"pr_round": len(adjustments)})
        ctx.log("s2", LogLevel.WARN,
                f"Ajuste pedido no PR (rodada {len(adjustments)}): {esc(adjustments[-1])}")
        ctx.log("s2", LogLevel.INFO, "Atualizando a análise anterior com base no código já entregue")
    if ctx.cognitive_base:
        ctx.log("s2", LogLevel.INFO, "Base cognitiva disponível — contexto do projeto injetado no prompt")

    activity = ActivityReporter(ctx, "s2", generating=GENERATING_ANSWER, show_files=False)
    try:
        activity.start()
        out = await _analyze(ctx, activity)

        # Conclusões, antes do resumo.
        ctx.log("s2", LogLevel.INFO, "Escopo identificado: " + file_list(out.impacted_files))
        if out.dependencies:
            ctx.log("s2", LogLevel.INFO,
                    "Dependências detectadas: " + ", ".join(esc(d) for d in out.dependencies))
        ctx.log("s2", LogLevel.OK,
                f"Análise concluída — complexidade: {esc(out.complexity)} — "
                f"{len(out.impacted_files)} arquivo(s) afetado(s)")
        data = json.loads(out.model_dump_json())
        ctx.save_output("analyst_output.json", data)
        ctx.save_context("analyst_context.md", analyst_to_md(data))
        ctx.log("s2", LogLevel.OK, 'Contexto salvo: <span class="file">analyst_context.md</span>')
        activity.finish("ok", result=analyst_result(out.complexity, len(out.impacted_files)))
    except Exception as exc:
        activity.finish("erro")
        ctx.log("s2", LogLevel.ERR, f"Falha no Analyst ({esc(exc)}) — análise não gerada")
        ctx.set_status("s2", StepStatus.ERROR)
        return STOP
    finally:
        # Interrupção (CancelledError) não passa pelo except: o resumo sai mesmo assim.
        activity.finish("interrompido")

    ctx.set_status("s2", StepStatus.DONE)
    return CONTINUE


@register("s3")
async def ler_skill_agente(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s3", StepStatus.RUNNING)
    if (ctx.task_input.agent_prompts.get(AGENT) or "").strip():
        ctx.log("s3", LogLevel.INFO, "Skill enviada com a tarefa em uso (ignora o CLAUDE.md default)")
    else:
        ctx.log("s3", LogLevel.INFO, f'Lendo skill do agente: <span class="file">{cognitive_base_path(AGENT)}</span>')

    base = resolve_system_prompt(AGENT, ctx.task_input.agent_prompts)
    headings = [h.strip("# ").strip() for h in base.splitlines() if h.startswith("## ")]
    if headings:
        ctx.log("s3", LogLevel.INFO, f"Seção da skill: {headings[0]}")
        if len(headings) > 1:
            ctx.log("s3", LogLevel.INFO, f"Convenção detectada: {headings[1]}")
    rules = base.count("- ") + base.count("1.")
    ctx.log("s3", LogLevel.OK, f"Skill do agente carregada — {max(1, rules)} diretrizes (CLAUDE.md)")
    ctx.set_status("s3", StepStatus.DONE)
    return CONTINUE
