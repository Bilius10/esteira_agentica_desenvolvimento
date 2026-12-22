"""Task-06 · Etapa ⑦ Codar + testes unitários (Agent 3: Coder).

Sessão isolada: recebe o conteúdo do ``planner_context.md`` (injetado no prompt,
com o nome do arquivo de origem) + base cognitiva própria e implementa os
arquivos + testes, produzindo ``coder_context.md``.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Optional

from app.config import settings
from app.models import CoderOutput, LogLevel, StepStatus
from app.pipeline.retry import retry_agent_call
from app.pipeline.agents.base import (
    cognitive_base_path,
    estimate_tokens,
    extract_json,
    is_simulated,
    resolve_system_prompt,
    run_agent,
)
from app.pipeline.context import coder_to_md
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes import toolchain as toolchain_mod
from app.processes.git_ops import read_workspace_files, workspace_tree

AGENT = "coder"


def _is_test(path: str) -> bool:
    p = path.lower()
    return "test" in p or "spec" in p


def _stub_content(path: str, action: str, title: str) -> str:
    ext = path.rsplit(".", 1)[-1] if "." in path else ""
    name = Path(path).stem
    if _is_test(path):
        if ext == "py":
            return (f'"""Testes: {action}"""\n\n\n'
                    f"def test_{name}_happy_path():\n    assert True  # TODO\n\n\n"
                    f"def test_{name}_error_case():\n    assert True  # TODO\n")
        return (f"// Testes: {action}\n"
                f"describe('{name}', () => {{\n"
                f"  it('happy path', () => {{ expect(true).toBe(true); }});\n"
                f"  it('error case', () => {{ expect(true).toBe(true); }});\n}});\n")
    if ext == "py":
        return (f'"""{title}\n\n{action}\n"""\n\n\n'
                f"def {name}(*args, **kwargs):\n    # TODO: implementar\n    raise NotImplementedError\n")
    return (f"// {title}\n// {action}\n\n"
            f"export function {name}() {{\n  // TODO: implementar\n}}\n")


def _simulate_coder(ctx: RunContext, plan: dict) -> tuple[list[dict], str]:
    files: list[dict] = []
    for step in plan.get("steps", []):
        path = step.get("file")
        if not path:
            continue
        files.append({
            "path": path,
            "content": _stub_content(path, step.get("action", ""), ctx.task_input.title),
            "is_test": _is_test(path),
        })
    pr = plan.get("pr_description", "") or f"## {ctx.task_input.title}\n\nImplementação automática."
    return files, pr


def _run_coder_real(
    ctx: RunContext, planner_md: str, plan: dict, detected: dict,
    delta: Optional[dict] = None,
) -> tuple[list[dict], str, dict, int]:
    system = resolve_system_prompt(AGENT, getattr(ctx, "_agent_prompts", None))
    cognitive_base = getattr(ctx, "_cognitive_base", "")
    cb_section = (
        "\n\n## Contexto do projeto (base cognitiva)\n\n" + cognitive_base
        if cognitive_base else ""
    )
    delta_section = ""
    if delta and delta.get("gaps"):
        gaps_text = "\n".join(f"- {g}" for g in delta["gaps"])
        delta_section = (
            "\n\n## AJUSTE OBRIGATÓRIO (feedback do review)\n"
            "Os seguintes problemas foram encontrados na implementação anterior. "
            "Corrija-os SEM remover código existente que não foi mencionado:\n"
            + gaps_text
        )
    tree_section = ""
    files_section = ""
    if ctx.workspace and ctx.workspace.exists():
        tree = workspace_tree(ctx.workspace)
        tree_section = f"\n\n## Estrutura real do repositório\n```\n{tree}\n```"
        plan_files = [s.get("file", "") for s in plan.get("steps", []) if s.get("file")]
        if plan_files:
            content = read_workspace_files(ctx.workspace, plan_files)
            if content:
                files_section = (
                    "\n\n## Conteúdo atual dos arquivos a modificar\n"
                    "IMPORTANTE: Preserve TODO o código existente nestes arquivos. "
                    "Apenas ADICIONE ou MODIFIQUE o que o plano pede — NÃO remova "
                    "campos, métodos ou imports que já existem.\n\n"
                    + content
                )
    user = (
        "## Contexto do Planner (origem: planner_context.md)\n\n"
        + planner_md
        + delta_section
        + tree_section
        + files_section
        + cb_section
        + "\n\n## Toolchain detectada no repositório (palpite — ajuste se necessário)\n```json\n"
        + json.dumps(detected, indent=2, ensure_ascii=False)
        + "\n```"
        + "\n\nImplemente os arquivos e testes conforme sua base cognitiva. No JSON de"
        + " saída, além de `files` e `pr_description`, DECIDA a toolchain do projeto no"
        + " campo `toolchain` com as chaves: name (ex.: python, node, go) e os comandos"
        + " build, test, format, lint — cada um como lista de argumentos (ex.:"
        + " [\"pytest\", \"-q\"]) ou null quando não se aplicar."
    )
    result = run_agent(ctx.task_input.model, system, user,
                       effort=ctx.task_input.effort, max_tokens=8192)
    data = extract_json(result.text) or {}
    files = data.get("files", [])
    for f in files:
        f.setdefault("is_test", _is_test(f.get("path", "")))
    pr = data.get("pr_description", plan.get("pr_description", ""))
    chosen = data.get("toolchain") or {}
    return files, pr, chosen, result.total_tokens


def _new_file_diff(path: str, content: str) -> str:
    lines = content.split("\n")
    body = "\n".join("+" + l for l in lines)
    return (f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n{body}")


@register("s7")
async def codar(ctx: RunContext) -> Optional[str]:
    attempt = getattr(ctx, "attempt", 1)
    delta = getattr(ctx, "delta", None)

    step = ctx.run.step("s7")
    if step:
        step.attempt = attempt
    ctx.set_status("s7", StepStatus.RUNNING)

    if attempt > 1 and delta:
        ctx.log("s7", LogLevel.INFO, f"Retry #{attempt} — recebendo delta_task.json (sessão nova)")
        for gap in delta.get("gaps", []):
            ctx.log("s7", LogLevel.WARN, f"Gap a corrigir: {gap}")

    plan = ctx.run.outputs.get("plan_output.json", {"steps": []})
    planner_md = ctx.read_context("planner_context.md")
    detected = toolchain_mod.detect(ctx.workspace) if ctx.workspace else None
    chosen: dict = {}

    # Em retry: cria um commit wip da tentativa anterior para que git diff --cached
    # mostre somente o que mudou entre tentativas, em vez de todo o arquivo como novo.
    if attempt > 1 and ctx.workspace is not None:
        from app.processes import git_ops as _git
        _git.run_cmd(["git", "-C", str(ctx.workspace), "add", "-A"])
        _git.run_cmd(["git", "-C", str(ctx.workspace), "commit",
                      "-m", f"wip: attempt {attempt - 1}", "--no-verify", "--allow-empty"])

    if planner_md:
        ctx.log("s7", LogLevel.INFO,
                f'Lendo contexto: <span class="file">planner_context.md</span>')

    if is_simulated():
        files, pr = _simulate_coder(ctx, plan)
        tokens = estimate_tokens(json.dumps(plan), *[f["content"] for f in files])
    else:
        try:
            files, pr, chosen, tokens = await retry_agent_call(
                lambda: asyncio.to_thread(
                    _run_coder_real, ctx, planner_md or json.dumps(plan, indent=2), plan, detected or {}, delta),
                max_attempts=settings.max_retries,
                wait_s=settings.retry_wait_s,
                on_retry=lambda a, m, w: ctx.log(
                    "s7", LogLevel.WARN,
                    f"Rate limit/quota — aguardando {w:.0f}s (tentativa {a}/{m})",
                ),
            )
            if not files:
                ctx.log("s7", LogLevel.ERR, "LLM não retornou arquivos — implementação não gerada")
                ctx.set_status("s7", StepStatus.ERROR)
                return STOP
        except Exception as exc:
            ctx.log("s7", LogLevel.ERR, f"Falha no LLM ({exc}) — implementação não gerada")
            ctx.set_status("s7", StepStatus.ERROR)
            return STOP

    tc = toolchain_mod.choose(detected, chosen) or {}
    if tc:
        test_cmd = " ".join(tc.get("test") or []) or "—"
        ctx.log("s7", LogLevel.INFO,
                f"Toolchain decidida: {tc.get('name', '—')} — testes: "
                f"<span class=\"file\">{test_cmd}</span>")

    diff_parts: list[str] = []
    lines_added = 0
    for f in files:
        path, content = f["path"], f.get("content", "")
        verb = "Escrevendo testes em" if f.get("is_test") else "Criando"
        ctx.log("s7", LogLevel.INFO, f'{verb} <span class="file">{path}</span>...')
        lines_added += content.count("\n") + 1
        if ctx.workspace is not None:
            fp = ctx.workspace / path
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
        diff_parts.append(_new_file_diff(path, content))

    if ctx.workspace is not None:
        from app.processes import git_ops
        git_ops.run_cmd(["git", "-C", str(ctx.workspace), "add", "-A"])
        real_diff = git_ops.diff(ctx.workspace, staged=True)
        ctx.emit_diff(real_diff or "\n".join(diff_parts))
    else:
        ctx.emit_diff("\n".join(diff_parts))

    files_changed = [f["path"] for f in files if not f.get("is_test")]
    tests_written = [f["path"] for f in files if f.get("is_test")]

    out = CoderOutput(
        task_id=ctx.run.task_id,
        files_changed=files_changed,
        tests_written=tests_written,
        pr_description=pr,
        attempt=attempt,
        test_result="pending",
        toolchain=tc,
        cognitive_base=cognitive_base_path(AGENT),
        task_ref=ctx.run.task_id,
    )
    coder_data = json.loads(out.model_dump_json())
    ctx.save_output("coder_output.json", coder_data)
    ctx.save_context("coder_context.md", coder_to_md(coder_data))
    ctx.add_tokens(tokens)

    ctx.log("s7", LogLevel.OK,
            f"{len(files)} arquivo(s) modificado(s), {lines_added} linha(s) adicionada(s)")
    ctx.log("s7", LogLevel.OK,
            f'Contexto salvo: <span class="file">coder_context.md</span>')
    ctx.set_status("s7", StepStatus.DONE)
    return CONTINUE
