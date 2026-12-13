"""Testes da task-07 (Rodar testes + compilar)."""
import asyncio

from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx():
    req = TaskInputRequest(
        title="Adicionar auth JWT",
        description="RS256, 24h, com testes.",
        repo_url="github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_test_result_contract():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s8").status == StepStatus.DONE
    assert "test_result.json" in ctx.run.outputs
    tr = ctx.run.outputs["test_result.json"]
    assert tr["status"] == "pass"
    assert tr["build_ok"] is True
    assert tr["tests_run"] >= 1
    assert tr["coverage"] > 0
    assert tr["toolchain"]


def test_coder_output_test_result_mirrored():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.outputs["coder_output.json"]["test_result"] == "pass"
