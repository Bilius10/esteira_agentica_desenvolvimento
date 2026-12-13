"""Testes da task-01 (Receber Tarefa)."""
import asyncio
import json

from app.models import TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401  (registra handlers)
from app.pipeline.engine import PipelineEngine, create_run
from app.models import StepStatus, RunStatus


def _task_input() -> TaskInput:
    req = TaskInputRequest(
        title="Adicionar auth JWT ao /api/users",
        description="Token RS256, expira 24h, validar sub/iat/exp, com testes.",
        repo_url="https://github.com/acme/api",
        base_branch="main",
        model="claude-sonnet-4-5",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False  # auto-aprova: evita pausa no checkpoint
    return ti


def test_task_id_is_generated():
    ti = _task_input()
    assert ti.task_id and len(ti.task_id) >= 8


def test_step01_runs_and_marks_done():
    ti = _task_input()
    ctx = create_run(ti)
    asyncio.run(PipelineEngine().run(ctx))

    s1 = ctx.run.step("s1")
    assert s1 is not None
    assert s1.status == StepStatus.DONE
    assert len(s1.logs) > 0
    # Run encerra como DONE ao atingir a fronteira de etapas implementadas.
    assert ctx.run.status == RunStatus.DONE


def test_task_input_json_persisted():
    ti = _task_input()
    ctx = create_run(ti)
    assert "task_input.json" in ctx.run.outputs
    data = ctx.run.outputs["task_input.json"]
    assert data["title"] == ti.title
    assert json.loads(json.dumps(data))  # serializável


def test_validation_requires_fields():
    import pytest
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        TaskInputRequest(title="", description="x", repo_url="y")
