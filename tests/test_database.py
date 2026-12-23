"""Testes de integração da camada de persistência SQLite (banco :memory:)."""
import sqlite3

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


def _repo_data(slug="acme/api", full_name="Acme/Api", **over):
    return {"slug": slug, "full_name": full_name, "url": f"https://github.com/{full_name}",
            "base_branch": "develop", **over}


def _run_columns():
    return [r["name"] for r in database._fetchall("PRAGMA table_info(runs)")]


def test_init_db():
    rows = database._fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    names = {r["name"] for r in rows}
    assert "runs" in names
    assert "steps" in names
    assert "logs" in names
    assert "repos" in names
    assert "repo_id" in _run_columns()


def test_init_db_duas_vezes_no_mesmo_arquivo(tmp_path):
    path = str(tmp_path / "esteira.db")
    database.init_db(path)
    database.save_run(_make_run(), _make_task_input())
    database.init_db(path)
    assert _run_columns().count("repo_id") == 1
    assert database.get_run("run-1")["title"] == "Test Run"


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


# ── repositórios ──
def test_create_repo_ida_e_volta():
    created = database.create_repo(_repo_data(checkpoint_enabled=False))
    got = database.get_repo_by_slug("acme/api")
    assert got["id"] == created["id"]
    assert (got["full_name"], got["url"], got["base_branch"]) == (
        "Acme/Api", "https://github.com/Acme/Api", "develop")
    assert got["checkpoint_enabled"] is False and got["lint_enabled"] is True
    assert (got["model"], got["effort"], got["retry_max"]) == ("default", "medium", 3)
    assert got["created_at"] and got["updated_at"] is None
    assert database.get_repo(created["id"]) == got
    assert database.get_repo(999) is None
    assert database.get_repo_by_slug("outro/repo") is None

    with pytest.raises(sqlite3.IntegrityError):
        database.create_repo(_repo_data(full_name="ACME/API"))
    assert len(database.list_repos()) == 1


def test_save_run_grava_e_preserva_o_repo_id():
    repo = database.create_repo(_repo_data())
    run = _make_run()
    run.repo_id = repo["id"]
    database.save_run(run, _make_task_input())
    assert database.get_run("run-1")["repo_id"] == repo["id"]

    run.repo_id = None
    run.title = "Outro título"
    database.save_run(run)                         # COALESCE: o vínculo não se perde
    got = database.get_run("run-1")
    assert got["repo_id"] == repo["id"] and got["title"] == "Outro título"
    assert database.list_runs()[0]["repo_id"] == repo["id"]


def test_list_runs_filtra_por_repo_id():
    api = database.create_repo(_repo_data())
    web = database.create_repo(_repo_data(slug="acme/web", full_name="Acme/Web"))
    for task_id, repo_id in (("api-1", api["id"]), ("api-2", api["id"]),
                             ("web-1", web["id"]), ("sem-repo", None)):
        run = _make_run(task_id=task_id)
        run.repo_id = repo_id
        database.save_run(run)

    assert sorted(r["id"] for r in database.list_runs(repo_id=api["id"])) == ["api-1", "api-2"]
    assert all(r["repo_id"] == api["id"] for r in database.list_runs(repo_id=api["id"]))
    assert [r["id"] for r in database.list_runs(repo_id=web["id"])] == ["web-1"]
    # Sem filtro (aba "Todos"): todas as runs, inclusive a sem vínculo.
    assert sorted(r["id"] for r in database.list_runs()) == ["api-1", "api-2", "sem-repo", "web-1"]
    assert database.list_runs(repo_id=999) == []


def test_list_runs_repo_id_combina_com_status_e_limit():
    api = database.create_repo(_repo_data())
    web = database.create_repo(_repo_data(slug="acme/web", full_name="Acme/Web"))
    specs = (
        ("api-antiga", api["id"], RunStatus.RUNNING, 10.0),
        ("api-nova", api["id"], RunStatus.RUNNING, 30.0),
        ("api-feita", api["id"], RunStatus.DONE, 20.0),
        ("web-rodando", web["id"], RunStatus.RUNNING, 40.0),
    )
    for task_id, repo_id, status, created in specs:
        run = _make_run(task_id=task_id, status=status)
        run.repo_id = repo_id
        run.started_at = created          # save_run usa started_at como created_at
        database.save_run(run)

    rows = database.list_runs(status="running", repo_id=api["id"])
    assert [r["id"] for r in rows] == ["api-nova", "api-antiga"]
    rows = database.list_runs(status="running", repo_id=api["id"], limit=1)
    assert [r["id"] for r in rows] == ["api-nova"]
    rows = database.list_runs(status=RunStatus.DONE, repo_id=api["id"])
    assert [r["id"] for r in rows] == ["api-feita"]
    assert database.list_runs(status="done", repo_id=web["id"]) == []


def test_list_repos_traz_a_contagem_de_tarefas():
    api = database.create_repo(_repo_data())
    database.create_repo(_repo_data(slug="acme/web", full_name="acme/Web"))
    for i in range(2):
        run = _make_run(task_id=f"r-{i}")
        run.repo_id = api["id"]
        database.save_run(run)
    database.save_run(_make_run(task_id="sem-repo"))

    listing = database.list_repos()
    assert [r["slug"] for r in listing] == ["acme/api", "acme/web"]
    assert {r["slug"]: r["task_count"] for r in listing} == {"acme/api": 2, "acme/web": 0}
    assert database.count_repo_runs(api["id"]) == 2


def test_link_run_repo_so_altera_runs_sem_vinculo():
    first = database.create_repo(_repo_data())
    second = database.create_repo(_repo_data(slug="acme/web", full_name="Acme/Web"))
    database.save_run(_make_run(), _make_task_input())

    pending = database.runs_without_repo()
    assert [r["id"] for r in pending] == ["run-1"]
    assert pending[0]["task_input"]["title"] == "Test Run"
    assert pending[0]["repo_url"] == "https://github.com/test/repo"

    assert database.link_run_repo("run-1", first["id"]) is True
    assert database.link_run_repo("run-1", second["id"]) is False
    assert database.get_run("run-1")["repo_id"] == first["id"]
    assert database.runs_without_repo() == []
    assert database.link_run_repo("nao-existe", first["id"]) is False


def test_runs_without_repo_vem_da_mais_recente_para_a_mais_antiga():
    for i, created in enumerate((10.0, 30.0, 20.0)):
        run = _make_run(task_id=f"r-{i}")
        run.started_at = created          # save_run usa started_at como created_at
        database.save_run(run)
    assert [r["id"] for r in database.runs_without_repo()] == ["r-1", "r-2", "r-0"]


def test_update_repo_defaults_nao_altera_a_identidade():
    repo = database.create_repo(_repo_data())
    updated = database.update_repo_defaults(repo["id"], {
        "base_branch": "release", "model": "haiku", "lint_enabled": False, "retry_max": 9,
        "slug": "x/y", "url": "https://github.com/x/y", "full_name": "x/y",
    })
    assert (updated["slug"], updated["url"], updated["full_name"]) == (
        "acme/api", "https://github.com/Acme/Api", "Acme/Api")
    assert (updated["base_branch"], updated["model"], updated["retry_max"]) == ("release", "haiku", 9)
    assert updated["lint_enabled"] is False and updated["checkpoint_enabled"] is True
    assert updated["updated_at"]
    assert database.update_repo_defaults(999, {"base_branch": "x"}) is None


def test_delete_repo():
    repo = database.create_repo(_repo_data())
    database.delete_repo(repo["id"])
    assert database.get_repo(repo["id"]) is None
    assert database.list_repos() == []
