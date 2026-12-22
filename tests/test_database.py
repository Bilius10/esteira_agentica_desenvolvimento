"""Testes da persistência SQLite das runs (app/database.py) e dos novos settings."""
import importlib.util
import inspect
import os
import sqlite3
import time
from pathlib import Path

import pytest

import app.config
from app import database
from app.config import DATA_DIR, ROOT_DIR, settings
from app.models import (
    LogLevel,
    LogLine,
    RunState,
    RunStatus,
    StepState,
    StepStatus,
    TaskInput,
)

DAY = 86400

MULTI_RUN_VARS = (
    "ESTEIRA_MAX_CONCURRENT_RUNS",
    "ESTEIRA_RUN_RETENTION_DAYS",
    "ESTEIRA_DB_PATH",
)


# ──────────────────────────────── fixtures ────────────────────────────────
@pytest.fixture
def db(monkeypatch):
    """Banco ':memory:' novo por teste, isolando o singleton do módulo."""
    monkeypatch.setattr(app.config.settings, "db_path", ":memory:")
    conn = database.init_db(":memory:")
    yield conn
    conn.close()
    # Atribuição direta: um monkeypatch.setattr aqui seria desfeito depois e
    # restauraria a conexão fechada.
    database._conn = None


def _make_run(task_id="run-1", status=RunStatus.RUNNING, started_at=1000.0, **kw):
    kw.setdefault("outputs", {})
    return RunState(
        task_id=task_id,
        title=f"Run {task_id}",
        status=status,
        started_at=started_at,
        model="sonnet",
        repo_url="github.com/acme/api",
        base_branch="main",
        **kw,
    )


def _make_task_input(task_id="run-1"):
    return TaskInput(
        task_id=task_id,
        title="Adicionar auth JWT",
        description="RS256, 24h, com testes.",
        repo_url="github.com/acme/api",
    )


def _make_step(step_id="s1", **kw):
    data = dict(
        id=step_id,
        phase="inicio",
        title="Entrada",
        desc="Valida a entrada",
        type="process",
        status=StepStatus.RUNNING,
        started_at=1000.0,
    )
    data.update(kw)
    return StepState(**data)


def _make_log(msg="ok", level=LogLevel.INFO):
    return LogLine(ts="12:00:00", level=level, msg=msg)


def _count(conn, table, run_id):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,)).fetchone()[0]


def _set_ended_at(conn, run_id, ended_at):
    with conn:
        conn.execute("UPDATE runs SET ended_at = ? WHERE id = ?", (ended_at, run_id))


def _ids(rows):
    return [r["id"] for r in rows]


# ──────────────────────────────── init_db ────────────────────────────────
def test_init_db_creates_tables_indexes_and_enables_foreign_keys(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"runs", "steps", "logs"} <= tables
    indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"idx_runs_status", "idx_runs_phase", "idx_steps_run", "idx_logs_run_step"} <= indexes
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_indexes_cover_the_expected_columns(db):
    def cols(index):
        return [r["name"] for r in db.execute(f"PRAGMA index_info({index})")]

    assert cols("idx_runs_status") == ["status"]
    assert cols("idx_runs_phase") == ["phase"]
    assert cols("idx_steps_run") == ["run_id"]
    assert cols("idx_logs_run_step") == ["run_id", "step_id"]


def test_schema_defaults_and_constraints(db):
    with db:
        db.execute("INSERT INTO runs (id, title, created_at) VALUES ('r', 'T', 1.0)")
        db.execute("INSERT INTO steps (run_id, step_id) VALUES ('r', 's1')")

    run = db.execute("SELECT status, phase, base_branch, tokens FROM runs WHERE id = 'r'").fetchone()
    assert tuple(run) == ("idle", "backlog", "main", 0)
    step = db.execute("SELECT id, status, attempt FROM steps WHERE run_id = 'r'").fetchone()
    assert isinstance(step["id"], int)
    assert step["status"] == "pending"
    assert step["attempt"] == 1

    with pytest.raises(sqlite3.IntegrityError):  # title NOT NULL
        db.execute("INSERT INTO runs (id, title, created_at) VALUES ('r2', NULL, 1.0)")
    with pytest.raises(sqlite3.IntegrityError):  # status NOT NULL
        db.execute("INSERT INTO runs (id, title, status, created_at) VALUES ('r3', 'T', NULL, 1.0)")
    with pytest.raises(sqlite3.IntegrityError):  # UNIQUE(run_id, step_id)
        db.execute("INSERT INTO steps (run_id, step_id) VALUES ('r', 's1')")
    with pytest.raises(sqlite3.IntegrityError):  # logs.step_id NOT NULL
        db.execute("INSERT INTO logs (run_id, step_id, msg) VALUES ('r', NULL, 'x')")


def test_init_db_reinitializes_closing_previous_connection(db):
    database.save_run(_make_run())
    new_conn = database.init_db(":memory:")
    try:
        assert new_conn is not db
        assert database.get_run("run-1") is None
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
    finally:
        new_conn.close()


def test_get_conn_initializes_lazily_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "db_path", ":memory:")
    monkeypatch.setattr(database, "_conn", None)
    try:
        assert database.get_run("inexistente") is None
        assert database._conn is not None
    finally:
        if database._conn is not None:
            database._conn.close()


def test_init_db_on_disk_creates_parent_dir_and_file(tmp_path):
    path = tmp_path / "sub" / "x.db"
    conn = database.init_db(str(path))
    try:
        assert path.parent.is_dir()
        assert path.exists()
        database.save_run(_make_run())
        assert database.get_run("run-1")["id"] == "run-1"
    finally:
        conn.close()
        database._conn = None


# ──────────────────────────────── runs ────────────────────────────────
def test_save_run_and_get_run_round_trip(db):
    ti = _make_task_input()
    database.save_run(_make_run(outputs={"plan": {"steps": 3}, "nota": "ação"}), task_input=ti)

    row = database.get_run("run-1")

    assert row["id"] == "run-1"
    assert row["title"] == "Run run-1"
    assert row["phase"] == "backlog"
    assert row["status"] == "running"
    assert type(row["status"]) is str
    assert row["model"] == "sonnet"
    assert row["repo_url"] == "github.com/acme/api"
    assert row["base_branch"] == "main"
    assert row["tokens"] == 0
    assert row["created_at"] == 1000.0
    assert row["ended_at"] is None
    assert row["outputs"] == {"plan": {"steps": 3}, "nota": "ação"}
    assert row["task_input"]["task_id"] == "run-1"
    assert row["task_input"]["title"] == ti.title
    assert "task_input_json" not in row and "outputs_json" not in row


def test_save_run_without_task_input_and_with_explicit_phase(db):
    database.save_run(_make_run(), phase="ambiente")

    row = database.get_run("run-1")

    assert row["phase"] == "ambiente"
    assert row["task_input"] is None


def test_save_run_upsert_preserves_created_at_phase_and_children(db):
    database.save_run(_make_run(started_at=1000.0), task_input=_make_task_input(), phase="agente")
    database.save_step("run-1", _make_step())
    database.save_log("run-1", "s1", _make_log())

    database.save_run(_make_run(status=RunStatus.DONE, started_at=2000.0, tokens=42))

    row = database.get_run("run-1")
    assert row["created_at"] == 1000.0
    assert row["phase"] == "agente"
    assert row["status"] == "done"
    assert row["tokens"] == 42
    assert row["started_at"] == 2000.0
    assert row["task_input"] is not None
    assert _count(db, "steps", "run-1") == 1
    assert _count(db, "logs", "run-1") == 1
    assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_get_run_and_get_run_full_return_none_for_unknown_id(db):
    assert database.get_run("nao-existe") is None
    assert database.get_run_full("nao-existe") is None


def test_update_run_status_sets_ended_at_only_on_final_status(db):
    database.save_run(_make_run(status=RunStatus.IDLE))

    database.update_run_status("run-1", RunStatus.RUNNING)
    row = database.get_run("run-1")
    assert row["status"] == "running"
    assert row["ended_at"] is None
    assert row["phase"] == "backlog"

    database.update_run_status("run-1", "done", phase="concluida")
    row = database.get_run("run-1")
    assert row["status"] == "done"
    assert row["ended_at"] is not None
    assert row["phase"] == "concluida"

    database.save_run(_make_run("run-2"))
    database.update_run_status("run-2", RunStatus.ERROR)
    row2 = database.get_run("run-2")
    assert row2["status"] == "error"
    assert row2["ended_at"] is not None
    assert row2["phase"] == "backlog"


def test_update_run_tokens(db):
    database.save_run(_make_run())

    database.update_run_tokens("run-1", 1234)

    assert database.get_run("run-1")["tokens"] == 1234


# ──────────────────────────── steps e logs ────────────────────────────
def test_save_step_upserts_and_get_run_full_deserializes(db):
    database.save_run(_make_run())
    database.save_step("run-1", _make_step("s1", extra={"card": {"a": 1}}))
    database.save_step("run-1", _make_step("s2", phase="agente", type="agent"))
    database.save_step(
        "run-1",
        _make_step(
            "s1",
            status=StepStatus.DONE,
            attempt=2,
            ended_at=1010.0,
            extra={"gaps": ["x"]},
            logs=[_make_log()],
        ),
    )

    assert _count(db, "steps", "run-1") == 2
    assert _count(db, "logs", "run-1") == 0  # save_step não grava step.logs

    steps = database.get_run_full("run-1")["steps"]
    assert [s["step_id"] for s in steps] == ["s1", "s2"]
    assert steps[0]["id"] < steps[1]["id"]  # upsert mantém o id original
    s1 = steps[0]
    assert s1["status"] == "done"
    assert s1["attempt"] == 2
    assert s1["ended_at"] == 1010.0
    assert s1["extra"] == {"gaps": ["x"]}
    assert s1["desc"] == "Valida a entrada"
    assert s1["type"] == "process"
    assert s1["phase"] == "inicio"
    assert s1["title"] == "Entrada"
    assert "extra_json" not in s1
    assert steps[1]["type"] == "agent"
    assert steps[1]["extra"] == {}


def test_save_log_is_append_only_and_ordered(db):
    database.save_run(_make_run())
    before = time.time()
    database.save_log("run-1", "s1", _make_log("m0", LogLevel.INFO))
    database.save_log("run-1", "s1", _make_log("m1", LogLevel.WARN))
    database.save_log("run-1", "s2", _make_log("m2", LogLevel.ERR))
    database.save_log("run-1", "s1", _make_log("m0", LogLevel.INFO))

    logs = database.get_run_full("run-1")["logs"]

    assert [entry["msg"] for entry in logs] == ["m0", "m1", "m2", "m0"]
    assert [entry["level"] for entry in logs] == ["INFO", "WARN", "ERR", "INFO"]
    assert all(type(entry["level"]) is str for entry in logs)
    assert [entry["step_id"] for entry in logs] == ["s1", "s1", "s2", "s1"]
    assert logs[0]["ts"] == "12:00:00"
    ids = [entry["id"] for entry in logs]
    assert ids == sorted(ids)
    # created_at é preenchido pelo DEFAULT do banco (segundos, sem fração).
    assert all(entry["created_at"] is not None for entry in logs)
    assert abs(float(logs[0]["created_at"]) - before) < 60


def test_save_log_requires_step_id(db):
    database.save_run(_make_run())

    with pytest.raises(sqlite3.IntegrityError):
        database.save_log("run-1", None, _make_log())

    assert database.get_run_full("run-1")["logs"] == []


# ──────────────────────── filtros e contagens ────────────────────────
def test_list_runs_orders_by_created_at_desc(db):
    database.save_run(_make_run("a", started_at=100.0))
    database.save_run(_make_run("c", started_at=300.0))
    database.save_run(_make_run("b", started_at=200.0))

    assert _ids(database.list_runs()) == ["c", "b", "a"]


def test_list_runs_filters_and_is_parametrized(db):
    database.save_run(_make_run("a", status=RunStatus.DONE, started_at=100.0))
    database.save_run(_make_run("b", status=RunStatus.RUNNING, started_at=200.0), phase="agente")
    database.save_run(_make_run("c", status=RunStatus.DONE, started_at=300.0), phase="concluida")

    assert _ids(database.list_runs(status="done")) == ["c", "a"]
    assert _ids(database.list_runs(status=RunStatus.RUNNING)) == ["b"]
    assert _ids(database.list_runs(phase="backlog")) == ["a"]
    assert _ids(database.list_runs(status="done", phase="concluida")) == ["c"]
    assert database.list_runs(status="running", phase="concluida") == []
    assert _ids(database.list_runs(limit=1, offset=1)) == ["b"]
    assert database.list_runs(status="x' OR '1'='1") == []
    assert database.list_runs(phase="x' OR '1'='1") == []
    assert len(database.list_runs()) == 3


def test_list_runs_default_limit_is_50(db):
    assert inspect.signature(database.list_runs).parameters["limit"].default == 50
    for i in range(55):
        database.save_run(_make_run(f"r{i:02d}", started_at=float(i + 1)))

    rows = database.list_runs()

    assert len(rows) == 50
    assert rows[0]["id"] == "r54"
    assert rows[-1]["id"] == "r05"


def test_count_by_phase_and_count_awaiting(db):
    assert database.count_by_phase() == {}
    assert database.count_awaiting() == 0

    database.save_run(_make_run("a", status=RunStatus.WAITING))
    database.save_run(_make_run("b", status=RunStatus.WAITING), phase="agente")
    database.save_run(_make_run("c", status=RunStatus.DONE), phase="agente")
    database.save_run(_make_run("d", status=RunStatus.RUNNING), phase="agente")

    assert database.count_by_phase() == {"backlog": 1, "agente": 3}
    assert database.count_awaiting() == 2


# ──────────────────────────────── retenção ────────────────────────────────
def test_delete_old_runs_removes_only_old_finished_runs_with_cascade(db):
    now = time.time()
    database.save_run(_make_run("old", status=RunStatus.DONE))
    database.save_run(_make_run("recent", status=RunStatus.DONE))
    database.save_run(_make_run("open", status=RunStatus.RUNNING))
    for rid in ("old", "recent", "open"):
        database.save_step(rid, _make_step())
        database.save_log(rid, "s1", _make_log())
    _set_ended_at(db, "old", now - 10 * DAY)
    _set_ended_at(db, "recent", now - 1 * DAY)

    assert database.delete_old_runs(7) == 1

    assert database.get_run("old") is None
    assert database.get_run("recent") is not None
    assert database.get_run("open") is not None
    assert _count(db, "steps", "old") == 0
    assert _count(db, "logs", "old") == 0
    assert _count(db, "steps", "recent") == 1
    assert _count(db, "logs", "open") == 1


@pytest.mark.parametrize("days", [0, -1])
def test_delete_old_runs_with_non_positive_days_is_noop(db, days):
    database.save_run(_make_run("old", status=RunStatus.DONE))
    _set_ended_at(db, "old", time.time() - 365 * DAY)

    assert database.delete_old_runs(days) == 0
    assert database.get_run("old") is not None


# ──────────────────────────── novos settings ────────────────────────────
def _load_isolated_config():
    """Carrega uma cópia isolada de app/config.py sem tocar no módulo global."""
    spec = importlib.util.spec_from_file_location("app_config_isolated", app.config.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_new_settings_types_and_default_db_path():
    assert isinstance(settings.max_concurrent_runs, int)
    assert isinstance(settings.run_retention_days, int)
    assert isinstance(settings.db_path, str)
    if os.environ.get("ESTEIRA_DB_PATH", "").strip():
        pytest.skip("ESTEIRA_DB_PATH definido no ambiente; padrão não se aplica")
    assert Path(settings.db_path) == DATA_DIR / "esteira.db"


def test_new_settings_read_from_environment(monkeypatch, tmp_path):
    custom = tmp_path / "custom.db"
    monkeypatch.setenv("ESTEIRA_MAX_CONCURRENT_RUNS", "7")
    monkeypatch.setenv("ESTEIRA_RUN_RETENTION_DAYS", "0")
    monkeypatch.setenv("ESTEIRA_DB_PATH", str(custom))

    mod = _load_isolated_config()

    assert mod.settings.max_concurrent_runs == 7
    assert mod.settings.run_retention_days == 0
    assert mod.settings.db_path == str(custom)
    assert app.config.settings is settings


def test_new_settings_fallback_when_env_is_empty(monkeypatch):
    monkeypatch.setenv("ESTEIRA_MAX_CONCURRENT_RUNS", "")
    monkeypatch.setenv("ESTEIRA_RUN_RETENTION_DAYS", "")
    monkeypatch.setenv("ESTEIRA_DB_PATH", "  ")

    mod = _load_isolated_config()

    assert mod.settings.max_concurrent_runs == 3
    assert mod.settings.run_retention_days == 30
    assert Path(mod.settings.db_path) == mod.DATA_DIR / "esteira.db"


def test_env_example_multi_run_lines_parse_when_uncommented(monkeypatch, tmp_path):
    """Descomentar as linhas do .env.example deve gerar valores válidos (sem comentário inline)."""
    text = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
    assert "# ── Multi-run" in text
    lines = [
        line[2:]
        for line in text.splitlines()
        if any(line.startswith(f"# {var}=") for var in MULTI_RUN_VARS)
    ]
    assert len(lines) == len(MULTI_RUN_VARS)
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for var in MULTI_RUN_VARS:
        # setenv + delenv: o monkeypatch registra o valor original e o restaura
        # no teardown, inclusive as chaves que _load_dotenv vier a criar.
        monkeypatch.setenv(var, "placeholder")
        monkeypatch.delenv(var)

    app.config._load_dotenv(env_file)

    assert int(os.environ["ESTEIRA_MAX_CONCURRENT_RUNS"]) == 3
    assert int(os.environ["ESTEIRA_RUN_RETENTION_DAYS"]) == 30
    assert os.environ["ESTEIRA_DB_PATH"] == "data/esteira.db"
