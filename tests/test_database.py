"""Testes de integração da camada de persistência SQLite (banco :memory:)."""
import json
import sqlite3
import uuid

import pytest
from app import database
from app.models import (
    IssueInfo,
    LogLevel,
    LogLine,
    RunState,
    RunStatus,
    StepState,
    StepStatus,
    TaskInput,
)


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


def _table_names():
    rows = database._fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    return {r["name"] for r in rows}


def _imported_input(task_id, number, repo_id, title="Issue importada"):
    return TaskInput(
        task_id=task_id, title=title, description="",
        repo_url="https://github.com/Acme/Api", repo_id=repo_id,
        issue=IssueInfo(number=number, url=f"https://github.com/Acme/Api/issues/{number}",
                        labels=["bug"]),
        needs_completion=True,
    )


def _builder(*specs):
    """``build_runs`` que cria uma run para cada (task_id, número da issue)."""
    def build(repo_id):
        result = []
        for task_id, number in specs:
            run = _make_run(task_id=task_id)
            run.repo_id = repo_id
            result.append((run, _imported_input(task_id, number, repo_id)))
        return result
    return build


def test_init_db():
    names = _table_names()
    assert "runs" in names
    assert "steps" in names
    assert "logs" in names
    assert "repos" in names
    assert "repo_id" in _run_columns()


def test_init_db_cria_repo_issues():
    assert "repo_issues" in _table_names()
    columns = {r["name"] for r in database._fetchall("PRAGMA table_info(repo_issues)")}
    assert {"repo_id", "issue_number", "title", "url", "state", "run_id",
            "created_at", "updated_at"} <= columns
    indexes = {r["name"] for r in database._fetchall("PRAGMA index_list(repo_issues)")}
    assert "idx_repo_issues_run" in indexes


def test_init_db_duas_vezes_no_mesmo_arquivo(tmp_path):
    path = str(tmp_path / "esteira.db")
    database.init_db(path)
    database.save_run(_make_run(), _make_task_input())
    database.init_db(path)
    assert _run_columns().count("repo_id") == 1
    assert database.get_run("run-1")["title"] == "Test Run"


def test_init_db_em_banco_antigo_acrescenta_repo_issues_sem_perder_dados(tmp_path):
    path = tmp_path / "antigo.db"
    raw = sqlite3.connect(path)
    raw.executescript("""
        CREATE TABLE runs (
            id              TEXT PRIMARY KEY,
            title           TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'idle',
            phase           TEXT NOT NULL DEFAULT 'backlog',
            model           TEXT,
            repo_url        TEXT,
            base_branch     TEXT DEFAULT 'main',
            tokens          INTEGER DEFAULT 0,
            created_at      REAL NOT NULL,
            started_at      REAL,
            ended_at        REAL,
            task_input_json TEXT,
            outputs_json    TEXT,
            repo_id         INTEGER REFERENCES repos(id)
        );
        CREATE TABLE repos (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            slug               TEXT NOT NULL UNIQUE,
            full_name          TEXT NOT NULL,
            url                TEXT NOT NULL,
            base_branch        TEXT NOT NULL DEFAULT 'main',
            model              TEXT NOT NULL DEFAULT 'default',
            effort             TEXT NOT NULL DEFAULT 'medium',
            checkpoint_enabled INTEGER NOT NULL DEFAULT 1,
            lint_enabled       INTEGER NOT NULL DEFAULT 1,
            retry_max          INTEGER NOT NULL DEFAULT 3,
            cognitive_base_url TEXT NOT NULL DEFAULT '',
            created_at         REAL NOT NULL,
            updated_at         REAL
        );
    """)
    old_input = json.loads(_make_task_input("old-1").model_dump_json())
    old_input.pop("issue")            # registros antigos não tinham os campos
    old_input.pop("needs_completion")
    raw.execute(
        "INSERT INTO runs (id, title, created_at, task_input_json, outputs_json) "
        "VALUES (?, ?, ?, ?, ?)",
        ("old-1", "Antiga", 1.0, json.dumps(old_input), "{}"),
    )
    raw.commit()
    raw.close()

    database.init_db(str(path))
    database.init_db(str(path))       # idempotente

    assert "repo_issues" in _table_names()
    assert _run_columns().count("repo_id") == 1
    row = database.get_run("old-1")
    assert row["title"] == "Antiga"
    [listed] = database.list_runs()
    assert listed["issue"] is None and listed["needs_completion"] is False
    assert listed["issue_closed"] is False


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


# ── issues importadas ──
def test_create_repo_with_issues_grava_tudo_numa_transacao():
    ignored = [{"number": 5, "title": "Adicionar busca", "url": "https://github.com/Acme/Api/issues/5"}]
    repo = database.create_repo_with_issues(
        _repo_data(), _builder(("run-3", 3), ("run-8", 8)), ignored)
    assert repo["slug"] == "acme/api" and repo["task_count"] == 2

    records = database.list_repo_issues(repo["id"])
    assert [(r["issue_number"], r["state"], r["run_id"]) for r in records] == [
        (3, "imported", "run-3"), (5, "ignored", None), (8, "imported", "run-8")]
    assert records[0]["title"] == "Issue importada"
    assert records[0]["url"] == "https://github.com/Acme/Api/issues/3"
    assert records[1]["title"] == "Adicionar busca"
    assert all(r["created_at"] for r in records)

    row = database.get_run("run-3")
    assert (row["repo_id"], row["phase"], row["status"]) == (repo["id"], "backlog", "idle")
    assert row["task_input"]["needs_completion"] is True
    assert row["task_input"]["issue"]["number"] == 3


def test_issue_repetida_no_mesmo_repo_desfaz_tudo():
    with pytest.raises(sqlite3.IntegrityError):
        database.create_repo_with_issues(
            _repo_data(), _builder(("run-a", 3), ("run-b", 3)), [])
    assert database.list_repos() == []
    assert database.list_runs() == []
    assert database._fetchall("SELECT * FROM repo_issues") == []


def test_create_repo_with_issues_exige_a_issue_de_origem():
    def build(repo_id):
        run = _make_run(task_id="manual")
        run.repo_id = repo_id
        return [(run, _make_task_input("manual"))]

    with pytest.raises(ValueError):
        database.create_repo_with_issues(_repo_data(), build, [])
    assert database.list_repos() == [] and database.list_runs() == []


def test_slug_repetido_desfaz_o_lote():
    database.create_repo(_repo_data())
    with pytest.raises(sqlite3.IntegrityError):
        database.create_repo_with_issues(
            _repo_data(full_name="ACME/API"), _builder(("run-3", 3)), [{"number": 5}])
    assert len(database.list_repos()) == 1
    assert database.list_runs() == []
    assert database._fetchall("SELECT * FROM repo_issues") == []


def test_delete_run_marca_a_issue_como_excluida():
    repo = database.create_repo_with_issues(_repo_data(), _builder(("run-3", 3)), [])
    database.delete_run("run-3")
    assert database.get_run("run-3") is None
    [record] = database.list_repo_issues(repo["id"])
    assert (record["issue_number"], record["state"], record["run_id"]) == (3, "deleted", None)
    assert record["updated_at"]


def test_delete_repo_apaga_os_registros_de_issue():
    repo = database.create_repo_with_issues(
        _repo_data(), _builder(), [{"number": 5, "title": "x", "url": ""}])
    assert len(database.list_repo_issues(repo["id"])) == 1
    database.delete_repo(repo["id"])
    assert database.get_repo(repo["id"]) is None
    assert database.list_repo_issues(repo["id"]) == []


def test_list_runs_expoe_issue_e_needs_completion():
    database.save_run(_make_run(task_id="manual"), _make_task_input("manual"))
    database.save_run(_make_run(task_id="sem-input"))
    database.create_repo_with_issues(_repo_data(), _builder(("importada", 12)), [])

    rows = {r["id"]: r for r in database.list_runs()}
    assert rows["manual"]["issue"] is None and rows["manual"]["needs_completion"] is False
    assert rows["sem-input"]["issue"] is None and rows["sem-input"]["needs_completion"] is False
    imported = rows["importada"]
    assert imported["needs_completion"] is True
    assert imported["issue"]["number"] == 12
    assert imported["issue"]["url"] == "https://github.com/Acme/Api/issues/12"
    assert imported["issue"]["labels"] == ["bug"]
    assert "issue_json" not in imported


# ── fechamento da issue de origem ──
def test_list_runs_expoe_issue_closed():
    cases = {
        "fechada": ({"issue_close.json": {"closed": True}}, True),
        "ja-fechada": ({"issue_close.json": {"already_closed": True}}, True),
        "falhou": ({"issue_close.json": {"closed": False, "error": "x"}}, False),
        "sem-artefato": ({}, False),
    }
    for task_id, (outputs, _) in cases.items():
        database.save_run(_make_run(task_id=task_id, status=RunStatus.DONE, phase="concluida"))
        database.update_run_outputs(task_id, outputs)

    rows = {r["id"]: r["issue_closed"] for r in database.list_runs()}
    assert rows == {task_id: expected for task_id, (_, expected) in cases.items()}
    assert all(type(value) is bool for value in rows.values())


def test_issue_close_fields():
    off = {"issue_closed": False, "issue_close_error": ""}
    assert database.issue_close_fields(None) == off
    assert database.issue_close_fields({}) == off
    assert database.issue_close_fields({"issue_close.json": "inválido"}) == off
    assert database.issue_close_fields({"issue_close.json": {"closed": True}}) == {
        "issue_closed": True, "issue_close_error": ""}
    assert database.issue_close_fields({"issue_close.json": {"already_closed": True}}) == {
        "issue_closed": True, "issue_close_error": ""}
    assert database.issue_close_fields(
        {"issue_close.json": {"closed": False, "error": "HTTP 502"}}) == {
        "issue_closed": False, "issue_close_error": "HTTP 502"}


# ── busca de issues novas ──
def _import_item(task_id, number, repo_id, seen_hash="h1"):
    """Item de ``import_repo_issues``: (run, task_input, seen_hash)."""
    run = _make_run(task_id=task_id)
    run.repo_id = repo_id
    return run, _imported_input(task_id, number, repo_id), seen_hash


def test_migracao_adiciona_colunas_de_busca_desligadas(tmp_path):
    path = tmp_path / "antigo.db"
    raw = sqlite3.connect(path)
    raw.executescript("""
        CREATE TABLE runs (
            id              TEXT PRIMARY KEY,
            title           TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'idle',
            phase           TEXT NOT NULL DEFAULT 'backlog',
            model           TEXT,
            repo_url        TEXT,
            base_branch     TEXT DEFAULT 'main',
            tokens          INTEGER DEFAULT 0,
            created_at      REAL NOT NULL,
            started_at      REAL,
            ended_at        REAL,
            task_input_json TEXT,
            outputs_json    TEXT,
            repo_id         INTEGER REFERENCES repos(id)
        );
        CREATE TABLE repos (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            slug               TEXT NOT NULL UNIQUE,
            full_name          TEXT NOT NULL,
            url                TEXT NOT NULL,
            base_branch        TEXT NOT NULL DEFAULT 'main',
            model              TEXT NOT NULL DEFAULT 'default',
            effort             TEXT NOT NULL DEFAULT 'medium',
            checkpoint_enabled INTEGER NOT NULL DEFAULT 1,
            lint_enabled       INTEGER NOT NULL DEFAULT 1,
            retry_max          INTEGER NOT NULL DEFAULT 3,
            cognitive_base_url TEXT NOT NULL DEFAULT '',
            created_at         REAL NOT NULL,
            updated_at         REAL
        );
        CREATE TABLE repo_issues (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_id      INTEGER NOT NULL REFERENCES repos(id),
            issue_number INTEGER NOT NULL,
            title        TEXT NOT NULL DEFAULT '',
            url          TEXT NOT NULL DEFAULT '',
            state        TEXT NOT NULL CHECK (state IN ('imported', 'ignored', 'deleted')),
            run_id       TEXT REFERENCES runs(id) ON DELETE SET NULL,
            created_at   REAL NOT NULL,
            updated_at   REAL,
            UNIQUE (repo_id, issue_number)
        );
    """)
    raw.execute(
        "INSERT INTO repos (slug, full_name, url, created_at) VALUES (?, ?, ?, ?)",
        ("acme/api", "Acme/Api", "https://github.com/Acme/Api", 1.0),
    )
    raw.execute(
        "INSERT INTO repo_issues (repo_id, issue_number, title, url, state, run_id, created_at) "
        "VALUES (1, 3, 'Antiga', '', 'ignored', NULL, 1.0)"
    )
    raw.commit()
    raw.close()

    database.init_db(str(path))
    repo = database.get_repo(1)
    assert repo["full_name"] == "Acme/Api"
    assert repo["sync_issues"] is False
    assert repo["last_sync_at"] is None and repo["last_sync_error"] == ""
    [record] = database.list_repo_issues(1)
    assert record["seen_hash"] is None and record["title"] == "Antiga"
    assert database.list_sync_repos() == []

    database.init_db(str(path))       # idempotente
    columns = [r["name"] for r in database._fetchall("PRAGMA table_info(repos)")]
    assert columns.count("sync_issues") == 1 and columns.count("last_sync_error") == 1
    issue_columns = [r["name"] for r in database._fetchall("PRAGMA table_info(repo_issues)")]
    assert issue_columns.count("seen_hash") == 1
    assert database.get_repo(1)["sync_issues"] is False


def test_issue_fingerprint_muda_com_titulo_ou_corpo():
    base = database.issue_fingerprint("Título", "corpo")
    assert base == database.issue_fingerprint("Título", "corpo")
    assert len(base) == 64
    assert base != database.issue_fingerprint("Título", "outro corpo")
    assert base != database.issue_fingerprint("Outro título", "corpo")
    assert database.issue_fingerprint("ab", "") != database.issue_fingerprint("a", "b")


def test_create_repo_with_issues_grava_seen_hash():
    repo = database.create_repo_with_issues(
        _repo_data(), _builder(("run-3", 3)), [{"number": 5, "title": "x", "url": ""}])
    records = {r["issue_number"]: r for r in database.list_repo_issues(repo["id"])}
    assert records[3]["seen_hash"] == database.issue_fingerprint("Issue importada", "")
    assert records[5]["seen_hash"] is None


def test_import_repo_issues_nao_duplica():
    repo = database.create_repo(_repo_data())
    first = database.import_repo_issues(repo["id"], [_import_item("run-3", 3, repo["id"])])
    assert first == ["run-3"]
    again = database.import_repo_issues(repo["id"], [_import_item("run-3b", 3, repo["id"], "h2")])
    assert again == []

    assert [r["id"] for r in database.list_runs()] == ["run-3"]
    assert database.get_run("run-3b") is None
    [record] = database.list_repo_issues(repo["id"])
    assert (record["issue_number"], record["state"], record["run_id"], record["seen_hash"]) == (
        3, "imported", "run-3", "h1")
    row = database.get_run("run-3")
    assert (row["status"], row["phase"], row["repo_id"]) == ("idle", "backlog", repo["id"])


def test_import_repo_issues_pula_ignored_e_deleted():
    repo = database.create_repo_with_issues(
        _repo_data(), _builder(("run-3", 3)), [{"number": 5, "title": "x", "url": ""}])
    database.delete_run("run-3")
    items = [_import_item("novo-3", 3, repo["id"]), _import_item("novo-5", 5, repo["id"]),
             _import_item("novo-7", 7, repo["id"])]
    assert database.import_repo_issues(repo["id"], items) == ["novo-7"]
    states = {r["issue_number"]: r["state"] for r in database.list_repo_issues(repo["id"])}
    assert states == {3: "deleted", 5: "ignored", 7: "imported"}
    assert [r["id"] for r in database.list_runs()] == ["novo-7"]


def test_import_repo_issues_desfaz_a_run_quando_o_registro_falha():
    # Repositório inexistente: o registro da issue viola a chave estrangeira.
    run, task_input, seen_hash = _import_item("orfa", 3, None)
    assert database.import_repo_issues(999, [(run, task_input, seen_hash)]) == []
    assert database.get_run("orfa") is None
    assert database._fetchall("SELECT * FROM repo_issues") == []


def test_import_repo_issues_exige_a_issue_de_origem():
    repo = database.create_repo(_repo_data())
    run = _make_run(task_id="manual")
    with pytest.raises(ValueError):
        database.import_repo_issues(repo["id"], [(run, _make_task_input("manual"), "h")])
    assert database.list_runs() == []


def test_update_repo_defaults_grava_sync_issues():
    repo = database.create_repo(_repo_data())
    assert repo["sync_issues"] is False
    assert repo["last_sync_at"] is None and repo["last_sync_error"] == ""
    assert database.list_sync_repos() == []

    updated = database.update_repo_defaults(repo["id"], {"sync_issues": True})
    assert updated["sync_issues"] is True
    assert [r["id"] for r in database.list_sync_repos()] == [repo["id"]]

    database.update_repo_defaults(repo["id"], {"sync_issues": False})
    assert database.get_repo(repo["id"])["sync_issues"] is False
    assert database.list_sync_repos() == []

    other = database.create_repo(_repo_data(slug="acme/web", full_name="Acme/Web",
                                            sync_issues=True))
    assert other["sync_issues"] is True
    assert [r["id"] for r in database.list_sync_repos()] == [other["id"]]


def test_set_repo_sync_result_e_update_repo_issue_seen():
    repo = database.create_repo_with_issues(_repo_data(), _builder(("run-3", 3)), [])
    database.set_repo_sync_result(repo["id"], 123.0, "Falha ao falar com o GitHub")
    got = database.get_repo(repo["id"])
    assert (got["last_sync_at"], got["last_sync_error"]) == (123.0, "Falha ao falar com o GitHub")
    database.set_repo_sync_result(repo["id"], 456.0, "")
    got = database.get_repo(repo["id"])
    assert (got["last_sync_at"], got["last_sync_error"]) == (456.0, "")

    database.update_repo_issue_seen(repo["id"], 3, "Título novo", "abc")
    [record] = database.list_repo_issues(repo["id"])
    assert (record["title"], record["seen_hash"], record["state"]) == ("Título novo", "abc", "imported")
    assert record["updated_at"]


# ── conexões de LLM ──
def _connection(name="Claude (CLI)", connection_id=None):
    return database.create_connection({"id": connection_id or str(uuid.uuid4()),
                                       "kind": "claude_cli", "name": name, "base_url": ""})


def _connection_input(task_id, connection_id):
    return TaskInput(task_id=task_id, title=f"Run {task_id}", description="desc",
                     repo_url="https://github.com/test/repo", connection_id=connection_id)


def _migrate(name="Claude (CLI)", connection_id=None):
    return database.migrate_initial_connection(connection_id or str(uuid.uuid4()), name,
                                               "claude_cli")


def test_init_db_cria_connections_sem_coluna_de_chave():
    columns = {r["name"] for r in database._fetchall("PRAGMA table_info(connections)")}
    assert columns == {"id", "kind", "name", "base_url", "created_at", "updated_at",
                       "last_test_at", "last_test_ok", "last_test_message"}
    assert not any("key" in c or "secret" in c for c in columns)
    repo_columns = [r["name"] for r in database._fetchall("PRAGMA table_info(repos)")]
    assert repo_columns.count("connection_id") == 1
    indexes = {r["name"] for r in database._fetchall("PRAGMA index_list(repos)")}
    assert "idx_repos_connection" in indexes


def test_banco_antigo_ganha_connections_e_repos_connection_id(tmp_path):
    path = tmp_path / "antigo.db"
    raw = sqlite3.connect(path)
    raw.executescript("""
        CREATE TABLE repos (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            slug               TEXT NOT NULL UNIQUE,
            full_name          TEXT NOT NULL,
            url                TEXT NOT NULL,
            base_branch        TEXT NOT NULL DEFAULT 'main',
            model              TEXT NOT NULL DEFAULT 'default',
            effort             TEXT NOT NULL DEFAULT 'medium',
            checkpoint_enabled INTEGER NOT NULL DEFAULT 1,
            lint_enabled       INTEGER NOT NULL DEFAULT 1,
            retry_max          INTEGER NOT NULL DEFAULT 3,
            cognitive_base_url TEXT NOT NULL DEFAULT '',
            created_at         REAL NOT NULL,
            updated_at         REAL
        );
    """)
    raw.execute("INSERT INTO repos (slug, full_name, url, created_at) VALUES (?, ?, ?, ?)",
                ("acme/api", "Acme/Api", "https://github.com/Acme/Api", 1.0))
    raw.commit()
    raw.close()

    database.init_db(str(path))
    database.init_db(str(path))       # idempotente
    assert "connections" in _table_names()
    assert "meta" in _table_names()
    columns = [r["name"] for r in database._fetchall("PRAGMA table_info(repos)")]
    assert columns.count("connection_id") == 1
    repo = database.get_repo(1)
    assert repo["full_name"] == "Acme/Api" and repo["connection_id"] is None
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) is None


def test_init_db_cria_meta_e_preserva_a_marca(tmp_path):
    columns = {r["name"] for r in database._fetchall("PRAGMA table_info(meta)")}
    assert columns == {"key", "value"}
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) is None

    path = str(tmp_path / "esteira.db")
    database.init_db(path)
    assert _migrate() is None
    database.init_db(path)            # reabrir o banco não apaga a marca
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_SKIPPED
    database.save_run(_make_run(), _make_task_input())
    assert _migrate() is None and database.count_connections() == 0


def test_conexao_ida_e_volta():
    cid = str(uuid.uuid4())
    created = _connection("Claude", cid)
    assert (created["id"], created["kind"], created["name"], created["base_url"]) == (
        cid, "claude_cli", "Claude", "")
    assert created["last_test_ok"] is None and created["last_test_message"] == ""
    assert created["created_at"] and created["updated_at"] is None
    assert database.get_connection(cid) == created
    assert database.get_connection(str(uuid.uuid4())) is None
    _connection("alfa")
    assert [c["name"] for c in database.list_connections()] == ["alfa", "Claude"]
    assert database.count_connections() == 2

    updated = database.update_connection(cid, {"name": "Novo", "kind": "ollama"})
    assert (updated["name"], updated["kind"]) == ("Novo", "claude_cli") and updated["updated_at"]
    assert database.update_connection("nao-existe", {"name": "x"}) is None

    database.set_connection_test(cid, 10.0, False, "sem login")
    got = database.get_connection(cid)
    assert (got["last_test_at"], got["last_test_ok"], got["last_test_message"]) == (10.0, False, "sem login")
    database.set_connection_test(cid, 11.0, True, "")
    assert database.get_connection(cid)["last_test_ok"] is True

    database.delete_connection(cid)
    assert database.get_connection(cid) is None and database.count_connections() == 1


def test_connection_usage_ignora_runs_concluidas():
    cid = _connection()["id"]
    repo = database.create_repo(_repo_data(connection_id=cid))
    database.create_repo(_repo_data(slug="acme/web", full_name="Acme/Web"))
    for task_id, status in (("idle", RunStatus.IDLE), ("erro", RunStatus.ERROR),
                            ("feita", RunStatus.DONE)):
        database.save_run(_make_run(task_id=task_id, title=f"Run {task_id}", status=status),
                          _connection_input(task_id, cid))
    database.save_run(_make_run(task_id="outra"), _make_task_input("outra"))
    database.save_run(_make_run(task_id="sem-input"))

    usage = database.connection_usage(cid)
    assert sorted(r["id"] for r in usage["runs"]) == ["erro", "idle"]
    assert {r["title"] for r in usage["runs"]} == {"Run erro", "Run idle"}
    assert usage["repos"] == [{"id": repo["id"], "full_name": "Acme/Api"}]
    assert database.connection_usage(str(uuid.uuid4())) == {"runs": [], "repos": []}


def test_migrate_initial_connection_em_instalacao_antiga_cria_e_vincula_uma_vez():
    database.save_run(_make_run(), _make_task_input())
    database.save_run(_make_run(task_id="sem-input"))
    repo = database.create_repo(_repo_data())
    cid = str(uuid.uuid4())
    created = _migrate(connection_id=cid)
    assert (created["id"], created["name"], created["kind"]) == (cid, "Claude (CLI)", "claude_cli")
    task_input = database.get_run("run-1")["task_input"]
    assert (task_input["connection_id"], task_input["connection_name"],
            task_input["connection_kind"]) == (cid, "Claude (CLI)", "claude_cli")
    assert database.get_run("sem-input")["task_input"] is None
    assert database.get_repo(repo["id"])["connection_id"] == cid
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_CREATED

    assert _migrate("Outra") is None
    assert database.count_connections() == 1


def test_migrate_initial_connection_em_instalacao_nova_decide_uma_vez():
    assert _migrate() is None
    assert database.count_connections() == 0
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_SKIPPED

    # Tarefa e repositório criados sem conexão depois da primeira subida.
    database.save_run(_make_run(), _make_task_input())
    repo = database.create_repo(_repo_data())
    assert _migrate() is None
    assert database.count_connections() == 0
    assert database.get_run("run-1")["task_input"]["connection_id"] is None
    assert database.get_repo(repo["id"])["connection_id"] is None


def test_migrate_initial_connection_nao_recria_a_conexao_removida():
    database.save_run(_make_run(), _make_task_input())
    repo = database.create_repo(_repo_data())
    created = _migrate()
    assert created is not None

    database.update_run_status("run-1", "done")
    database.update_repo_defaults(repo["id"], {"connection_id": None})
    database.delete_connection(created["id"])
    assert database.count_connections() == 0

    assert _migrate() is None
    assert database.count_connections() == 0
    assert database.get_repo(repo["id"])["connection_id"] is None


def test_migrate_initial_connection_com_conexao_ja_cadastrada_so_grava_a_marca():
    existing = _connection("Minha conexão")
    database.save_run(_make_run(), _make_task_input())
    assert _migrate() is None
    assert [c["id"] for c in database.list_connections()] == [existing["id"]]
    assert database.get_run("run-1")["task_input"]["connection_id"] is None
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_SKIPPED

    database.delete_connection(existing["id"])
    assert _migrate() is None and database.count_connections() == 0
