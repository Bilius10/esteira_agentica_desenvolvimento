"""Testes da task-11 (CI Monitor + desfecho)."""
import asyncio

import pytest

from app.config import settings
from app.models import RunStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx():
    req = TaskInputRequest(
        title="Adicionar auth JWT",
        description="RS256, 24h, com testes.",
        repo_url="https://github.com/Bilius10/esteira_agentica_desenvolvimento",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


@pytest.fixture(autouse=True)
def _reset():
    old = settings.force_ci_fail
    yield
    settings.force_ci_fail = old


def test_ci_green_run_done():
    settings.force_ci_fail = False
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.status == RunStatus.DONE
    ci = ctx.run.outputs["ci_result.json"]
    assert ci["status"] == "success"
    assert all(j["status"] in ("success", "skipped") for j in ci["jobs"])


def test_ci_fail_run_error():
    settings.force_ci_fail = True
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.status == RunStatus.ERROR
    ci = ctx.run.outputs["ci_result.json"]
    assert ci["status"] == "failure"
    assert any(j["status"] == "failure" for j in ci["jobs"])
