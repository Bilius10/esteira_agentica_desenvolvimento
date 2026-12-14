"""Engine da esteira: estado da execução, registro de etapas e laço de execução.

A engine percorre as 11 etapas na ordem. Cada etapa é um *handler* assíncrono
registrado por seu módulo (``app/pipeline/steps/stepNN_*.py``). Etapas ainda não
implementadas simplesmente não têm handler — a engine encerra ao atingir a
fronteira implementada. Isso mantém cada branch (task) coeso e incremental.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app.config import RUNS_DIR, ensure_dirs
from app.events import EventBus, now_ts
from app.models import (
    LogLevel,
    LogLine,
    RunState,
    RunStatus,
    StepState,
    StepStatus,
    TaskInput,
)

# As 6 fases da esteira (espelham o fluxo aprovado). Cada etapa pertence a uma
# fase; a UI agrupa as etapas sob a sua fase.
PHASE_DEFS: list[dict[str, str]] = [
    {"id": "inicio", "num": "1", "title": "Início do processamento", "icon": "player-play"},
    {"id": "ambiente", "num": "2", "title": "Ambiente", "icon": "git-branch"},
    {"id": "agente", "num": "3", "title": "Agente", "icon": "robot"},
    {"id": "pull_request", "num": "4", "title": "Pull request", "icon": "git-pull-request"},
    {"id": "validacao", "num": "5", "title": "Validação", "icon": "user-check"},
    {"id": "concluida", "num": "6", "title": "Concluída", "icon": "flag-check"},
]

# Definição estática das etapas, já na ORDEM DE EXECUÇÃO das fases. A branch é
# criada no Ambiente (antes do Agente), por isso s6 vem logo após s1.
STEP_DEFS: list[dict[str, str]] = [
    {"id": "s1", "phase": "inicio", "title": "Receber tarefa", "desc": "Início do processamento", "type": "ui"},
    {"id": "s6", "phase": "ambiente", "title": "Clonar repo e criar branch", "desc": "git clone + checkout -b", "type": "process"},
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

# Sinais de controle que um handler pode retornar para a engine.
CONTINUE = "continue"
STOP = "stop"            # encerra o pipeline com erro/escalada
GOTO_PREFIX = "goto:"    # ex.: "goto:s7" reinicia a partir da etapa s7 (retry)


StepHandler = Callable[["RunContext"], Awaitable[Optional[str]]]
HANDLERS: dict[str, StepHandler] = {}

# Hooks executados após o pipeline de etapas (ex.: monitor de CI — task-11).
POST_HOOKS: list[StepHandler] = []


def register(step_id: str) -> Callable[[StepHandler], StepHandler]:
    """Decorator para um módulo de etapa registrar seu handler."""

    def deco(fn: StepHandler) -> StepHandler:
        HANDLERS[step_id] = fn
        return fn

    return deco


def register_post_hook(fn: StepHandler) -> StepHandler:
    """Registra um hook pós-pipeline (executado após a última etapa)."""
    POST_HOOKS.append(fn)
    return fn


class RunContext:
    """Estado vivo de uma execução + utilitários de emissão de eventos."""

    def __init__(self, task_input: TaskInput) -> None:
        self.task_input = task_input
        self.bus = EventBus()
        self.workspace: Optional[Path] = None   # repo clonado (definido na task-05+)
        self.task: Optional[asyncio.Task] = None  # handle da engine em background
        self.stopped = False
        self._checkpoint: Optional[asyncio.Future] = None
        self._cognitive_base: str = ""   # conteúdo buscado da URL de base cognitiva (s1)
        self._agent_prompts: dict = {}   # skills customizadas por agente (UI)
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

    # ---- emissão de eventos ----
    def emit_run(self) -> None:
        self.bus.publish({"type": "run", "run": self._run_summary()})

    def emit_step(self, step: StepState) -> None:
        self.bus.publish({"type": "step", "step": json.loads(step.model_dump_json())})

    def _run_summary(self) -> dict[str, Any]:
        r = self.run
        return {
            "task_id": r.task_id, "title": r.title, "status": r.status.value,
            "tokens": r.tokens, "started_at": r.started_at, "ended_at": r.ended_at,
            "model": r.model, "repo_url": r.repo_url, "base_branch": r.base_branch,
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

    # ---- artefatos para abas da UI ----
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

    # ---- parada manual (botão 'Parar execução') ----
    def request_stop(self) -> None:
        self.stopped = True
        if self._checkpoint and not self._checkpoint.done():
            self._checkpoint.set_result({"decision": "stop"})

    # ---- persistência de artefatos de handoff ----
    def save_output(self, name: str, data: dict[str, Any]) -> Path:
        ensure_dirs()
        run_dir = RUNS_DIR / self.run.task_id
        run_dir.mkdir(parents=True, exist_ok=True)
        path = run_dir / name
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        self.run.outputs[name] = data
        return path


class PipelineEngine:
    """Executa as etapas registradas, em ordem, para um ``RunContext``."""

    async def run(self, ctx: RunContext) -> None:
        ctx.run.status = RunStatus.RUNNING
        ctx.emit_run()

        order = [d["id"] for d in STEP_DEFS]
        i = 0
        max_hops = 100  # proteção contra laços de retry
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
                    # Etapa ainda não implementada nesta branch: deixa pendente e
                    # segue (não encerra), para as fases futuras aparecerem na UI.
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
        except Exception as exc:  # pragma: no cover - salvaguarda
            ctx.run.status = RunStatus.ERROR
            ctx.run.ended_at = time.time()
            if ctx.run.steps:
                ctx.log(order[min(i, len(order) - 1)], LogLevel.ERR, f"Erro inesperado: {exc}")
            ctx.emit_run()
        finally:
            ctx.bus.close()


# ──────────────────────── registro de execuções ────────────────────────
RUNS: dict[str, RunContext] = {}


def create_run(task_input: TaskInput) -> RunContext:
    ctx = RunContext(task_input)
    RUNS[task_input.task_id] = ctx
    ctx.save_output("task_input.json", json.loads(task_input.model_dump_json()))
    return ctx


def get_run(task_id: str) -> Optional[RunContext]:
    return RUNS.get(task_id)


async def start_pipeline(ctx: RunContext) -> None:
    """Dispara a engine em background (task asyncio)."""
    engine = PipelineEngine()
    await engine.run(ctx)
