"""Testes da task-04 (Checkpoint: aprovação do plano)."""
import asyncio

from app.models import RunStatus, StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx(checkpoint=True):
    req = TaskInputRequest(
        title="Adicionar auth JWT",
        description="Token RS256, 24h, com testes.",
        repo_url="https://github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = checkpoint
    return create_run(ti)


async def _wait_for(ctx, step_id, status, tries=200):
    for _ in range(tries):
        s = ctx.run.step(step_id)
        if s and s.status == status:
            return True
        await asyncio.sleep(0.01)
    return False


def test_checkpoint_approve():
    async def main():
        ctx = _ctx(checkpoint=True)
        task = asyncio.create_task(PipelineEngine().run(ctx))
        assert await _wait_for(ctx, "s5", StepStatus.WAITING)
        assert ctx.run.status == RunStatus.WAITING
        assert ctx.resolve_checkpoint({"decision": "approve"})
        await task
        assert ctx.run.step("s5").status == StepStatus.DONE
        assert ctx.run.outputs["plan_output.json"]["approved_by"] == "user"
    asyncio.run(main())


def test_checkpoint_disabled_is_skipped():
    async def main():
        ctx = _ctx(checkpoint=False)
        await PipelineEngine().run(ctx)
        assert ctx.run.step("s5").status == StepStatus.SKIPPED
        assert ctx.run.outputs["plan_output.json"]["approved_by"] == "auto"
    asyncio.run(main())


def test_checkpoint_reject_replans_then_approve():
    async def main():
        ctx = _ctx(checkpoint=True)
        task = asyncio.create_task(PipelineEngine().run(ctx))
        assert await _wait_for(ctx, "s5", StepStatus.WAITING)
        ctx.resolve_checkpoint({"decision": "reject", "feedback": "use também refresh token"})

        # Espera o replan efetivamente ocorrer (o plano passa a conter o passo de feedback).
        async def plan_has_feedback():
            for _ in range(300):
                plan = ctx.run.outputs.get("plan_output.json", {})
                if any("feedback" in s["action"].lower() for s in plan.get("steps", [])):
                    return True
                await asyncio.sleep(0.01)
            return False

        assert await plan_has_feedback()
        assert await _wait_for(ctx, "s5", StepStatus.WAITING)
        ctx.resolve_checkpoint({"decision": "approve"})
        await task
        assert ctx.run.step("s5").status == StepStatus.DONE
    asyncio.run(main())


def test_checkpoint_stop():
    async def main():
        ctx = _ctx(checkpoint=True)
        task = asyncio.create_task(PipelineEngine().run(ctx))
        assert await _wait_for(ctx, "s5", StepStatus.WAITING)
        ctx.resolve_checkpoint({"decision": "stop"})
        await task
        assert ctx.run.status == RunStatus.ERROR
    asyncio.run(main())
