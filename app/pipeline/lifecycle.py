"""Ciclo de vida das runs: iniciar, tentar de novo, editar, restaurar após reinício e excluir.

Para iniciar, a tarefa precisa de uma conexão de LLM que exista. Pela API, o início passa
por ``start_checked``, que também faz o teste rápido da conexão (e se protege do duplo
clique) antes de lançar a run; ``start`` confere só a existência da conexão.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from app import config, database
from app.events import global_bus, now_ts
from app.models import LogLevel, LogLine, RunStatus, StepStatus, TaskInput, TaskInputRequest
from app.pipeline.engine import RUNS, WAIT_MARKS, PipelineEngine, RunContext
from app.processes import attachments, connections, git_ops, storage
from app.processes.runner import offload

logger = logging.getLogger("esteira")

_ACTIVE = (StepStatus.RUNNING, StepStatus.WAITING)
_SETTLED = (StepStatus.DONE, StepStatus.SKIPPED)

_NO_CONNECTION = "Escolha uma conexão de LLM para esta tarefa antes de iniciar."
_CONNECTION_GONE = "A conexão desta tarefa não existe mais: escolha outra antes de iniciar."

# Tarefas com o teste da conexão em andamento (proteção contra o duplo clique em Iniciar).
_STARTING: set[str] = set()


class RunConflict(Exception):
    """A ação não vale para a situação atual da run."""


# ──────────────────────────── iniciar e retomar ────────────────────────────
def _launch(ctx: RunContext, start_at: Optional[str] = None) -> None:
    # ``ctx.active`` já vale ao sair daqui: um segundo clique não executa a run duas vezes.
    ctx.task = asyncio.create_task(PipelineEngine().run(ctx, start_at))


def _ensure_startable(ctx: RunContext) -> None:
    """A run precisa estar no backlog e, se veio de uma issue, completa."""
    if ctx.active or ctx.run.status != RunStatus.IDLE:
        raise RunConflict("esta tarefa já foi iniciada")
    if ctx.task_input.needs_completion:
        raise RunConflict(
            "Complete os dados desta tarefa antes de iniciar: ela veio de uma issue "
            "e a descrição ainda não foi revisada."
        )


def _ensure_connection(ctx: RunContext) -> None:
    """A tarefa precisa ter uma conexão de LLM, e ela precisa existir."""
    connection_id = ctx.task_input.connection_id
    if not connection_id:
        raise RunConflict(_NO_CONNECTION)
    if database.get_connection(connection_id) is None:
        raise RunConflict(_CONNECTION_GONE)


def start(ctx: RunContext) -> None:
    """Inicia uma run do backlog. A tarefa importada de uma issue precisa estar completa e
    a tarefa precisa ter uma conexão de LLM existente (sem teste: ver ``start_checked``)."""
    _ensure_startable(ctx)
    _ensure_connection(ctx)
    _launch(ctx)


async def start_checked(ctx: RunContext) -> None:
    """Inicia a run depois do teste rápido da conexão (o caminho usado pela API).

    Confere a situação da run e a conexão, testa a conexão (um segundo pedido durante o
    teste recebe ``RunConflict``) e só então chama ``start``, que confere tudo de novo. Se
    o teste falhar, lança ``RunConflict`` com o motivo e a tarefa continua no backlog.
    """
    _ensure_startable(ctx)
    _ensure_connection(ctx)
    task_id = ctx.run.task_id
    if task_id in _STARTING:
        raise RunConflict("esta tarefa já está sendo iniciada")
    _STARTING.add(task_id)
    try:
        result = await connections.test(ctx.task_input.connection_id)
    except connections.ConnectionsError:
        raise RunConflict(_CONNECTION_GONE) from None
    finally:
        _STARTING.discard(task_id)
    if not result["ok"]:
        name = (result.get("connection") or {}).get("name") or ctx.task_input.connection_name
        raise RunConflict(f"A conexão {name} não passou no teste: {result['message']}")
    start(ctx)


def retry(ctx: RunContext) -> str:
    """Retoma a run a partir da etapa em que ela parou.

    O retry reaproveita o ``task_input`` da run: não testa a conexão de novo nem troca a
    conexão ou o modelo (o mesmo vale para as rodadas de ajuste do PR).
    """
    failed = ctx.failed_step()
    if ctx.active or ctx.run.status != RunStatus.ERROR or failed is None:
        raise RunConflict("esta tarefa não está parada em um erro")
    _launch(ctx, failed.id)
    return failed.id


# ──────────────────────────── editar (backlog) ────────────────────────────
def _is_editable(ctx: RunContext) -> bool:
    """Run parada no backlog (``idle``), fora de execução e da fila."""
    return not (ctx.active or ctx.queued or ctx.run.status != RunStatus.IDLE)


def _ensure_editable(ctx: RunContext) -> None:
    """Só uma run parada no backlog (``idle``), fora de execução e da fila, pode mudar."""
    if not _is_editable(ctx):
        raise RunConflict("esta tarefa já foi iniciada e não pode mais ser editada")


def _save_input(ctx: RunContext, new_input: TaskInput) -> None:
    """Grava os dados de entrada em memória, no banco e no artefato ``task_input.json``."""
    ctx.task_input = new_input
    database.save_run(ctx.run, new_input)  # sem phase: continua no backlog e mantém created_at
    ctx.save_output("task_input.json", json.loads(new_input.model_dump_json()))
    ctx.emit_run()


def _connection_copy(ctx: RunContext, connection_id: Optional[str]) -> dict:
    """Cópia do nome e do tipo da conexão para a tarefa editada.

    Uma conexão nova precisa existir (``ConnectionsError`` 422). Mantendo a conexão atual,
    se ela não existir mais, a cópia antiga é preservada.
    """
    current = ctx.task_input
    if connection_id != current.connection_id:
        return connections.snapshot(connection_id)
    copy = connections.snapshot(connection_id, strict=False)
    if connection_id and not copy["connection_kind"]:
        return {"connection_name": current.connection_name,
                "connection_kind": current.connection_kind}
    return copy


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

    Salvar marca a tarefa como editada pelo usuário (``user_edited``): a busca de issues
    nunca mais sobrescreve o texto dela. Salvar também apaga o aviso de "issue alterada
    no GitHub" (``issue.changed``), porque o usuário revisou a tarefa com o aviso à
    vista; o aviso de "issue fechada" (``issue.closed``) continua.

    Sem ``connection_id`` no corpo, a conexão atual da tarefa se mantém. A cópia do nome e
    do tipo da conexão é gravada junto (``connections.snapshot``).
    """
    _ensure_editable(ctx)
    issue = ctx.task_input.issue
    if issue is not None and req.repo_id != ctx.run.repo_id:
        raise RunConflict(
            "Esta tarefa veio de uma issue do GitHub: o repositório dela não pode ser trocado."
        )

    data = req.model_dump()
    data.pop("connection_name", None)
    data.pop("connection_kind", None)
    if not data["agent_prompts"]:
        data["agent_prompts"] = dict(ctx.task_input.agent_prompts)
    if not data["attachments"]:
        data["attachments"] = list(ctx.task_input.attachments)
    if not data.get("connection_id"):
        data["connection_id"] = ctx.task_input.connection_id
    copy = _connection_copy(ctx, data["connection_id"])
    new_input = TaskInput(
        **data,
        **copy,
        task_id=ctx.run.task_id,
        issue=issue.model_copy(update={"changed": False}) if issue else None,
        needs_completion=issue is not None and not data["description"].strip(),
        user_edited=True,
    )

    run = ctx.run
    run.title = new_input.title
    run.model = new_input.model
    run.repo_url = new_input.repo_url
    run.repo_id = new_input.repo_id
    run.base_branch = new_input.base_branch

    _save_input(ctx, new_input)
    return new_input


def was_user_edited(task_input: TaskInput) -> bool:
    """O usuário já salvou a tarefa? Regra defensiva: tarefa já completa também conta."""
    return task_input.user_edited or not task_input.needs_completion


def apply_issue_sync(
    ctx: RunContext,
    *,
    title: Optional[str] = None,
    description: Optional[str] = None,
    changed: Optional[bool] = None,
    closed: Optional[bool] = None,
) -> bool:
    """Aplica numa tarefa do backlog o que a busca de issues viu no GitHub.

    Muda só o que veio (título, descrição e as marcas ``changed``/``closed`` da issue) e
    mantém ``user_edited`` e ``needs_completion``. Devolve False, sem levantar erro e sem
    gravar nada, quando a run não está editável (já iniciada, executando ou na fila),
    quando ela não veio de uma issue ou quando nada mudou. As alterações passam pelo
    mesmo ``_save_input`` da edição manual (memória, banco, ``task_input.json`` e card).
    Nunca inicia a tarefa.
    """
    if not _is_editable(ctx):
        return False
    current = ctx.task_input
    issue = current.issue
    if issue is None:
        return False

    issue_update: dict[str, Any] = {}
    if changed is not None and changed != issue.changed:
        issue_update["changed"] = changed
    if closed is not None and closed != issue.closed:
        issue_update["closed"] = closed
    input_update: dict[str, Any] = {}
    if title is not None and title != current.title:
        input_update["title"] = title
    if description is not None and description != current.description:
        input_update["description"] = description
    if issue_update:
        input_update["issue"] = issue.model_copy(update=issue_update)
    if not input_update:
        return False

    new_input = current.model_copy(update=input_update)
    if "title" in input_update:
        ctx.run.title = new_input.title
    _save_input(ctx, new_input)
    return True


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

    O ``task_input_json`` guarda ``issue``, ``needs_completion`` e ``user_edited``: a
    tarefa importada e ainda incompleta volta com a descrição vazia (o validador de
    ``TaskInput`` aceita) e continua sem poder iniciar. Uma tarefa importada antiga e já
    completa (gravada antes de existir ``user_edited``) volta marcada como editada: a
    busca de issues nunca sobrescreve o texto dela.

    Um ``task_input_json`` antigo, sem ``connection_id``/``connection_name``/
    ``connection_kind``, também é aceito: a tarefa volta sem conexão e só inicia depois de
    escolher uma.
    """
    task_input = TaskInput(**row["task_input"])
    if task_input.repo_id is None and row.get("repo_id"):
        # Runs migradas têm o vínculo só na coluna: o task_input.json antigo não tem o campo.
        task_input = task_input.model_copy(update={"repo_id": row["repo_id"]})
    if (task_input.issue is not None and not task_input.needs_completion
            and not task_input.user_edited):
        task_input = task_input.model_copy(update={"user_edited": True})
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
