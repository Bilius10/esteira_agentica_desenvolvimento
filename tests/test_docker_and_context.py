"""Testes da nova arquitetura: Docker step + arquivos de contexto .md."""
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


def test_docker_step_runs_in_simulated():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    step = ctx.run.step("s6b")
    assert step is not None
    assert step.status == StepStatus.DONE


def test_context_files_generated():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    # Analyst, Planner e Coder devem gerar contextos .md
    assert "_context:analyst_context.md" in ctx.run.outputs
    assert "_context:planner_context.md" in ctx.run.outputs
    assert "_context:coder_context.md" in ctx.run.outputs


def test_context_content_is_markdown():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    analyst_md = ctx.run.outputs["_context:analyst_context.md"]
    assert "# Análise da Tarefa" in analyst_md
    assert "## Escopo" in analyst_md


def test_planner_context_has_steps():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    planner_md = ctx.run.outputs["_context:planner_context.md"]
    assert "# Plano de Implementação" in planner_md
    assert "## Passos" in planner_md


def test_coder_context_has_files():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    coder_md = ctx.run.outputs["_context:coder_context.md"]
    assert "# Resultado da Implementação" in coder_md
    assert "## Arquivos modificados" in coder_md


def test_cleanup_runs_without_error():
    """Cleanup deve rodar sem erro mesmo em modo simulado."""
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    # Pipeline chama cleanup no finally — se chegou aqui, não deu erro
    assert ctx.run.status.value in ("done", "error")
