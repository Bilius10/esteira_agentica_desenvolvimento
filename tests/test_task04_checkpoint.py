"""Task-04 (Checkpoint): aprovar, pedir ajuste e parar."""
import asyncio

from app import database
from app.models import RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx
from tests.test_lifecycle import until, wait_checkpoint


def test_checkpoint_approve():
    async def main():
        ctx = make_ctx(checkpoint=True)
        lifecycle.start(ctx)
        await wait_checkpoint(ctx)
        assert ctx.run.phase == database.get_run(ctx.run.task_id)["phase"] == "aprovacao"
        assert ctx.run.step("s5").extra["checkpoint"]["branch_name"] == ctx.branch_name
        assert ctx.resolve_checkpoint({"decision": "approve"})
        assert not ctx.resolve_checkpoint({"decision": "approve"})
        await ctx.task
        assert ctx.run.step("s5").status == StepStatus.DONE
        assert ctx.run.outputs["plan_output.json"]["approved_by"] == "user"
    asyncio.run(main())


def test_checkpoint_disabled_is_skipped():
    ctx = make_ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s5").status == StepStatus.SKIPPED
    assert ctx.run.outputs["plan_output.json"]["approved_by"] == "auto"


def test_planner_recebe_o_plano_rejeitado_e_todos_os_feedbacks(agents):
    async def main():
        ctx = make_ctx(checkpoint=True)
        lifecycle.start(ctx)
        for n, feedback in enumerate(["use refresh token", "e cubra o logout"], start=1):
            await until(lambda: len(agents.prompts("planner")) == n and ctx.run.status == RunStatus.WAITING)
            ctx.resolve_checkpoint({"decision": "reject", "feedback": feedback})
        await until(lambda: len(agents.prompts("planner")) == 3 and ctx.run.status == RunStatus.WAITING)
        first, _, third = agents.prompts("planner")
        assert "Plano rejeitado" not in first
        assert "# Plano de Implementação" in third
        assert "1. use refresh token" in third and "2. e cubra o logout" in third
        ctx.resolve_checkpoint({"decision": "approve"})
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
        assert ctx.run.outputs["_plan_feedback"] == []            # não vaza para a próxima rodada
    asyncio.run(main())


def test_parar_no_checkpoint_permite_retry():
    async def main():
        ctx = make_ctx(checkpoint=True)
        lifecycle.start(ctx)
        await wait_checkpoint(ctx)
        ctx.request_stop()
        await ctx.task
        assert ctx.run.status == RunStatus.ERROR and ctx.failed_step().id == "s5"
        assert "checkpoint" not in ctx.run.step("s5").extra
        lifecycle.retry(ctx)
        await wait_checkpoint(ctx)
        ctx.resolve_checkpoint({"decision": "approve"})
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
    asyncio.run(main())
