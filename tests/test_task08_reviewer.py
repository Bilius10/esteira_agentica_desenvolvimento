"""Testes da task-08 (Reviewer: completude, retry e escalada)."""
import asyncio

import pytest

from app.config import settings
from app.models import RunStatus, StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx(retry_max=3):
    req = TaskInputRequest(
        title="Adicionar auth JWT",
        description="RS256, 24h, validar sub/iat/exp. Criar testes.",
        repo_url="github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    ti.settings.retry_max = retry_max
    return create_run(ti)


@pytest.fixture(autouse=True)
def _reset_force_fail():
    old = settings.force_fail
    yield
    settings.force_fail = old


def test_reviewer_complete_happy_path():
    settings.force_fail = 0
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s9").status == StepStatus.DONE
    assert "review_output.json" in ctx.run.outputs
    rev = ctx.run.outputs["review_output.json"]
    assert rev["complete"] is True
    assert rev["gaps"] == []
    assert rev["verified_files"]


def test_reviewer_retry_then_complete():
    settings.force_fail = 1  # falha só a 1ª tentativa
    ctx = _ctx(retry_max=3)
    asyncio.run(PipelineEngine().run(ctx))
    # gerou delta_task no retry e terminou completo
    assert "delta_task.json" in ctx.run.outputs
    assert ctx.run.outputs["review_output.json"]["complete"] is True
    assert ctx.run.outputs["coder_output.json"]["attempt"] >= 2
    assert ctx.run.step("s9").status == StepStatus.DONE


def test_reviewer_escalates_after_max_attempts():
    settings.force_fail = 3  # falha todas as 3 tentativas
    ctx = _ctx(retry_max=3)
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.status == RunStatus.ERROR
    assert ctx.run.step("s9").status == StepStatus.ERROR
    assert ctx.run.step("s9").extra.get("escalation")
    assert "delta_task.json" in ctx.run.outputs
