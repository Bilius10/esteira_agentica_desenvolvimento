"""Task-02 (Analyst: análise + skill do agente)."""
import asyncio

from app.models import StepStatus
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx


def test_analyst_produces_output_and_steps_done(agents):
    ctx = make_ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s2").status == ctx.run.step("s3").status == StepStatus.DONE

    out = ctx.run.outputs["analyst_output.json"]
    assert out["impacted_files"] == ["app/auth.py"] and out["dependencies"] == ["pyjwt"]
    assert out["task_ref"] == ctx.run.task_id
    assert out["cognitive_base"] == "agents/analyst/CLAUDE.md"
    assert ctx.run.tokens == 4 * 300
    # O Analyst enxerga o repositório de verdade: árvore e arquivos-chave.
    prompt = agents.prompts("analyst")[0]
    assert "requirements.txt" in prompt and "pyjwt" in prompt


def test_skill_enviada_com_a_tarefa_substitui_a_padrao(agents):
    ctx = make_ctx()
    ctx.task_input.agent_prompts = {"analyst": "Você é o **Analyst** da casa."}
    asyncio.run(PipelineEngine().run(ctx))
    assert "Skill enviada com a tarefa" in ctx.run.step("s3").logs[0].msg
