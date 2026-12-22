"""Testes de integração da camada de persistência SQLite (banco :memory:)."""
import pytest
from app import database
from app.models import LogLine, LogLevel, RunState, RunStatus, StepState, StepStatus, TaskInput


@pytest.fixture(autouse=True)
def memory_db():
    database.init_db(":memory:")
    yield
    if database._conn:
        database._conn.close()
        database._conn = None


def _make_run(task_id="run-1", title="Test Run", status=RunStatus.IDLE, phase="backlog"):
    return RunState(
        task_id=task_id,
        title=title,
        status=status,
        phase=phase,
        model="opus",
        repo_url="https://github.com/test/repo",
    )


def _make_task_input(task_id="run-1"):
    return TaskInput(
        task_id=task_id,
        title="Test Run",
        description="desc",
        repo_url="https://github.com/test/repo",
    )


def test_init_db():
    rows = database._fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    names = {r["name"] for r in rows}
    assert "runs" in names
    assert "steps" in names
    assert "logs" in names


def test_save_and_get_run():
    run = _make_run()
    ti = _make_task_input()
    database.save_run(run, ti)
    got = database.get_run("run-1")
    assert got is not None
    assert got["id"] == "run-1"
    assert got["title"] == "Test Run"
    assert got["status"] == "idle"
    assert got["phase"] == "backlog"


def test_list_runs_by_status():
    for i, st in enumerate(["running", "done", "error"]):
        r = _make_run(task_id=f"r-{i}", status=RunStatus(st))
        database.save_run(r)
    rows = database.list_runs(status="running")
    assert len(rows) == 1
    assert rows[0]["id"] == "r-0"


def test_list_runs_by_phase():
    for i, ph in enumerate(["analise", "analise", "desenvolvimento"]):
        r = _make_run(task_id=f"r-{i}", phase=ph)
        database.save_run(r, phase=ph)
    rows = database.list_runs(phase="analise")
    assert len(rows) == 2


def test_count_by_phase():
    for i, ph in enumerate(["backlog", "analise", "analise", "concluida"]):
        r = _make_run(task_id=f"r-{i}", phase=ph)
        database.save_run(r, phase=ph)
    counts = database.count_by_phase()
    assert counts.get("analise") == 2
    assert counts.get("backlog") == 1
    assert counts.get("concluida") == 1


def test_save_and_get_steps():
    r = _make_run()
    database.save_run(r)
    step = StepState(id="s1", phase="inicio", title="Receber tarefa", desc="desc", type="ui")
    step.status = StepStatus.DONE
    database.save_step("run-1", step)
    full = database.get_run_full("run-1")
    assert len(full["steps"]) == 1
    assert full["steps"][0]["step_id"] == "s1"
    assert full["steps"][0]["status"] == "done"


def test_save_and_get_logs():
    r = _make_run()
    database.save_run(r)
    line = LogLine(ts="12:00:00", level=LogLevel.INFO, msg="Hello")
    database.save_log("run-1", "s1", line)
    full = database.get_run_full("run-1")
    assert len(full["logs"]) == 1
    assert full["logs"][0]["msg"] == "Hello"


def test_update_run_status():
    r = _make_run()
    database.save_run(r)
    database.update_run_status("run-1", "running", "analise")
    got = database.get_run("run-1")
    assert got["status"] == "running"
    assert got["phase"] == "analise"


def test_ended_at_acompanha_o_status():
    database.save_run(_make_run())
    database.update_run_status("run-1", "error")
    assert database.get_run("run-1")["ended_at"]
    database.update_run_status("run-1", "running", started_at=5.0)
    got = database.get_run("run-1")
    assert got["ended_at"] is None and got["started_at"] == 5.0


def test_delete_run_leva_etapas_e_logs():
    database.save_run(_make_run())
    database.save_log("run-1", "s1", LogLine(ts="12:00:00", level=LogLevel.INFO, msg="x"))
    database.delete_run("run-1")
    assert database.get_run("run-1") is None
    assert database._fetchall("SELECT * FROM logs") == []


def test_count_by_status():
    for i, st in enumerate(["waiting", "running", "waiting"]):
        database.save_run(_make_run(task_id=f"r-{i}", status=RunStatus(st)))
    assert database.count_by_status() == {"waiting": 2, "running": 1}
