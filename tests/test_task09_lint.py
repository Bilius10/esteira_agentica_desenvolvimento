"""Testes da task-09 (Lint + Format)."""
import asyncio

from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx(lint=True):
    req = TaskInputRequest(
        title="Adicionar auth JWT",
        description="RS256, 24h, com testes.",
        repo_url="github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    ti.settings.lint_enabled = lint
    return create_run(ti)


def test_lint_runs_and_formats():
    ctx = _ctx(lint=True)
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s10").status == StepStatus.DONE
    lr = ctx.run.outputs["lint_result.json"]
    assert lr["toolchain"]
    assert lr["files_formatted"]
    assert lr["skipped"] is False


def test_lint_disabled_is_skipped():
    ctx = _ctx(lint=False)
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s10").status == StepStatus.SKIPPED
    assert ctx.run.outputs["lint_result.json"]["skipped"] is True
