"""Engine da esteira: estado da execução, registro de etapas e laço de execução.

A engine percorre as etapas na ordem. Cada etapa é um *handler* assíncrono registrado
por seu módulo (``app/pipeline/steps/stepNN_*.py``). Iniciar, retomar, restaurar e
excluir runs ficam em ``app/pipeline/lifecycle.py``.

Arquitetura de contexto: cada agente grava um arquivo .md na pasta de contexto do run
(``data/runs/<task_id>/context/``) como artefato canônico do handoff, legível e exibido
na UI. O orquestrador lê esse .md e injeta o conteúdo no prompt do próximo agente.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app import config, database
from app.events import EventBus, global_bus, now_ts
from app.models import (
    LogLevel,
    LogLine,
    RunState,
    RunStatus,
    StepState,
    StepStatus,
    TaskInput,
)
from app.processes import storage
from app.processes.runner import offload

STEP_DEFS: list[dict[str, str]] = [
    {"id": "s1", "phase": "inicio", "title": "Receber tarefa", "desc": "Início do processamento", "type": "ui"},
    {"id": "s6", "phase": "ambiente", "title": "Clonar repo e criar branch", "desc": "git clone + checkout -b", "type": "process"},
    {"id": "s6b", "phase": "ambiente", "title": "Preparar ambiente Docker", "desc": "docker build (Dockerfile)", "type": "process"},
    {"id": "s2", "phase": "agente", "title": "Leitura e análise da tarefa", "desc": "Agent 1: Analyst", "type": "agent"},
    {"id": "s3", "phase": "agente", "title": "Leitura da skill do agente", "desc": "Agent 1: Analyst", "type": "agent"},
    {"id": "s4", "phase": "agente", "title": "Planejamento", "desc": "Agent 2: Planner", "type": "agent"},
    {"id": "s5", "phase": "agente", "title": "Checkpoint: aprovação do plano", "desc": "Pausa manual", "type": "ui"},
    {"id": "s7", "phase": "agente", "title": "Implementação", "desc": "Agent 3: Coder", "type": "agent"},
    {"id": "s8", "phase": "agente", "title": "Rodar testes", "desc": "Processo — toolchain", "type": "process"},
    {"id": "s9", "phase": "agente", "title": "Revisão de completude", "desc": "Agent 4: Reviewer", "type": "agent"},
    {"id": "s10", "phase": "agente", "title": "Lint + format", "desc": "Processo — best-effort", "type": "process"},
    {"id": "s11", "phase": "pull_request", "title": "Commit, push e Pull Request", "desc": "git push + gh pr", "type": "process"},
    {"id": "s12", "phase": "validacao", "title": "Validação do PR", "desc": "Aguarda aprovar/reprovar no GitHub", "type": "ui"},
    {"id": "s13", "phase": "concluida", "title": "Concluída", "desc": "PR aprovado e mesclado", "type": "process"},
]
ORDER = [d["id"] for d in STEP_DEFS]

STEP_TO_KANBAN_PHASE = {
    "s1": "backlog",
    "s2": "analise",
    "s3": "analise",
    "s4": "analise",
    "s5": "aprovacao",
    "s6": "ambiente",
    "s6b": "ambiente",
    "s7": "desenvolvimento",
    "s8": "validacao",
    "s9": "validacao",
    "s10": "validacao",
    "s11": "entrega",
    "s12": "entrega",
    "s13": "concluida",
}

CONTINUE = "continue"
STOP = "stop"
GOTO_PREFIX = "goto:"

# Marcas em ``step.extra`` que só valem enquanto a etapa está ativa (esperando alguém ou o
# estado ao vivo do agente): somem ao sair de RUNNING/WAITING e ao restaurar a run.
WAIT_MARKS = ("checkpoint", "awaiting_review", "agent_live")

# Etapas de agente (Analyst, Planner, Coder e Reviewer): guardam o histórico das execuções.
# Ao tentar de novo, os logs anteriores ficam e a nova execução aparece depois deles.
KEEP_LOGS_STEPS = frozenset({"s2", "s4", "s7", "s9"})

StepHandler = Callable[["RunContext"], Awaitable[Optional[str]]]
HANDLERS: dict[str, StepHandler] = {}


def register(step_id: str) -> Callable[[StepHandler], StepHandler]:
    def deco(fn: StepHandler) -> StepHandler:
        HANDLERS[step_id] = fn
        return fn
    return deco


_run_semaphore: asyncio.Semaphore | None = None


def init_semaphore() -> None:
    global _run_semaphore
    limit = config.settings.max_concurrent_runs
    _run_semaphore = asyncio.Semaphore(limit) if limit > 0 else None


class RunContext:
    """Estado vivo de uma execução + utilitários de emissão de eventos.

    Tudo o que uma etapa precisa da anterior fica em ``run.outputs``, gravado no banco:
    é o que permite retomar a run depois de reiniciar o servidor.
    """

    def __init__(self, task_input: TaskInput) -> None:
        self.task_input = task_input
        self.bus = EventBus()
        self.workspace: Optional[Path] = None
        self.task: Optional[asyncio.Task] = None
        self.queued = False
        self._has_slot = False
        self._checkpoint: Optional[asyncio.Future] = None
        self.run = RunState(
            task_id=task_input.task_id,
            title=task_input.title,
            model=task_input.model,
            repo_url=task_input.repo_url,
            repo_id=task_input.repo_id,
            base_branch=task_input.base_branch,
            steps=[
                StepState(
                    id=d["id"], phase=d["phase"], title=d["title"],
                    desc=d["desc"], type=d["type"],
                )
                for d in STEP_DEFS
            ],
        )

    # ---- dados derivados dos artefatos ----
    @property
    def branch_name(self) -> str:
        outputs = self.run.outputs
        return outputs.get("_branch") or (outputs.get("pr_result.json") or {}).get("branch_name", "")

    @property
    def delta(self) -> dict[str, Any]:
        """O que o Coder precisa corrigir (gaps do Reviewer ou pedido do PR)."""
        return self.run.outputs.get("delta_task.json") or {}

    @property
    def attempt(self) -> int:
        return self.delta.get("attempt", 1)

    @property
    def cognitive_base(self) -> str:
        return self.run.outputs.get("_cognitive_base", "")

    # ---- execução e vaga ----
    @property
    def active(self) -> bool:
        """Há uma tarefa em andamento (na fila, executando ou esperando alguém)?"""
        return self.task is not None and not self.task.done()

    async def acquire_slot(self) -> None:
        """Ocupa uma vaga de execução, esperando na fila se todas estiverem em uso."""
        if self._has_slot or _run_semaphore is None:
            return
        if not _run_semaphore.locked():
            await _run_semaphore.acquire()
            self._has_slot = True
            return
        self.queued = True
        self.emit_run()
        try:
            await _run_semaphore.acquire()
            self._has_slot = True
        finally:
            self.queued = False
            self.emit_run()

    def release_slot(self) -> None:
        """Devolve a vaga (enquanto a run espera uma pessoa ou quando termina)."""
        if self._has_slot and _run_semaphore is not None:
            self._has_slot = False
            _run_semaphore.release()

    # ---- pasta de contexto (.md) ----
    @property
    def _context_dir(self) -> Path:
        return config.RUNS_DIR / self.run.task_id / "context"

    def save_context(self, name: str, content: str) -> None:
        """Grava um .md de contexto e emite evento para a UI."""
        self._context_dir.mkdir(parents=True, exist_ok=True)
        (self._context_dir / name).write_text(content, encoding="utf-8")
        self.set_output(f"_context:{name}", content)
        self.bus.publish({"type": "context", "name": name})

    def read_context(self, name: str) -> str:
        return self.run.outputs.get(f"_context:{name}", "")

    # ---- emissão de eventos ----
    def emit_run(self) -> None:
        self.bus.publish({"type": "run", "run": self.summary()})
        database.update_run_status(self.run.task_id, self.run.status, self.run.phase, self.run.started_at)
        self.emit_card()

    def card(self) -> dict[str, Any]:
        """Dados do card no quadro: resumo da run + situação de cada etapa."""
        return {
            **self.summary(),
            "steps": [{"id": s.id, "title": s.title, "status": s.status.value} for s in self.run.steps],
        }

    def emit_card(self) -> None:
        global_bus.publish({"type": "run_updated", "run": self.card()})

    def emit_step(self, step: StepState) -> None:
        """Publica a etapa para a UI e a grava no banco."""
        self.bus.publish({"type": "step", "step": json.loads(step.model_dump_json())})
        database.save_step(self.run.task_id, step)

    def summary(self) -> dict[str, Any]:
        r = self.run
        failed = self.failed_step() if r.status == RunStatus.ERROR else None
        issue = self.task_input.issue
        return {
            "task_id": r.task_id, "title": r.title, "status": r.status.value,
            "tokens": r.tokens, "started_at": r.started_at, "ended_at": r.ended_at,
            "model": r.model, "repo_url": r.repo_url, "repo_id": r.repo_id,
            "base_branch": r.base_branch,
            "phase": r.phase,
            "pr_url": (r.outputs.get("pr_result.json") or {}).get("pr_url", ""),
            "queued": self.queued,
            "awaiting_review": any(s.extra.get("awaiting_review") for s in r.steps),
            "failed_step": failed.title if failed else "",
            "issue": issue.model_dump() if issue else None,
            "needs_completion": self.task_input.needs_completion,
            # Cópia do nome e do tipo da conexão: legível mesmo depois de a conexão mudar.
            "connection_id": self.task_input.connection_id,
            "connection_name": self.task_input.connection_name,
            "connection_kind": self.task_input.connection_kind,
            **database.issue_close_fields(r.outputs),
        }

    def failed_step(self) -> Optional[StepState]:
        """Etapa em que a run parou: a última a dar erro, de onde ela é retomada."""
        failed = [s for s in reversed(self.run.steps) if s.status == StepStatus.ERROR]
        return max(failed, key=lambda s: s.ended_at or 0, default=None)

    def log(self, step_id: str, level: LogLevel | str, msg: str) -> None:
        step = self.run.step(step_id)
        if step is None:
            return
        line = LogLine(ts=now_ts(), level=LogLevel(level), msg=msg)
        step.logs.append(line)
        self.bus.publish({
            "type": "log", "step_id": step_id,
            "line": json.loads(line.model_dump_json()),
        })
        database.save_log(self.run.task_id, step_id, line)

    def set_status(self, step_id: str, status: StepStatus) -> None:
        step = self.run.step(step_id)
        if step is None:
            return
        step.status = status
        active = status in (StepStatus.RUNNING, StepStatus.WAITING)
        if active and step.started_at is None:
            step.started_at = time.time()
        if not active:
            step.ended_at = time.time()
            for mark in WAIT_MARKS:
                step.extra.pop(mark, None)
        self.emit_step(step)
        new_phase = STEP_TO_KANBAN_PHASE.get(step_id, self.run.phase)
        if active and new_phase != self.run.phase:
            self.run.phase = new_phase
            database.update_run_status(self.run.task_id, self.run.status, new_phase)
        self.emit_card()

    def set_extra(self, step_id: str, extra: dict[str, Any]) -> None:
        step = self.run.step(step_id)
        if step is None:
            return
        step.extra.update(extra)
        self.emit_step(step)

    def clear_extra(self, step_id: str, *keys: str) -> None:
        step = self.run.step(step_id)
        if step is None:
            return
        for k in keys:
            step.extra.pop(k, None)
        self.emit_step(step)

    def reset_step(self, step_id: str, keep_logs: bool = False) -> None:
        """Volta uma etapa ao estado inicial, para ser refeita.

        Com ``keep_logs``, os logs (em memória e no banco) são preservados e, de
        ``step.extra``, só sobrevive o contador ``executions``: a nova execução aparece
        depois das anteriores. ``escalation``, ``retry_badge``, ``retry_banner``,
        ``pr_round`` e ``agent_live`` da execução anterior são descartados.
        """
        step = self.run.step(step_id)
        if step is None:
            return
        if keep_logs:
            step.extra = {k: v for k, v in step.extra.items() if k == "executions"}
        else:
            step.logs = []
            step.extra = {}
        step.status = StepStatus.PENDING
        step.attempt = 1
        step.started_at = None
        step.ended_at = None
        if not keep_logs:
            database.delete_step_logs(self.run.task_id, step_id)
        self.emit_step(step)

    def add_tokens(self, n: int) -> None:
        self.run.tokens += max(0, int(n))
        self.emit_run()
        database.update_run_tokens(self.run.task_id, self.run.tokens)

    def emit_diff(self, diff_text: str) -> None:
        self.set_output("_diff", diff_text)
        self.bus.publish({"type": "diff", "diff": diff_text})

    # ---- checkpoint ----
    def open_checkpoint(self) -> asyncio.Future:
        self._checkpoint = asyncio.get_running_loop().create_future()
        return self._checkpoint

    def resolve_checkpoint(self, result: dict[str, Any]) -> bool:
        if self._checkpoint and not self._checkpoint.done():
            self._checkpoint.set_result(result)
            return True
        return False

    def request_stop(self) -> bool:
        """Interrompe a run. Na fila, antes de começar, ela volta ao estado em que estava."""
        if not self.active or self.run.status == RunStatus.DONE:
            return False
        self.task.cancel()
        return True

    # ---- persistência de artefatos ----
    def set_output(self, name: str, value: Any) -> None:
        """Guarda um dado da run em memória e no banco."""
        self.run.outputs[name] = value
        database.update_run_outputs(self.run.task_id, self.run.outputs)

    def save_output(self, name: str, data: dict[str, Any]) -> None:
        """Guarda um contrato de handoff, também como arquivo JSON na pasta da run."""
        run_dir = config.RUNS_DIR / self.run.task_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / name).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        self.set_output(name, data)

    # ---- início e fim ----
    def begin(self, start_at: Optional[str] = None) -> int:
        """Marca a run como em execução e devolve o índice da primeira etapa a rodar."""
        first = ORDER.index(start_at) if start_at else 0
        if start_at:
            # Lida antes do reset abaixo, que descarta a escalation do Reviewer.
            escalation = self.run.step("s9").extra.get("escalation")
            if escalation:
                # O Reviewer esgotou as tentativas: tentar de novo é dar uma nova série ao Coder.
                self.save_output("delta_task.json", {
                    "task_id": self.run.task_id, "attempt": 1,
                    "gaps": escalation.get("gaps", []), "source": "escalation",
                })
                first = ORDER.index("s7")
            for step_id in ORDER[first:]:
                # As etapas de agente mantêm os logs das execuções anteriores; as outras recomeçam.
                self.reset_step(step_id, keep_logs=step_id in KEEP_LOGS_STEPS)
        self.run.status = RunStatus.RUNNING
        self.run.started_at = self.run.started_at or time.time()
        self.run.ended_at = None
        self.emit_run()
        return first

    def finish(self, status: RunStatus) -> None:
        self.run.status = status
        self.run.ended_at = time.time()
        self.emit_run()

    def fail(self, step_id: str, level: LogLevel, reason: str) -> None:
        """Encerra a run com erro, deixando a etapa atual pronta para ser retomada."""
        self.log(step_id, level, reason)
        self.set_status(step_id, StepStatus.ERROR)
        self.finish(RunStatus.ERROR)


class PipelineEngine:
    """Executa as etapas registradas, em ordem, para um ``RunContext``."""

    async def run(self, ctx: RunContext, start_at: Optional[str] = None) -> None:
        try:
            await ctx.acquire_slot()
        except asyncio.CancelledError:
            return  # parada na fila: nada começou, a run continua como estava

        i = ORDER.index(start_at) if start_at else 0
        try:
            i = ctx.begin(start_at)
            while i < len(ORDER):
                handler = HANDLERS.get(ORDER[i])
                signal = await handler(ctx) if handler else CONTINUE
                if signal == STOP:
                    ctx.finish(RunStatus.ERROR)
                    return
                if signal and signal.startswith(GOTO_PREFIX):
                    i = ORDER.index(signal[len(GOTO_PREFIX):])
                else:
                    i += 1
            ctx.finish(RunStatus.DONE)
        except asyncio.CancelledError:
            ctx.fail(ORDER[i], LogLevel.WARN, "Execução interrompida pelo usuário")
        except Exception as exc:
            ctx.fail(ORDER[i], LogLevel.ERR, f"Erro inesperado: {exc}")
        finally:
            ctx.release_slot()
            if ctx.run.status == RunStatus.DONE:
                await offload(storage.remove_workspace, ctx.run.task_id)


RUNS: dict[str, RunContext] = {}


def publish_run(ctx: RunContext) -> None:
    """Põe no ar uma run já gravada no banco: memória (``RUNS``), ``task_input.json`` e quadro.

    Separado da gravação para o cadastro de um repositório com issues publicar as runs
    importadas só depois do commit do lote inteiro.
    """
    RUNS[ctx.run.task_id] = ctx
    ctx.save_output("task_input.json", json.loads(ctx.task_input.model_dump_json()))
    ctx.emit_card()


def create_run(task_input: TaskInput) -> RunContext:
    ctx = RunContext(task_input)
    database.save_run(ctx.run, task_input)
    publish_run(ctx)
    return ctx


def get_run(task_id: str) -> Optional[RunContext]:
    return RUNS.get(task_id)
