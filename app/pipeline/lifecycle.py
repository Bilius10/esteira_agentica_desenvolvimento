"""Ciclo de vida das runs: iniciar, tentar de novo, editar, restaurar após reinício e excluir."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from app import config, database
from app.events import global_bus, now_ts
from app.models import LogLevel, LogLine, RunStatus, StepStatus, TaskInput, TaskInputRequest
from app.pipeline.engine import ORDER, RUNS, WAIT_MARKS, PipelineEngine, RunContext
from app.processes import attachments, git_ops, storage
from app.processes.runner import offload

logger = logging.getLogger("esteira")

_ACTIVE = (StepStatus.RUNNING, StepStatus.WAITING)
_SETTLED = (StepStatus.DONE, StepStatus.SKIPPED)


class RunConflict(Exception):
    """A ação não vale para a situação atual da run."""


# ──────────────────────────── iniciar e retomar ────────────────────────────
def _launch(ctx: RunContext, start_at: Optional[str] = None) -> None:
    # ``ctx.active`` já vale ao sair daqui: um segundo clique não executa a run duas vezes.
    ctx.task = asyncio.create_task(PipelineEngine().run(ctx, start_at))


def start(ctx: RunContext) -> None:
    """Inicia uma run do backlog. A tarefa importada de uma issue precisa estar completa."""
    if ctx.active or ctx.run.status != RunStatus.IDLE:
        raise RunConflict("esta tarefa já foi iniciada")
    if ctx.task_input.needs_completion:
        raise RunConflict(
            "Complete os dados desta tarefa antes de iniciar: ela veio de uma issue "
            "e a descrição ainda não foi revisada."
        )
    _launch(ctx)


def retry(ctx: RunContext) -> str:
    """Retoma a run a partir da etapa em que ela parou."""
    failed = ctx.failed_step()
    if ctx.active or ctx.run.status != RunStatus.ERROR or failed is None:
        raise RunConflict("esta tarefa não está parada em um erro")
    _launch(ctx, failed.id)
    return failed.id


# ──────────────────────────── editar (backlog) ────────────────────────────
def _ensure_editable(ctx: RunContext) -> None:
    """Só uma run parada no backlog (``idle``), fora de execução e da fila, pode mudar."""
    if ctx.active or ctx.queued or ctx.run.status != RunStatus.IDLE:
        raise RunConflict("esta tarefa já foi iniciada e não pode mais ser editada")


def _save_input(ctx: RunContext, new_input: TaskInput) -> None:
    """Grava os dados de entrada em memória, no banco e no artefato ``task_input.json``."""
    ctx.task_input = new_input
    database.save_run(ctx.run, new_input)  # sem phase: continua no backlog e mantém created_at
    ctx.save_output("task_input.json", json.loads(new_input.model_dump_json()))
    ctx.emit_run()


def update(ctx: RunContext, req: TaskInputRequest) -> TaskInput:
    """Edita os dados de entrada de uma run que nunca foi iniciada.

    Só uma run parada no backlog (``idle``), que não esteja em execução nem na fila,
    pode ser editada; nos outros casos lança ``RunConflict``. O ``task_id`` não muda e
    ``agent_prompts``/``attachments`` mantêm o valor atual quando o corpo não os envia.
    A edição vale em memória, no banco e no artefato ``task_input.json``, e por isso
    continua valendo depois de reiniciar o servidor.

    Numa tarefa importada de uma issue, os metadados da issue são sempre preservados, o
    repositório não pode ser trocado (``RunConflict``) e a tarefa fica completa quando a
    descrição vem preenchida.
    """
    _ensure_editable(ctx)
    issue = ctx.task_input.issue
    if issue is not None and req.repo_id != ctx.run.repo_id:
        raise RunConflict(
            "Esta tarefa veio de uma issue do GitHub: o repositório dela não pode ser trocado."
        )

    data = req.model_dump()
    if not data["agent_prompts"]:
        data["agent_prompts"] = dict(ctx.task_input.agent_prompts)
    if not data["attachments"]:
        data["attachments"] = list(ctx.task_input.attachments)
    new_input = TaskInput(
        **data,
        task_id=ctx.run.task_id,
        issue=issue,
        needs_completion=issue is not None and not data["description"].strip(),
    )

    run = ctx.run
    run.title = new_input.title
    run.model = new_input.model
    run.repo_url = new_input.repo_url
    run.repo_id = new_input.repo_id
    run.base_branch = new_input.base_branch

    _save_input(ctx, new_input)
    return new_input


def add_attachments(ctx: RunContext, files: list[tuple[str, bytes]]) -> list[str]:
    """Grava anexos na run parada no backlog e devolve a lista completa de nomes.

    Lança ``RunConflict`` fora do backlog e ``attachments.AttachmentError`` quando um
    nome ou limite é recusado; nesse caso nada é gravado.
    """
    _ensure_editable(ctx)
    current = list(ctx.task_input.attachments)
    names = attachments.save(ctx.run.task_id, current, files)
    all_names = current + names
    _save_input(ctx, ctx.task_input.model_copy(update={"attachments": all_names}))
    return all_names


def remove_attachment(ctx: RunContext, name: str) -> bool:
    """Remove um anexo da run parada no backlog. Retorna False se o nome não existe."""
    _ensure_editable(ctx)
    current = list(ctx.task_input.attachments)
    if name not in current:
        return False
    attachments.remove(ctx.run.task_id, name)
    remaining = [n for n in current if n != name]
    _save_input(ctx, ctx.task_input.model_copy(update={"attachments": remaining}))
    return True


# ──────────────────────────── reinício do servidor ────────────────────────────
def _restore(row: dict[str, Any]) -> RunContext:
    """Recria o ``RunContext`` a partir do banco.

    O ``task_input_json`` guarda ``issue`` e ``needs_completion``: a tarefa importada e
    ainda incompleta volta com a descrição vazia (o validador de ``TaskInput`` aceita) e
    continua sem poder iniciar.
    """
    task_input = TaskInput(**row["task_input"])
    if task_input.repo_id is None and row.get("repo_id"):
        # Runs migradas têm o vínculo só na coluna: o task_input.json antigo não tem o campo.
        task_input = task_input.model_copy(update={"repo_id": row["repo_id"]})
    ctx = RunContext(task_input)
    run = ctx.run
    run.status = RunStatus(row["status"])
    run.phase = row["phase"]
    run.tokens = row["tokens"] or 0
    run.started_at = row["started_at"] if run.status != RunStatus.IDLE else None
    run.ended_at = row["ended_at"]
    run.outputs = row["outputs"] or {}
    workspace = config.WORKSPACES_DIR / run.task_id
    ctx.workspace = workspace if workspace.is_dir() else None
    if ctx.workspace and not ctx.branch_name:  # runs anteriores não guardavam a branch
        run.outputs["_branch"] = git_ops.current_branch(workspace)

    for saved in row["steps"]:
        step = run.step(saved["step_id"])
        if step is None:
            continue
        step.status = StepStatus(saved["status"])
        step.attempt = saved["attempt"] or 1
        step.started_at = saved["started_at"]
        step.ended_at = saved["ended_at"]
        step.extra = {k: v for k, v in saved["extra"].items() if k not in WAIT_MARKS}
        step.logs = [LogLine(ts=log["ts"], level=log["level"], msg=log["msg"])
                     for log in row["logs"] if log["step_id"] == step.id]
    return ctx


def _mark_interrupted(ctx: RunContext) -> None:
    """Deixa pronta para "Tentar de novo" uma run que o reinício pegou no meio."""
    steps = ctx.run.steps
    stopped = (next((s for s in steps if s.status in _ACTIVE), None)
               or ctx.failed_step()
               or next((s for s in steps if s.status not in _SETTLED), steps[-1]))
    line = LogLine(ts=now_ts(), level=LogLevel.WARN,
                   msg="O servidor foi reiniciado durante esta etapa. Clique em Tentar de novo para continuar.")
    stopped.logs.append(line)
    stopped.status = StepStatus.ERROR
    stopped.ended_at = time.time()
    database.save_log(ctx.run.task_id, stopped.id, line)
    database.save_step(ctx.run.task_id, stopped)
    ctx.finish(RunStatus.ERROR)


def restore_runs() -> None:
    """Recarrega do banco as runs não concluídas. Nada é retomado sem o usuário pedir."""
    for run_id in database.unfinished_run_ids():
        try:
            ctx = _restore(database.get_run_full(run_id))
            RUNS[run_id] = ctx
            in_progress = ctx.run.status in (RunStatus.RUNNING, RunStatus.WAITING)
            if in_progress or (ctx.run.status == RunStatus.ERROR and ctx.failed_step() is None):
                _mark_interrupted(ctx)
        except Exception:
            # Um registro antigo ou corrompido não pode impedir o servidor de subir.
            logger.exception("não foi possível restaurar a run %s", run_id)
            RUNS.pop(run_id, None)
            database.update_run_status(run_id, RunStatus.ERROR)


# ──────────────────────────── excluir ────────────────────────────
async def delete(run_id: str) -> bool:
    """Exclui a run e tudo o que ela deixou em disco. Retorna False se ela não existe.

    ``database.delete_run`` marca a issue de origem (se houver) como excluída na mesma
    transação, antes de apagar a run: a issue não volta sozinha para o backlog.
    """
    ctx = RUNS.get(run_id)
    if ctx and ctx.active:
        raise RunConflict("pare a tarefa antes de excluir")
    if database.get_run(run_id) is None:
        return False
    RUNS.pop(run_id, None)
    database.delete_run(run_id)
    global_bus.publish({"type": "run_deleted", "task_id": run_id})
    await offload(storage.remove_run, run_id)
    return True


async def retention_loop() -> None:
    """Exclui, ao subir e uma vez por dia, as runs finalizadas além do prazo."""
    while True:
        for run_id in database.expired_run_ids(config.settings.run_retention_days):
            try:
                await delete(run_id)
            except Exception:
                logger.exception("não foi possível excluir a run %s", run_id)
        await asyncio.sleep(86400)
