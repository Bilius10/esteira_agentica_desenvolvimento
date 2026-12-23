"""Task-01 · Etapa ① Receber Tarefa.

Feature de UI, sem LLM. Valida os campos obrigatórios e consolida o
``task_input.json`` (já gerado na criação do run). Aqui apenas registramos a
validação e buscamos a base cognitiva, se foi informada.
"""
from __future__ import annotations

import html
from typing import Optional

import httpx

from app.models import LogLevel, StepStatus
from app.pipeline.engine import CONTINUE, RunContext, register

_MAX_COGNITIVE_BYTES = 32_000  # ~8k tokens, suficiente para contexto de projeto


def _readme_url(url: str) -> str:
    """Converte URL de repo GitHub em URL raw do README.md."""
    url = url.strip().rstrip("/")
    if url.startswith("github.com/"):
        url = "https://" + url
    # github.com/owner/repo → raw README
    if "github.com/" in url and "/raw/" not in url and "raw.githubusercontent" not in url:
        parts = url.rstrip("/").split("github.com/")[-1].split("/")
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1]
            return f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/README.md"
    return url


async def _fetch_cognitive_base(url: str) -> tuple[str, str]:
    """Busca o conteúdo da base cognitiva. Retorna (conteúdo, mensagem_log)."""
    raw_url = _readme_url(url)
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            r = await client.get(raw_url)
        if r.status_code == 200:
            text = r.text[:_MAX_COGNITIVE_BYTES]
            return text, f"{len(text)} chars carregados de {raw_url}"
        return "", f"HTTP {r.status_code} ao buscar {raw_url} — base cognitiva ignorada"
    except Exception as exc:
        return "", f"Erro ao buscar base cognitiva: {exc}"


@register("s1")
async def receber_tarefa(ctx: RunContext) -> Optional[str]:
    ti = ctx.task_input
    ctx.set_status("s1", StepStatus.RUNNING)
    ctx.log("s1", LogLevel.INFO, f'task_id gerado: <span class="hi">{ti.task_id}</span>')
    ctx.log("s1", LogLevel.INFO, f"Título validado: \"{ti.title}\"")
    ctx.log("s1", LogLevel.INFO, f'Repositório: <span class="file">{ti.repo_url}</span> · base: {ti.base_branch}')
    ctx.log("s1", LogLevel.INFO, f"Modelo: {ti.model}")

    s = ti.settings
    ctx.log(
        "s1", LogLevel.INFO,
        f"Config: checkpoint={'on' if s.checkpoint_enabled else 'off'} · "
        f"lint={'on' if s.lint_enabled else 'off'} · retry_max={s.retry_max}",
    )
    if ti.attachments:
        # O nome vem do usuário e o log é exibido como HTML: por isso o escape.
        names = ", ".join(f'<span class="file">{html.escape(n)}</span>' for n in ti.attachments)
        ctx.log("s1", LogLevel.INFO, f"{len(ti.attachments)} arquivo(s) de contexto anexado(s): {names}")

    if ti.cognitive_base_url:
        ctx.log("s1", LogLevel.INFO, f'Carregando base cognitiva: <span class="file">{ti.cognitive_base_url}</span>')
        content, msg = await _fetch_cognitive_base(ti.cognitive_base_url)
        ctx.set_output("_cognitive_base", content)
        level = LogLevel.OK if content else LogLevel.WARN
        ctx.log("s1", level, msg)
    else:
        ctx.log("s1", LogLevel.WARN,
                "Base cognitiva não informada — desempenho dos agentes pode ser inferior")

    ctx.log("s1", LogLevel.OK, "Entrada validada — task_input.json pronto")
    ctx.set_status("s1", StepStatus.DONE)
    return CONTINUE
