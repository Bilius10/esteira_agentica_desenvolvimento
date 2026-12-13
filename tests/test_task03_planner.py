"""Testes da task-03 (Planner)."""
import asyncio

from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run
from app.pipeline.steps.step03_planner import slugify


def _ctx():
    req = TaskInputRequest(
        title="Adicionar autenticação JWT ao /api/users",
        description="Token RS256, expira 24h. Criar testes unitários.",
        repo_url="https://github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_slugify():
    assert slugify("Adicionar Autenticação JWT!") == "adicionar-autenticacao-jwt"
    assert slugify("") == "mudanca"


def test_plan_output_contract():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s4").status == StepStatus.DONE
    assert "plan_output.json" in ctx.run.outputs
    plan = ctx.run.outputs["plan_output.json"]
    assert plan["branch_name"].startswith("feat/")
    assert len(plan["steps"]) >= 1
    # O Planner nunca aprova por conta própria (checkpoint desativado → "auto").
    assert plan["approved_by"] != "user"
    assert plan["pr_description"]
    # ordens sequenciais começando em 1
    orders = [s["order"] for s in plan["steps"]]
    assert orders == list(range(1, len(orders) + 1))


def test_plan_includes_test_step():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    plan = ctx.run.outputs["plan_output.json"]
    assert any("test" in s["file"].lower() for s in plan["steps"])
