"""Task-05 (clone e feature branch)."""
import asyncio

import app.processes.git_ops as git_ops
from app.models import StepStatus
from app.pipeline import lifecycle
from app.pipeline.engine import PipelineEngine
from tests.conftest import git, make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def test_normalize_repo_url(monkeypatch):
    monkeypatch.undo()
    assert git_ops.normalize_repo_url("github.com/a/b") == "https://github.com/a/b"
    assert git_ops.normalize_repo_url("https://github.com/a/b") == "https://github.com/a/b"
    assert git_ops.normalize_repo_url("git@github.com:a/b.git") == "git@github.com:a/b.git"


def test_tarefas_de_mesmo_titulo_nao_disputam_a_branch(origin):
    a, b = run(make_ctx("Busca de médicos")), run(make_ctx("Busca de médicos"))
    assert a.run.step("s6").status == b.run.step("s6").status == StepStatus.DONE
    assert a.branch_name == f"feat/busca-de-medicos-{a.run.task_id[:6]}"
    branches = git(origin, "branch", "--format=%(refname:short)").splitlines()
    assert {a.branch_name, b.branch_name} <= set(branches)


def test_clone_que_falhou_pode_ser_refeito(origin):
    away = origin.with_suffix(".fora")
    origin.rename(away)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s6" and ctx.workspace is None
    away.rename(origin)

    async def main():
        lifecycle.retry(ctx)
        await ctx.task
    asyncio.run(main())
    assert ctx.run.status.value == "done"
