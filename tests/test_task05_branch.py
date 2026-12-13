"""Testes da task-05 (Criar Feature Branch)."""
import asyncio

from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run
from app.processes import git_ops


def _ctx():
    req = TaskInputRequest(
        title="Adicionar auth JWT ao /api/users",
        description="RS256, 24h, com testes.",
        repo_url="github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_normalize_repo_url():
    assert git_ops.normalize_repo_url("github.com/a/b") == "https://github.com/a/b"
    assert git_ops.normalize_repo_url("https://github.com/a/b") == "https://github.com/a/b"
    assert git_ops.normalize_repo_url("git@github.com:a/b.git") == "git@github.com:a/b.git"


def test_branch_created_simulated():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    s6 = ctx.run.step("s6")
    assert s6.status == StepStatus.DONE
    assert getattr(ctx, "branch_status") == "created"
    assert getattr(ctx, "branch_name").startswith("feat/")
    # log contém o comando git
    assert any("git checkout -b" in l.msg for l in s6.logs)
