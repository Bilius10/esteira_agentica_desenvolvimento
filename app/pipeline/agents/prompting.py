"""O que as quatro etapas de agente têm em comum: trechos do prompt e a chamada."""
from __future__ import annotations

from app.config import settings
from app.models import LogLevel
from app.pipeline.agents import base
from app.pipeline.engine import RunContext
from app.pipeline.retry import retry_agent_call
from app.processes.git_ops import read_key_files, workspace_tree


def cognitive_base_section(ctx: RunContext) -> str:
    if not ctx.cognitive_base:
        return ""
    return "\n\n## Contexto do projeto (base cognitiva)\n\n" + ctx.cognitive_base


def tree_section(ctx: RunContext) -> str:
    if not ctx.workspace:
        return ""
    return ("\n\n## Estrutura real do repositório\n"
            "NÃO invente caminhos: arquivos novos vão nas pastas que o projeto já usa.\n"
            f"```\n{workspace_tree(ctx.workspace)}\n```")


def key_files_section(ctx: RunContext) -> str:
    content = read_key_files(ctx.workspace) if ctx.workspace else ""
    if not content:
        return ""
    return "\n\n## Conteúdo dos arquivos-chave\nLeia para entender o projeto real.\n\n" + content


async def call_agent(ctx: RunContext, step_id: str, agent: str, prompt: str) -> dict:
    """Chama o agente (esperando a quota, se preciso) e devolve o JSON da resposta.

    Lança RuntimeError se o CLI falhar ou se a resposta não for um JSON: a etapa para com
    erro e pode ser refeita, em vez de seguir como se o agente tivesse respondido.
    """
    result = await retry_agent_call(
        lambda: base.run_agent_async(
            ctx.task_input.model, base.resolve_system_prompt(agent, ctx.task_input.agent_prompts),
            prompt, effort=ctx.task_input.effort, workspace=ctx.workspace,
        ),
        max_attempts=settings.max_retries,
        wait_s=settings.retry_wait_s,
        on_retry=lambda a, m, w: ctx.log(
            step_id, LogLevel.WARN,
            f"Rate limit/quota — aguardando {w:.0f}s (tentativa {a}/{m})"),
    )
    ctx.add_tokens(result.total_tokens)
    data = base.extract_json(result.text)
    if data is None:
        raise RuntimeError("a resposta não veio no formato JSON esperado")
    return data
