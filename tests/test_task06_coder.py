"""Testes da task-06 (Coder)."""
import asyncio

from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx():
    req = TaskInputRequest(
        title="Adicionar auth JWT ao /api/users",
        description="RS256, 24h, validar sub/iat/exp. Criar testes unitários.",
        repo_url="github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_coder_output_contract():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s7").status == StepStatus.DONE
    assert "coder_output.json" in ctx.run.outputs
    out = ctx.run.outputs["coder_output.json"]
    assert out["attempt"] == 1
    # O Coder marca "pending"; a task-07 preenche depois (pass/fail/build_error).
    assert out["test_result"] in ("pending", "pass", "fail", "build_error")
    assert out["files_changed"]          # ao menos um arquivo de código
    assert out["tests_written"]          # ao menos um arquivo de teste
    assert out["cognitive_base"] == "agents/coder/CLAUDE.md"


def test_coder_emits_diff():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    diff = ctx.run.outputs.get("_diff", "")
    assert "diff --git" in diff
    assert "+" in diff


def test_coder_logs_file_creation():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    logs = ctx.run.step("s7").logs
    assert any("Criando" in l.msg or "Escrevendo testes" in l.msg for l in logs)
