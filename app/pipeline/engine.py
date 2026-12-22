"""Engine da esteira: estado da execução, registro de etapas e laço de execução.

A engine percorre as etapas na ordem. Cada etapa é um *handler* assíncrono
registrado por seu módulo (``app/pipeline/steps/stepNN_*.py``). Etapas ainda não
implementadas simplesmente não têm handler — a engine encerra ao atingir a
fronteira implementada. Isso mantém cada branch (task) coeso e incremental.

Arquitetura de contexto: cada agente grava um arquivo .md na pasta de contexto
do run (``data/runs/<task_id>/context/``) como artefato canônico do handoff
(legível e exibido na aba Artefatos da UI). O orquestrador lê esse .md e injeta
o conteúdo no prompt do próximo agente, citando o arquivo de origem — assim o
handoff é determinístico e cada agente permanece isolado (sem acesso a disco).
"""
from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app.config import RUNS_DIR, ensure_dirs, settings
from app import database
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

PHASE_DEFS: list[dict[str, str]] = [
    {"id": "inicio", "num": "1", "title": "Início do processamento", "icon": "player-play"},
    {"id": "ambiente", "num": "2", "title": "Ambiente", "icon": "git-branch"},
    {"id": "agente", "num": "3", "title": "Agente", "icon": "robot"},
    {"id": "pull_request", "num": "4", "title": "Pull request", "icon": "git-pull-request"},
    {"id": "validacao", "num": "5", "title": "Validação", "icon": "user-check"},
    {"id": "concluida", "num": "6", "title": "Concluída", "icon": "flag-check"},
]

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


StepHandler = Callable[["RunContext"], Awaitable[Optional[str]]]
HANDLERS: dict[str, StepHandler] = {}

# Hooks executados após o pipeline de etapas (ex.: monitor de CI — task-11).
POST_HOOKS: list[StepHandler] = []


def register(step_id: str) -> Callable[[StepHandler], StepHandler]:
    def deco(fn: StepHandler) -> StepHandler:
        HANDLERS[step_id] = fn
        return fn
    return deco


def register_post_hook(fn: StepHandler) -> StepHandler:
    """Registra um hook pós-pipeline (executado após a última etapa)."""
    POST_HOOKS.append(fn)
    return fn


_run_semaphore: asyncio.Semaphore | None = None


def init_semaphore() -> None:
    global _run_semaphore
    limit = settings.max_concurrent_runs
    _run_semaphore = asyncio.Semaphore(limit if limit > 0 else 999)


class RunContext:
    """Estado vivo de uma execução + utilitários de emissão de eventos."""

    def __init__(self, task_input: TaskInput) -> None:
        self.task_input = task_input
        self.bus = EventBus()
        self.workspace: Optional[Path] = None
        self.task: Optional[asyncio.Task] = None
        self.stopped = False
        self._checkpoint: Optional[asyncio.Future] = None
        self._agent_proc: Optional[Any] = None
        self._cognitive_base: str = ""
        self._agent_prompts: dict = {}
        self.start_at: Optional[str] = None  # step_id para iniciar (resume)
        self.run = RunState(
            task_id=task_input.task_id,
            title=task_input.title,
            model=task_input.model,
            repo_url=task_input.repo_url,
            base_branch=task_input.base_branch,
            steps=[
                StepState(
                    id=d["id"], phase=d["phase"], title=d["title"],
                    desc=d["desc"], type=d["type"],
                )
                for d in STEP_DEFS
            ],
        )

    # ---- pasta de contexto (.md) ----
    @property
    def context_dir(self) -> Path:
        d = RUNS_DIR / self.run.task_id / "context"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def save_context(self, name: str, content: str) -> Path:
        """Grava um .md de contexto e emite evento para a UI."""
        path = self.context_dir / name
        path.write_text(content, encoding="utf-8")
        self.run.outputs[f"_context:{name}"] = content
        self.bus.publish({"type": "context", "name": name, "content": content})
        return path

    def read_context(self, name: str) -> str:
        """Lê um .md de contexto (disco ou memória)."""
        in_mem = self.run.outputs.get(f"_context:{name}")
        if in_mem is not None:
            return in_mem
        path = RUNS_DIR / self.run.task_id / "context" / name
        if path.exists():
            return path.read_text(encoding="utf-8")
        return ""

    def list_context_files(self) -> list[dict[str, str]]:
        """Lista os .md de contexto com nome e conteúdo."""
        files = []
        ctx = RUNS_DIR / self.run.task_id / "context"
        if ctx.exists():
            for f in sorted(ctx.iterdir()):
                if f.is_file() and f.suffix == ".md":
                    files.append({"name": f.name, "content": f.read_text(encoding="utf-8")})
        # fallback: in-memory
        if not files:
            for key, val in self.run.outputs.items():
                if key.startswith("_context:") and isinstance(val, str):
                    files.append({"name": key.split(":", 1)[1], "content": val})
        return files

    # ---- emissão de eventos ----
    def emit_run(self) -> None:
        self.bus.publish({"type": "run", "run": self._run_summary()})
        database.update_run_status(self.run.task_id, self.run.status.value, self.run.phase)

    def emit_step(self, step: StepState) -> None:
        self.bus.publish({"type": "step", "step": json.loads(step.model_dump_json())})

    def _run_summary(self) -> dict[str, Any]:
        r = self.run
        return {
            "task_id": r.task_id, "title": r.title, "status": r.status.value,
            "tokens": r.tokens, "started_at": r.started_at, "ended_at": r.ended_at,
            "model": r.model, "repo_url": r.repo_url, "base_branch": r.base_branch,
            "phase": r.phase,
        }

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
        if status == StepStatus.RUNNING and step.started_at is None:
            step.started_at = time.time()
        if status in (StepStatus.DONE, StepStatus.ERROR, StepStatus.SKIPPED):
            step.ended_at = time.time()
        self.emit_step(step)
        database.save_step(self.run.task_id, step)
        new_phase = STEP_TO_KANBAN_PHASE.get(step_id, self.run.phase)
        if status == StepStatus.RUNNING and new_phase != self.run.phase:
            old_phase = self.run.phase
            self.run.phase = new_phase
            database.update_run_status(self.run.task_id, self.run.status.value, new_phase)
            global_bus.publish({
                "type": "run_phase_changed",
                "task_id": self.run.task_id,
                "phase": new_phase,
                "prev_phase": old_phase,
            })

    def set_extra(self, step_id: str, extra: dict[str, Any]) -> None:
        step = self.run.step(step_id)
        if step is None:
            return
        step.extra.update(extra)
        self.emit_step(step)

    def reset_step(self, step_id: str) -> None:
        """Volta uma etapa ao estado inicial (usado no retry)."""
        step = self.run.step(step_id)
        if step is None:
            return
        step.logs = []
        step.extra = {}
        step.status = StepStatus.PENDING
        step.started_at = None
        step.ended_at = None
        self.emit_step(step)

    def clear_extra(self, step_id: str, *keys: str) -> None:
        step = self.run.step(step_id)
        if step is None:
            return
        for k in keys:
            step.extra.pop(k, None)
        self.emit_step(step)

    def add_tokens(self, n: int) -> None:
        self.run.tokens += max(0, int(n))
        self.emit_run()
        database.update_run_tokens(self.run.task_id, self.run.tokens)

    def emit_diff(self, diff_text: str) -> None:
        self.run.outputs["_diff"] = diff_text
        self.bus.publish({"type": "diff", "diff": diff_text})

    def emit_ci(self, ci: dict[str, Any]) -> None:
        self.run.outputs["_ci"] = ci
        self.bus.publish({"type": "ci", "ci": ci})

    # ---- checkpoint (task-04) ----
    def open_checkpoint(self) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        self._checkpoint = loop.create_future()
        return self._checkpoint

    def resolve_checkpoint(self, result: dict[str, Any]) -> bool:
        if self._checkpoint and not self._checkpoint.done():
            self._checkpoint.set_result(result)
            return True
        return False

    def request_stop(self) -> None:
        self.stopped = True
        if self._checkpoint and not self._checkpoint.done():
            self._checkpoint.set_result({"decision": "stop"})
        if self._agent_proc is not None:
            try:
                self._agent_proc.terminate()
            except ProcessLookupError:
                pass
        if self.task and not self.task.done():
            self.task.cancel()

    # ---- persistência de artefatos JSON (uso interno da engine) ----
    def save_output(self, name: str, data: dict[str, Any]) -> Path:
        ensure_dirs()
        run_dir = RUNS_DIR / self.run.task_id
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / name
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        self.run.outputs[name] = data
        return path

    # ---- cleanup ao encerrar ----
    def cleanup(self) -> None:
        from app.processes import docker_ops
        docker_ops.cleanup(self.run.task_id)
        if self.workspace and self.workspace.exists():
            shutil.rmtree(self.workspace, ignore_errors=True)


class PipelineEngine:
    """Executa as etapas registradas, em ordem, para um ``RunContext``."""

    async def run(self, ctx: RunContext) -> None:
        ctx.run.status = RunStatus.RUNNING
        ctx.emit_run()

        order = [d["id"] for d in STEP_DEFS]
        # Resume: pula etapas anteriores ao start_at
        if ctx.start_at and ctx.start_at in order:
            i = order.index(ctx.start_at)
        else:
            i = 0
        max_hops = 100
        hops = 0
        try:
            while i < len(order) and hops < max_hops:
                hops += 1
                if ctx.stopped:
                    cur = ctx.run.step(order[min(i, len(order) - 1)])
                    if cur and cur.status == StepStatus.RUNNING:
                        ctx.set_status(cur.id, StepStatus.ERROR)
                    ctx.log(order[min(i, len(order) - 1)], LogLevel.WARN, "Execução interrompida pelo usuário")
                    ctx.run.status = RunStatus.ERROR
                    ctx.run.ended_at = time.time()
                    ctx.emit_run()
                    return
                step_id = order[i]
                handler = HANDLERS.get(step_id)
                if handler is None:
                    i += 1
                    continue
                signal = await handler(ctx)
                if signal and signal.startswith(GOTO_PREFIX):
                    target = signal[len(GOTO_PREFIX):]
                    if target in order:
                        i = order.index(target)
                        continue
                if signal == STOP:
                    ctx.run.status = RunStatus.ERROR
                    ctx.run.ended_at = time.time()
                    ctx.emit_run()
                    return
                i += 1

            # Hooks pós-pipeline (monitor de CI etc.) só rodam se chegamos ao fim ok.
            reached_end = i >= len(order)
            if ctx.run.status == RunStatus.RUNNING and reached_end and not ctx.stopped:
                for hook in POST_HOOKS:
                    sig = await hook(ctx)
                    if sig == STOP:
                        ctx.run.status = RunStatus.ERROR
                        ctx.run.ended_at = time.time()
                        ctx.emit_run()
                        return

            if ctx.run.status == RunStatus.RUNNING:
                ctx.run.status = RunStatus.DONE
                ctx.run.ended_at = time.time()
                ctx.emit_run()
        except asyncio.CancelledError:
            cur = ctx.run.step(order[min(i, len(order) - 1)])
            if cur and cur.status == StepStatus.RUNNING:
                ctx.set_status(cur.id, StepStatus.ERROR)
            ctx.log(order[min(i, len(order) - 1)], LogLevel.WARN, "Execução interrompida pelo usuário")
            ctx.run.status = RunStatus.ERROR
            ctx.run.ended_at = time.time()
            ctx.emit_run()
        except Exception as exc:
            ctx.run.status = RunStatus.ERROR
            ctx.run.ended_at = time.time()
            if ctx.run.steps:
                ctx.log(order[min(i, len(order) - 1)], LogLevel.ERR, f"Erro inesperado: {exc}")
            ctx.emit_run()
        finally:
            global_bus.publish({
                "type": "run_completed",
                "task_id": ctx.run.task_id,
                "status": ctx.run.status.value,
            })
            if ctx.run.status == RunStatus.DONE:
                ctx.cleanup()
            ctx.bus.close()


RUNS: dict[str, RunContext] = {}


def create_run(task_input: TaskInput) -> RunContext:
    ctx = RunContext(task_input)
    RUNS[task_input.task_id] = ctx
    ctx.save_output("task_input.json", json.loads(task_input.model_dump_json()))
    database.save_run(ctx.run, task_input)
    global_bus.publish({"type": "run_created", "run": ctx._run_summary()})
    return ctx


def get_run(task_id: str) -> Optional[RunContext]:
    return RUNS.get(task_id)


async def start_pipeline(ctx: RunContext) -> None:
    if _run_semaphore is not None:
        await _run_semaphore.acquire()
    try:
        engine = PipelineEngine()
        await engine.run(ctx)
    finally:
        if _run_semaphore is not None:
            _run_semaphore.release()


async def resume_pipeline(ctx: RunContext, step_id: str) -> None:
    """Retoma a pipeline a partir de um step específico (retry manual)."""
    order = [d["id"] for d in STEP_DEFS]
    if step_id not in order:
        return
    ctx.reset_step(step_id)
    for s in ctx.run.steps:
        idx_s = order.index(s.id) if s.id in order else -1
        idx_target = order.index(step_id)
        if idx_s > idx_target:
            ctx.reset_step(s.id)
    ctx.stopped = False
    ctx.start_at = step_id
    ctx.run.status = RunStatus.RUNNING
    ctx.run.ended_at = None
    ctx.bus = EventBus()
    ctx.emit_run()
    engine = PipelineEngine()
    await engine.run(ctx)


def restore_runs() -> None:
    """Restaura runs do SQLite no startup. Runs 'running' vao para 'error' (crash recovery)."""
    for row in database.list_runs(limit=500):
        if row["status"] in ("running",):
            database.update_run_status(row["id"], "error", row.get("phase"))
