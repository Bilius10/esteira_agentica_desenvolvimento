"""Task-11 (CI do PR)."""
import asyncio

from app.models import RunStatus
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx, pr_info


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def test_ci_green_run_done():
    ctx = run(make_ctx())
    ci = ctx.run.outputs["ci_result.json"]
    assert ctx.run.status == RunStatus.DONE and ci["status"] == "success"
    assert {j["name"] for j in ci["jobs"]} == {"build", "test"}


def test_ci_fail_run_error(github):
    github.checks = [{"name": "build", "bucket": "pass"}, {"name": "test", "bucket": "fail"}]
    github.views = [pr_info()]
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.ERROR
    assert ctx.run.outputs["ci_result.json"]["status"] == "failure"
    assert ctx.run.step("s12").extra["fail_badge"]


def test_repositorio_sem_ci_segue_para_o_review(github):
    github.checks = []
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert any("não tem CI" in l.msg for l in ctx.run.step("s12").logs)
