"""Testes de integração do engine multi-run (semáforo, persistência, fases)."""
import asyncio
import pytest
from unittest.mock import patch, AsyncMock

from app import database
from app.models import RunStatus, StepStatus, TaskInput
from app.pipeline.engine import (
    RunContext, PipelineEngine, HANDLERS, STEP_TO_KANBAN_PHASE,
    create_run, init_semaphore, _run_semaphore,
)
from app.events import global_bus


@pytest.fixture(autouse=True)
def memory_db():
    database.init_db(":memory:")
    yield
    if database._conn:
        database._conn.close()
        database._conn = None


def _make_input(task_id="t1"):
    return TaskInput(
        task_id=task_id,
        title="Test",
        description="desc",
        repo_url="https://github.com/test/repo",
    )


@pytest.mark.asyncio
async def test_concurrent_runs_within_limit():
    with patch("app.pipeline.engine.settings") as mock_settings:
        mock_settings.max_concurrent_runs = 2
        init_semaphore()
        from app.pipeline.engine import _run_semaphore as sem
        assert sem._value == 2

        acquired = []

        async def _dummy_run(n):
            await sem.acquire()
            acquired.append(n)
            await asyncio.sleep(0.01)
            sem.release()

        await asyncio.gather(_dummy_run(1), _dummy_run(2))
        assert len(acquired) == 2


@pytest.mark.asyncio
async def test_concurrent_runs_over_limit():
    with patch("app.pipeline.engine.settings") as mock_settings:
        mock_settings.max_concurrent_runs = 1
        init_semaphore()
        from app.pipeline.engine import _run_semaphore as sem

        order = []
        event = asyncio.Event()

        async def _run_a():
            await sem.acquire()
            order.append("a_start")
            event.set()
            await asyncio.sleep(0.05)
            order.append("a_end")
            sem.release()

        async def _run_b():
            await event.wait()
            await sem.acquire()
            order.append("b_start")
            sem.release()

        await asyncio.gather(_run_a(), _run_b())
        assert order == ["a_start", "a_end", "b_start"]


@pytest.mark.asyncio
async def test_run_persists_to_sqlite():
    ctx = create_run(_make_input("persist-1"))
    row = database.get_run("persist-1")
    assert row is not None
    assert row["title"] == "Test"
    assert row["status"] == "idle"


@pytest.mark.asyncio
async def test_phase_updates_on_step_change():
    ctx = create_run(_make_input("phase-1"))
    assert ctx.run.phase == "backlog"

    ctx.set_status("s2", StepStatus.RUNNING)
    assert ctx.run.phase == "analise"

    ctx.set_status("s7", StepStatus.RUNNING)
    assert ctx.run.phase == "desenvolvimento"

    row = database.get_run("phase-1")
    assert row["phase"] == "desenvolvimento"
