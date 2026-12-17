"""Testes da task-10 (Push + criar Pull Request)."""
import asyncio

from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run
from app.processes import github


def _ctx():
    req = TaskInputRequest(
        title="Adicionar auth JWT",
        description="RS256, 24h, com testes.",
        repo_url="https://github.com/Bilius10/esteira_agentica_desenvolvimento",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_owner_repo_parse():
    assert github.owner_repo("https://github.com/acme/api") == ("acme", "api")
    assert github.owner_repo("github.com/acme/api.git") == ("acme", "api")


def test_pr_result_contract():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s11").status == StepStatus.DONE
    pr = ctx.run.outputs["pr_result.json"]
    assert pr["pr_url"].startswith("https://github.com/")
    assert pr["pr_number"] > 0
    assert pr["branch_name"].startswith("feat/")
    assert pr["commit_sha"]


def test_ci_panel_initialized():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    ci = ctx.run.outputs.get("_ci")
    assert ci is not None
    # O painel de CI é inicializado com build/test/lint (a task-11 os progride depois).
    assert {j["name"] for j in ci["jobs"]} == {"build", "test", "lint"}
