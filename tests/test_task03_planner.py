"""Task-03 (Planner): plano, branch real e replanejamento."""
import asyncio

from app.models import StepStatus
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def test_plan_output_contract(agents):
    ctx = run(make_ctx())
    plan = ctx.run.outputs["plan_output.json"]
    assert ctx.run.step("s4").status == StepStatus.DONE
    assert [s["order"] for s in plan["steps"]] == [1, 2]
    assert plan["pr_description"] and plan["cognitive_base"] == "agents/planner/CLAUDE.md"
    assert "# Análise da Tarefa" in agents.prompts("planner")[0]


def test_plano_mostra_a_branch_que_existe(agents):
    agents.sequence("planner", {"branch_name": "feat/inventada", "steps": [{"order": 1, "action": "x"}]})
    ctx = run(make_ctx())
    assert ctx.run.outputs["plan_output.json"]["branch_name"] == ctx.branch_name
    assert ctx.branch_name in ctx.read_context("planner_context.md")


def test_sem_passos_e_erro(agents):
    agents.sequence("planner", {"steps": []})
    assert run(make_ctx()).failed_step().id == "s4"
