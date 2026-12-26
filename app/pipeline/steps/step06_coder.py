"""Task-06 · Etapa ⑦ Codar + testes unitários (Agent 3: Coder).

Sessão isolada: recebe o conteúdo do ``planner_context.md`` (injetado no prompt,
com o nome do arquivo de origem) + base cognitiva própria e devolve os arquivos e
testes, que esta etapa grava no workspace. Produz ``coder_context.md``.

Enquanto o agente trabalha, ``ActivityReporter`` mostra ao vivo o que ele lê, busca e gera.
Os logs seguem a ordem comum aos agentes (início, atividade, conclusões e resumo), e cada
execução termina com um resumo (também ao falhar ou ser interrompida).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.models import CoderOutput, LogLevel, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.agents.base import cognitive_base_path
from app.pipeline.agents.prompting import (
    ActivityReporter, attachments_section, call_agent, cognitive_base_section, context_line, esc,
    file_span, mark_execution, tree_section,
)
from app.pipeline.context import coder_to_md
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.processes import attachments, git_ops, toolchain
from app.processes.runner import offload

AGENT = "coder"


@dataclass
class CodeFile:
    path: str            # relativo ao repositório
    content: str
    is_test: bool


def _is_test(path: str) -> bool:
    p = path.lower()
    return "test" in p or "spec" in p


def _is_service_path(path: str) -> bool:
    """Caminho dentro da pasta de serviço da esteira (anexos), que nunca vai para a entrega."""
    return path == attachments.SERVICE_DIR or path.startswith(attachments.SERVICE_DIR + "/")


# ──────────────────────────── prompt ────────────────────────────
def _correction_section(ctx: RunContext) -> str:
    """O que corrigir e o que os testes disseram; vazio na primeira tentativa."""
    gaps = ctx.delta.get("gaps")
    if not gaps:
        return ""
    section = (
        "\n\n## AJUSTE OBRIGATÓRIO (feedback do review)\n"
        "Os seguintes problemas foram encontrados na implementação anterior. "
        "Corrija-os SEM remover código existente que não foi mencionado:\n"
        + "\n".join(f"- {g}" for g in gaps)
    )
    test_result = ctx.run.outputs.get("test_result.json") or {}
    if test_result.get("status") in ("fail", "build_error"):
        section += "\n\n## Saída dos testes da tentativa anterior\n```\n" + (
            test_result.get("raw_output") or "\n".join(test_result.get("errors", []))) + "\n```"
    return section


def _files_section(ctx: RunContext, plan: dict) -> str:
    paths = [s["file"] for s in plan.get("steps", []) if s.get("file")]
    if ctx.delta:
        paths += pr_feedback.delivered_files(ctx)
    content = git_ops.read_files(ctx.workspace, paths) if ctx.workspace else ""
    if not content:
        return ""
    return (
        "\n\n## Conteúdo atual dos arquivos a modificar\n"
        "IMPORTANTE: Preserve TODO o código existente nestes arquivos. "
        "Apenas ADICIONE ou MODIFIQUE o que o plano pede — NÃO remova "
        "campos, métodos ou imports que já existem.\n\n"
        + content
    )


async def _ask_coder(ctx: RunContext, plan: dict, detected: dict,
                     activity: ActivityReporter) -> dict:
    return await call_agent(
        ctx, "s7", AGENT,
        "## Contexto do Planner (origem: planner_context.md)\n\n"
        + ctx.read_context("planner_context.md")
        + _correction_section(ctx)
        + await offload(attachments_section, ctx)
        + tree_section(ctx)
        + await offload(_files_section, ctx, plan)
        + cognitive_base_section(ctx)
        + "\n\n## Toolchain detectada no repositório (palpite — ajuste se necessário)\n```json\n"
        + json.dumps(detected, indent=2, ensure_ascii=False)
        + "\n```"
        + "\n\nImplemente os arquivos e testes conforme sua base cognitiva. No JSON de"
        + " saída, além de `files` e `pr_description`, DECIDA a toolchain do projeto no"
        + " campo `toolchain` com as chaves: name (ex.: python, node, go) e os comandos"
        + " build, test, format, lint — cada um como lista de argumentos (ex.:"
        + " [\"pytest\", \"-q\"]) ou null quando não se aplicar. Os comandos rodam na raiz"
        + " do repositório, dentro da imagem Docker do projeto.",
        activity=activity,
        # Os arquivos são validados antes de qualquer gravação: o que for recusado volta ao
        # modelo para correção.
        validate=lambda d: _nothing_to_change(ctx, d) or _parse_files(ctx.workspace, d.get("files", [])),
    )


# ──────────────────────────── gravação ────────────────────────────
def _nothing_to_change(ctx: RunContext, data: dict) -> bool:
    """O Coder revisou a própria entrega e concluiu que o código já está certo.

    Só vale em uma correção: o gap pode ser do comando de teste, e não do código. Quem decide
    se está completo continua sendo a nova rodada de testes e o Reviewer.
    """
    return bool(ctx.delta and data.get("files") == [] and ctx.run.outputs.get("coder_output.json"))


def _parse_files(repo: Path, raw_files: list) -> list[CodeFile]:
    """Valida todos os arquivos antes de gravar o primeiro.

    Caminhos na pasta de serviço (``.esteira/``) são descartados: não são gravados nem
    entram em ``files_changed``.
    """
    files = []
    for raw in raw_files:
        path, content = raw.get("path"), raw.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            raise ValueError(f"arquivo sem caminho ou conteúdo na resposta: {path!r}")
        path = git_ops.relative_path(repo, path)
        if _is_service_path(path):
            continue
        files.append(CodeFile(path, content, bool(raw.get("is_test", _is_test(path)))))
    if not files:
        raise ValueError("a resposta não trouxe arquivos")
    return files


def _shrunk(repo: Path, file: CodeFile) -> Optional[tuple[int, int]]:
    """(antes, depois) quando a nova versão perde mais da metade de um arquivo grande."""
    target = repo / file.path
    if not target.is_file():
        return None
    before = target.read_text(encoding="utf-8", errors="replace").count("\n") + 1
    after = file.content.count("\n") + 1
    return (before, after) if before >= 60 and after < before / 2 else None


def _write(repo: Path, files: list[CodeFile]) -> tuple[list[str], str]:
    """Grava e prepara os arquivos. Retorna (recusados pelo git, diff)."""
    for file in files:
        target = repo / file.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file.content, encoding="utf-8")
    refused = git_ops.stage(repo, [f.path for f in files])
    return refused, git_ops.staged_diff(repo)


@register("s7")
async def codar(ctx: RunContext) -> Optional[str]:
    ctx.run.step("s7").attempt = ctx.attempt
    ctx.set_status("s7", StepStatus.RUNNING)
    mark_execution(ctx, "s7", "Coder", ctx.attempt)

    if ctx.delta:
        ctx.log("s7", LogLevel.INFO, f"Tentativa {ctx.attempt} — recebendo delta_task.json (sessão nova)")
        for gap in ctx.delta.get("gaps", []):
            ctx.log("s7", LogLevel.WARN, f"Gap a corrigir: {esc(gap)}")
        # Guarda a tentativa anterior em um commit: o diff mostra só o que esta mudou.
        if ctx.workspace:
            await offload(git_ops.commit_staged, ctx.workspace, "wip: tentativa anterior")

    plan = ctx.run.outputs.get("plan_output.json", {"steps": []})
    detected = toolchain.detect(ctx.workspace) if ctx.workspace else None
    ctx.log("s7", LogLevel.INFO, context_line("planner_context.md"))

    activity = ActivityReporter(ctx, "s7")
    try:
        activity.start()
        data = await _ask_coder(ctx, plan, detected or {}, activity)
        unchanged = _nothing_to_change(ctx, data)
        files = [] if unchanged else _parse_files(ctx.workspace, data.get("files", []))
        for file in files:
            shrunk = _shrunk(ctx.workspace, file)
            verb = "Escrevendo testes em" if file.is_test else "Gravando"
            ctx.log("s7", LogLevel.INFO, f"{verb} {file_span(file.path)}...")
            if shrunk:
                ctx.log("s7", LogLevel.WARN,
                        f"{esc(file.path)} encolheu de {shrunk[0]} para {shrunk[1]} linhas — confira no diff")
        refused, diff = await offload(_write, ctx.workspace, files)

        # Conclusões: vêm antes do resumo, que é sempre a última linha do agente.
        for path in refused:
            ctx.log("s7", LogLevel.WARN, f"{esc(path)} está no .gitignore e não irá para o PR")
        if unchanged:
            ctx.log("s7", LogLevel.WARN, "O Coder concluiu que o código já está certo — "
                                         "os testes e a revisão rodam de novo sobre ele")
        elif not diff.strip():
            ctx.log("s7", LogLevel.WARN, "O Coder devolveu os arquivos sem nenhuma alteração")
        ctx.emit_diff(diff)

        tc = toolchain.choose(detected, data.get("toolchain")) or {}
        if tc:
            ctx.log("s7", LogLevel.INFO,
                    f"Toolchain decidida: {esc(tc.get('name', '—'))} — testes: "
                    f"{file_span(' '.join(tc.get('test') or []) or '—')}")

        previous = ctx.run.outputs["coder_output.json"].get("pr_description") if unchanged else ""
        out = CoderOutput(
            task_id=ctx.run.task_id,
            files_changed=[f.path for f in files if not f.is_test],
            tests_written=[f.path for f in files if f.is_test],
            pr_description=previous or data.get("pr_description") or plan.get("pr_description", ""),
            attempt=ctx.attempt,
            toolchain=tc,
            cognitive_base=cognitive_base_path(AGENT),
            task_ref=ctx.run.task_id,
        )
        coder_data = json.loads(out.model_dump_json())
        ctx.save_output("coder_output.json", coder_data)
        ctx.save_context("coder_context.md", coder_to_md(coder_data))
        ctx.log("s7", LogLevel.OK, f"{len(files)} arquivo(s) entregue(s)")
        ctx.log("s7", LogLevel.OK, 'Contexto salvo: <span class="file">coder_context.md</span>')
        activity.finish("ok", len(files))
    except Exception as exc:
        activity.finish("erro")
        ctx.log("s7", LogLevel.ERR, f"Falha no Coder ({esc(exc)}) — implementação não gerada")
        ctx.set_status("s7", StepStatus.ERROR)
        return STOP
    finally:
        # Interrupção (CancelledError) não passa pelo except: o resumo sai mesmo assim.
        # Nos outros caminhos o resumo já foi registrado e esta chamada não faz nada.
        activity.finish("interrompido")

    ctx.set_status("s7", StepStatus.DONE)
    return CONTINUE
