"""Repositórios cadastrados: normalização, verificação (gh dublado), API, conflitos e migração."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app.processes.github as github_mod
from app import database
from app.main import app
from app.models import TaskInput, TaskSettings
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS, create_run, get_run
from app.processes import repos

OK_REPO = json.dumps({"full_name": "Acme/Api", "default_branch": "develop",
                      "permissions": {"push": True}})
DEFAULTS = {"base_branch": "", "model": "opus", "effort": "high", "checkpoint_enabled": False,
            "lint_enabled": True, "retry_max": 4, "cognitive_base_url": ""}


class FakeGh:
    """Dublê de ``github.repo_api``: respostas por ``dono/repo`` em minúsculas."""

    def __init__(self):
        self.responses = {}
        self.calls = []

    def __call__(self, owner, name):
        slug = f"{owner}/{name}".lower()
        self.calls.append(slug)
        return self.responses.get(slug, (0, OK_REPO))


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(github_mod, "repo_api", fake)
    return fake


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


def _register(client, url="https://github.com/acme/api", **defaults):
    response = client.post("/api/repos", json={"url": url, **DEFAULTS, **defaults})
    assert response.status_code == 201, response.text
    return response.json()


def _old_run(repo_url, title="Antiga", settings=None, **fields):
    task_input = TaskInput(title=title, description="x", repo_url=repo_url,
                           settings=TaskSettings(**(settings or {})), **fields)
    return create_run(task_input).run.task_id


def _clear_links():
    """Simula dados antigos: nenhuma run com repo_id gravado."""
    conn = database._get_conn()
    with database._lock, conn:
        conn.execute("UPDATE runs SET repo_id = NULL")


# ── normalização ──
@pytest.mark.parametrize("raw", [
    "https://github.com/Acme/Api",
    "github.com/acme/api",
    "http://github.com/acme/api/",
    "https://github.com/acme/api.git",
    "HTTPS://GITHUB.COM/ACME/API",
    "git@github.com:acme/api.git",
    "ssh://git@github.com/acme/api",
    "www.github.com/acme/api",
    "  https://github.com/acme/api?tab=readme#topo  ",
])
def test_parse_repo_url_normaliza_as_grafias(raw):
    ref = repos.parse_repo_url(raw)
    assert ref.slug == "acme/api"
    assert ref.url == f"https://github.com/{ref.owner}/{ref.name}"
    assert ref.full_name == f"{ref.owner}/{ref.name}"


@pytest.mark.parametrize("raw", [
    "", "acme/api", "https://gitlab.com/a/b", "https://github.com/acme",
    "https://github.com/a/b/c", "ftp://github.com/a/b", "https://github.com/a b/c",
    "https://github.com/acme/..", "https://github.com/-acme/api",
])
def test_url_invalida_lanca_422(raw):
    with pytest.raises(repos.RepoError) as err:
        repos.parse_repo_url(raw)
    assert err.value.status_code == 422
    assert "URL inválida" in str(err.value)


# ── verificação no GitHub ──
@pytest.mark.parametrize("response, status, fragment", [
    ((127, "comando não encontrado: gh"), 503, "gh"),
    ((4, "To get started with GitHub CLI, please run:  gh auth login"), 503, "não está autenticado"),
    ((1, "gh: Bad credentials (HTTP 401)"), 503, "não está autenticado"),
    ((1, "gh: Not Found (HTTP 404)"), 404, "não encontrado no GitHub"),
    ((124, "timeout após 30s: gh api repos/acme/api"), 502, "rede"),
    ((1, "error connecting to api.github.com"), 502, "rede"),
    ((1, "gh: Server Error (HTTP 500)"), 502, "recusou a consulta"),
    ((0, json.dumps({"full_name": "Acme/Api", "permissions": {"pull": True}})), 403,
     "permissão de escrita"),
    ((0, json.dumps({"full_name": "Acme/Api"})), 403, "permissão de escrita"),
    ((0, "isto não é json"), 502, "Resposta inesperada"),
    ((0, json.dumps({"name": "api"})), 502, "Resposta inesperada"),
])
def test_verify_classifica_as_falhas(gh, response, status, fragment):
    gh.responses["acme/api"] = response
    with pytest.raises(repos.RepoError) as err:
        repos.verify(repos.parse_repo_url("https://github.com/acme/api"))
    assert err.value.status_code == status
    assert fragment in str(err.value)


def test_verify_aceita_maintain_e_usa_o_nome_do_github(gh):
    gh.responses["acme/api"] = (0, json.dumps({"full_name": "Acme/Api",
                                               "permissions": {"maintain": True}}))
    info = repos.verify(repos.parse_repo_url("github.com/acme/api"))
    assert info == {"full_name": "Acme/Api", "slug": "acme/api",
                    "url": "https://github.com/Acme/Api", "default_branch": "main"}


def test_verificar_pela_api(client, gh):
    response = client.post("/api/repos/verify", json={"url": "https://github.com/acme/api"})
    assert response.status_code == 200
    body = response.json()
    assert (body["full_name"], body["default_branch"]) == ("Acme/Api", "develop")
    assert body["url"] == "https://github.com/Acme/Api"
    assert gh.calls == ["acme/api"]
    assert database.list_repos() == []        # verificar não cadastra

    invalid = client.post("/api/repos/verify", json={"url": "https://gitlab.com/a/b"})
    assert invalid.status_code == 422
    assert "URL inválida" in invalid.json()["detail"]
    assert gh.calls == ["acme/api"]


# ── cadastro ──
def test_cadastrar_usa_a_branch_padrao_e_a_url_canonica(client, gh):
    repo = _register(client, url="github.com/acme/api.git", base_branch="")
    assert repo["base_branch"] == "develop"
    assert repo["url"] == "https://github.com/Acme/Api"
    assert (repo["slug"], repo["full_name"]) == ("acme/api", "Acme/Api")
    assert (repo["model"], repo["effort"], repo["retry_max"]) == ("opus", "high", 4)
    assert repo["checkpoint_enabled"] is False and repo["lint_enabled"] is True

    listing = client.get("/api/repos").json()["repos"]
    assert [(r["id"], r["full_name"], r["task_count"]) for r in listing] == [
        (repo["id"], "Acme/Api", 0)]


def test_cadastrar_com_branch_informada_mantem_a_branch(client, gh):
    assert _register(client, base_branch=" release ")["base_branch"] == "release"


def test_duplicado_com_outra_grafia_responde_409_sem_chamar_o_gh(client, gh):
    _register(client)
    gh.calls.clear()
    for path in ("/api/repos", "/api/repos/verify"):
        response = client.post(path, json={"url": "github.com/ACME/api.git"})
        assert response.status_code == 409
        assert "Acme/Api" in response.json()["detail"]
    assert gh.calls == []
    assert len(database.list_repos()) == 1


def test_repositorio_renomeado_no_github_tambem_e_duplicado(client, gh):
    _register(client)
    gh.responses["acme/api-antigo"] = (0, OK_REPO)   # o GitHub redireciona para Acme/Api
    response = client.post("/api/repos", json={"url": "https://github.com/acme/api-antigo"})
    assert response.status_code == 409
    assert len(database.list_repos()) == 1


def test_cadastro_sem_permissao_responde_403_e_nada_e_gravado(client, gh):
    gh.responses["acme/api"] = (0, json.dumps({"full_name": "Acme/Api",
                                               "permissions": {"pull": True, "push": False}}))
    response = client.post("/api/repos", json={"url": "https://github.com/acme/api"})
    assert response.status_code == 403
    assert "permissão de escrita" in response.json()["detail"]
    assert client.get("/api/repos").json()["repos"] == []


# ── edição ──
def test_editar_padroes(client, gh):
    repo = _register(client)
    body = {"base_branch": "release", "model": "haiku", "effort": "low",
            "checkpoint_enabled": True, "lint_enabled": False, "retry_max": 7,
            "cognitive_base_url": "https://base", "url": "https://github.com/outro/repo"}
    response = client.put(f"/api/repos/{repo['id']}", json=body)
    assert response.status_code == 200
    saved = response.json()
    assert (saved["base_branch"], saved["model"], saved["effort"], saved["retry_max"]) == (
        "release", "haiku", "low", 7)
    assert saved["checkpoint_enabled"] is True and saved["lint_enabled"] is False
    assert saved["cognitive_base_url"] == "https://base"
    assert saved["updated_at"]
    # A URL enviada no corpo é ignorada: o cadastro não troca de repositório.
    assert (saved["url"], saved["slug"]) == ("https://github.com/Acme/Api", "acme/api")
    assert database.get_repo(repo["id"])["url"] == "https://github.com/Acme/Api"

    blank = client.put(f"/api/repos/{repo['id']}", json={**body, "base_branch": "  "})
    assert blank.status_code == 422 and blank.json()["detail"] == "Informe a branch base."
    assert client.put("/api/repos/9999", json=body).status_code == 404
    for retry_max in (0, 11):
        response = client.put(f"/api/repos/{repo['id']}", json={**body, "retry_max": retry_max})
        assert response.status_code == 422
    assert database.get_repo(repo["id"])["retry_max"] == 7


# ── remoção ──
def test_remover_repositorio_sem_tarefas(client, gh):
    repo = _register(client)
    response = client.delete(f"/api/repos/{repo['id']}")
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert client.get("/api/repos").json()["repos"] == []
    assert client.delete(f"/api/repos/{repo['id']}").status_code == 404


def test_remover_repositorio_com_tarefa_responde_409(client, gh):
    repo = _register(client)
    body = {"title": "Busca", "description": "x", "repo_url": "x", "repo_id": repo["id"]}
    run_id = client.post("/api/runs", json=body).json()["task_id"]
    assert client.get("/api/repos").json()["repos"][0]["task_count"] == 1

    response = client.delete(f"/api/repos/{repo['id']}")
    assert response.status_code == 409
    assert "1 tarefa" in response.json()["detail"]
    assert database.get_repo(repo["id"]) is not None

    assert client.delete(f"/api/runs/{run_id}").status_code == 200
    assert database.get_repo(repo["id"]) is not None     # excluir a run não remove o repo
    assert client.delete(f"/api/repos/{repo['id']}").status_code == 200
    assert database.get_repo(repo["id"]) is None


# ── migração das runs antigas ──
def test_migracao_vincula_runs_antigas_sem_chamar_o_github(monkeypatch):
    def offline(owner, name):
        raise AssertionError("a migração não pode consultar o GitHub")
    monkeypatch.setattr(github_mod, "repo_api", offline)

    antiga = _old_run("https://github.com/acme/api", base_branch="main")
    recente = _old_run("github.com/ACME/api.git", base_branch="develop", model="opus",
                       settings={"retry_max": 0})
    invalida = _old_run("nao-e-url")
    _clear_links()

    assert repos.migrate_runs() == 2
    listing = database.list_repos()
    assert len(listing) == 1
    repo = listing[0]
    assert (repo["slug"], repo["base_branch"], repo["model"], repo["retry_max"]) == (
        "acme/api", "develop", "opus", 1)
    assert repo["task_count"] == 2
    assert database.get_run(antiga)["repo_id"] == repo["id"]
    assert database.get_run(recente)["repo_id"] == repo["id"]
    assert database.get_run(invalida)["repo_id"] is None
    assert len(database.list_runs()) == 3            # nada foi apagado

    assert repos.migrate_runs() == 0                 # idempotente
    assert len(database.list_repos()) == 1
    assert database.get_run(invalida)["repo_id"] is None


def test_migracao_usa_repositorio_ja_cadastrado():
    repo = database.create_repo({"slug": "acme/api", "full_name": "Acme/Api",
                                 "url": "https://github.com/Acme/Api", "base_branch": "main"})
    run_id = _old_run("https://github.com/acme/api", base_branch="feature")
    _clear_links()
    assert repos.migrate_runs() == 1
    assert database.get_run(run_id)["repo_id"] == repo["id"]
    assert database.get_repo(repo["id"])["base_branch"] == "main"   # padrões não mudam


def test_migracao_tolera_banco_antigo(tmp_path):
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
            outputs_json    TEXT
        );
    """)
    task_input = json.loads(TaskInput(task_id="old-1", title="Antiga", description="x",
                                      repo_url="https://github.com/acme/api",
                                      base_branch="develop").model_dump_json())
    task_input.pop("repo_id")          # registros antigos não tinham o campo
    raw.execute(
        "INSERT INTO runs (id, title, status, phase, model, repo_url, base_branch, tokens, "
        "created_at, task_input_json, outputs_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("old-1", "Antiga", "idle", "backlog", "default", "https://github.com/acme/api",
         "develop", 0, 1.0, json.dumps(task_input), "{}"),
    )
    raw.commit()
    raw.close()

    database.init_db(str(path))
    columns = [row["name"] for row in database._fetchall("PRAGMA table_info(runs)")]
    assert columns.count("repo_id") == 1
    row = database.get_run("old-1")
    assert row["title"] == "Antiga" and row["repo_id"] is None
    assert row["task_input"]["base_branch"] == "develop"

    assert repos.migrate_runs() == 1
    repo = database.get_repo_by_slug("acme/api")
    assert repo["base_branch"] == "develop"
    assert database.get_run("old-1")["repo_id"] == repo["id"]


def test_restore_depois_da_migracao_traz_o_vinculo():
    run_id = _old_run("https://github.com/acme/api")
    _clear_links()
    assert repos.migrate_runs() == 1
    repo_id = database.get_repo_by_slug("acme/api")["id"]

    RUNS.clear()
    lifecycle.restore_runs()

    ctx = get_run(run_id)
    assert ctx is not None
    assert ctx.run.repo_id == repo_id
    assert ctx.task_input.repo_id == repo_id
