"""Testes da task-02 (Analyst: análise + base cognitiva)."""
import asyncio

from app.models import RunStatus, StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx():
    req = TaskInputRequest(
        title="Adicionar autenticação JWT ao /api/users",
        description="O token deve expirar em 24h e usar RS256. Criar testes unitários.",
        repo_url="https://github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_analyst_produces_output_and_steps_done():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))

    assert ctx.run.step("s2").status == StepStatus.DONE
    assert ctx.run.step("s3").status == StepStatus.DONE
    assert "analyst_output.json" in ctx.run.outputs

    out = ctx.run.outputs["analyst_output.json"]
    for key in ("task_id", "scope", "impacted_files", "dependencies", "constraints",
                "complexity", "cognitive_base", "task_ref"):
        assert key in out
    assert out["task_ref"] == ctx.run.task_id
    assert out["cognitive_base"] == "agents/analyst/CLAUDE.md"


def test_analyst_detects_jwt_dependency():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    out = ctx.run.outputs["analyst_output.json"]
    assert any("jsonwebtoken" in d for d in out["dependencies"])
    assert ctx.run.tokens > 0


def test_pipeline_runs_to_completion():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.status == RunStatus.DONE
    # Analyst sempre precede o Planner (s2/s3 antes de s4).
    assert ctx.run.step("s2").status == StepStatus.DONE
    assert ctx.run.step("s3").status == StepStatus.DONE
