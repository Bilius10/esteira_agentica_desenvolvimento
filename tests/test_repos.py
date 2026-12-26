"""Repositórios cadastrados: normalização, verificação (gh dublado), issues, API, conflitos e migração."""
import json
import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
import app.processes.github as github_mod
from app import database
from app.events import global_bus
from app.main import app
from app.models import RepoCreateRequest, RunStatus, TaskInput, TaskSettings
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS, create_run, get_run
from app.processes import repos
from tests.conftest import default_connection

OK_REPO = json.dumps({"full_name": "Acme/Api", "default_branch": "develop",
                      "permissions": {"push": True}})
DEFAULTS = {"base_branch": "", "model": "opus", "effort": "high", "checkpoint_enabled": False,
            "lint_enabled": True, "retry_max": 4, "cognitive_base_url": ""}


class FakeGh:
    """Dublê de ``github.repo_api`` e ``github.list_open_issues``: respostas por ``dono/repo``."""

    def __init__(self):
        self.responses = {}
        self.calls = []
        self.issue_responses = {}
        self.issue_calls = []

    def __call__(self, owner, name):
        slug = f"{owner}/{name}".lower()
        self.calls.append(slug)
        return self.responses.get(slug, (0, OK_REPO))

    def issues(self, owner, name):
        slug = f"{owner}/{name}".lower()
        self.issue_calls.append(slug)
        return self.issue_responses.get(slug, (0, ""))


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(github_mod, "repo_api", fake)
    monkeypatch.setattr(github_mod, "list_open_issues", fake.issues)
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


def _issue_line(number, title, body="", pr=False, assoc="OWNER", labels=("bug",)):
    """Uma linha da saída de ``list_open_issues`` (formato do jq)."""
    return json.dumps({
        "number": number, "title": title, "body": body,
        "html_url": f"https://github.com/Acme/Api/issues/{number}",
        "author_association": assoc, "login": "fulano", "labels": list(labels),
        "pull_request": pr,
    })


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


# ── issues abertas ──
def test_list_open_issues_busca_todas_as_paginas(monkeypatch):
    seen = {}

    def fake_run(args, cwd=None, timeout=300):
        seen.update(args=args, cwd=cwd, timeout=timeout)
        return 0, ""

    monkeypatch.setattr(github_mod, "run_cmd", fake_run)
    assert github_mod.list_open_issues("acme", "api") == (0, "")
    args = seen["args"]
    assert args[1:3] == ["api", "--paginate"]
    assert "repos/acme/api/issues?state=open&per_page=100" in args
    assert args[args.index("--jq") + 1] == github_mod._ISSUES_JQ
    assert seen["cwd"] is None and seen["timeout"] == 60


def test_parse_issues_descarta_pr_e_junta_paginas():
    first_page = "\n".join([
        _issue_line(8, "Atualizar dependências", labels=("chore",)),
        _issue_line(9, "PR que o endpoint de issues também devolve", pr=True),
    ])
    second_page = "\n".join([
        _issue_line(3, "Tela de perfil não salva a foto", body="Ao salvar...", assoc="NONE",
                    labels=("bug", "ui")),
        _issue_line(8, "Repetida na virada de página"),
    ])
    issues = github_mod.parse_issues(first_page + "\n\n" + second_page + "\n")
    assert [issue["number"] for issue in issues] == [3, 8]
    assert issues[0] == {
        "number": 3, "title": "Tela de perfil não salva a foto", "body": "Ao salvar...",
        "url": "https://github.com/Acme/Api/issues/3", "labels": ["bug", "ui"],
        "author": "fulano", "author_association": "NONE", "trusted": False,
    }
    assert issues[1]["title"] == "Atualizar dependências"
    assert issues[1]["labels"] == ["chore"] and issues[1]["trusted"] is True
    assert github_mod.parse_issues("") == []


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "http://github.com/acme/api/issues/4",
    "https://github.com.evil.example/x", None,
])
def test_parse_issues_url_fora_do_github_vira_vazia(url):
    line = json.dumps({"number": 4, "title": "", "body": None, "html_url": url,
                       "author_association": "MEMBER", "login": None,
                       "labels": ["ok", 5, None], "pull_request": False})
    [issue] = github_mod.parse_issues(line)
    assert issue["url"] == ""
    assert issue["title"] == "Issue #4" and issue["body"] == ""
    assert issue["author"] == "" and issue["labels"] == ["ok"] and issue["trusted"] is True


@pytest.mark.parametrize("out", [
    "isto não é json",
    json.dumps([1, 2]),
    json.dumps({"title": "sem número"}),
    json.dumps({"number": "3"}),
    json.dumps({"number": True}),
    json.dumps({"number": 0}),
])
def test_parse_issues_json_invalido_falha(out):
    with pytest.raises(ValueError):
        github_mod.parse_issues(out)


def test_verificar_devolve_as_issues_abertas(client, gh):
    gh.issue_responses["acme/api"] = (0, "\n".join([
        _issue_line(5, "Adicionar busca por nome"),
        _issue_line(6, "Um PR", pr=True),
        _issue_line(3, "Tela de perfil não salva a foto"),
    ]))
    response = client.post("/api/repos/verify", json={"url": "https://github.com/acme/api"})
    assert response.status_code == 200
    issues = response.json()["issues"]
    assert [(i["number"], i["title"]) for i in issues] == [
        (3, "Tela de perfil não salva a foto"), (5, "Adicionar busca por nome")]
    assert issues[0]["url"] == "https://github.com/Acme/Api/issues/3"
    assert gh.issue_calls == ["acme/api"]
    assert database.list_repos() == []


def test_verificar_issues_desativadas_devolve_lista_vazia(client, gh):
    gh.responses["acme/api"] = (0, json.dumps({"full_name": "Acme/Api", "has_issues": False,
                                               "permissions": {"push": True}}))
    gh.issue_responses["acme/api"] = (1, "não deveria ser chamado")
    response = client.post("/api/repos/verify", json={"url": "https://github.com/acme/api"})
    assert response.status_code == 200 and response.json()["issues"] == []
    assert gh.issue_calls == []

    gh.responses["acme/api"] = (0, OK_REPO)
    gh.issue_responses["acme/api"] = (1, "gh: Issues are disabled for this repo (HTTP 410)")
    response = client.post("/api/repos/verify", json={"url": "https://github.com/acme/api"})
    assert response.status_code == 200 and response.json()["issues"] == []
    assert gh.issue_calls == ["acme/api"]


@pytest.mark.parametrize("response, status, fragment", [
    ((1, "gh: Server Error (HTTP 500)"), 502, "recusou a consulta"),
    ((4, "To get started with GitHub CLI, please run:  gh auth login"), 503, "não está autenticado"),
    ((0, "isto não é json"), 502, "Resposta inesperada"),
])
def test_falha_ao_listar_issues_vira_erro_claro(client, gh, response, status, fragment):
    gh.issue_responses["acme/api"] = response
    verify = client.post("/api/repos/verify", json={"url": "https://github.com/acme/api"})
    assert verify.status_code == status
    assert fragment in verify.json()["detail"]

    created = client.post("/api/repos", json={"url": "https://github.com/acme/api", **DEFAULTS,
                                              "import_issues": [1]})
    assert created.status_code == status
    assert fragment in created.json()["detail"]
    assert database.list_repos() == []


# ── cadastro ──
def test_cadastrar_usa_a_branch_padrao_e_a_url_canonica(client, gh):
    repo = _register(client, url="github.com/acme/api.git", base_branch="")
    assert repo["base_branch"] == "develop"
    assert repo["url"] == "https://github.com/Acme/Api"
    assert (repo["slug"], repo["full_name"]) == ("acme/api", "Acme/Api")
    assert (repo["model"], repo["effort"], repo["retry_max"]) == ("opus", "high", 4)
    assert repo["checkpoint_enabled"] is False and repo["lint_enabled"] is True
    assert repo["imported_issues"] == 0

    listing = client.get("/api/repos").json()["repos"]
    assert [(r["id"], r["full_name"], r["task_count"]) for r in listing] == [
        (repo["id"], "Acme/Api", 0)]


def test_cadastrar_com_branch_informada_mantem_a_branch(client, gh):
    assert _register(client, base_branch=" release ")["base_branch"] == "release"


def test_duplicado_com_outra_grafia_responde_409_sem_chamar_o_gh(client, gh):
    _register(client)
    gh.calls.clear()
    gh.issue_calls.clear()
    for path in ("/api/repos", "/api/repos/verify"):
        response = client.post(path, json={"url": "github.com/ACME/api.git"})
        assert response.status_code == 409
        assert "Acme/Api" in response.json()["detail"]
    assert gh.calls == [] and gh.issue_calls == []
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


# ── cadastro com issues ──
def test_cadastro_importa_as_marcadas_e_registra_as_desmarcadas(client, gh):
    gh.issue_responses["acme/api"] = (0, "\n".join([
        _issue_line(3, "Tela de perfil não salva a foto", body="Ao salvar a foto..."),
        _issue_line(5, "Adicionar busca por nome", body="Busca"),
        _issue_line(8, "Atualizar dependências", assoc="NONE", labels=("chore",)),
    ]))
    repo = _register(client, import_issues=[3, 8], offered_issues=[3, 5, 8])
    assert repo["imported_issues"] == 2
    assert repo["task_count"] == 2

    records = {r["issue_number"]: r for r in database.list_repo_issues(repo["id"])}
    assert {n: r["state"] for n, r in records.items()} == {
        3: "imported", 5: "ignored", 8: "imported"}
    assert records[5]["run_id"] is None and records[5]["title"] == "Adicionar busca por nome"
    assert records[3]["title"] == "Tela de perfil não salva a foto"
    assert records[3]["url"] == "https://github.com/Acme/Api/issues/3"

    for number in (3, 8):
        run_id = records[number]["run_id"]
        ctx = get_run(run_id)
        assert ctx is not None and ctx.task is None and not ctx.active
        assert (ctx.run.status, ctx.run.phase) == (RunStatus.IDLE, "backlog")
        task_input = ctx.task_input
        assert task_input.issue.number == number and task_input.needs_completion is True
        assert task_input.repo_id == repo["id"]
        assert task_input.repo_url == "https://github.com/Acme/Api"
        assert (task_input.base_branch, task_input.model, task_input.effort) == (
            "develop", "opus", "high")
        assert task_input.settings == TaskSettings(checkpoint_enabled=False, lint_enabled=True,
                                                   retry_max=4)
        row = database.get_run(run_id)
        assert (row["status"], row["phase"], row["repo_id"]) == ("idle", "backlog", repo["id"])
        assert row["task_input"]["issue"]["number"] == number
        assert row["task_input"]["needs_completion"] is True
        assert (app_config.RUNS_DIR / run_id / "task_input.json").exists()

    first = get_run(records[3]["run_id"]).task_input
    assert (first.title, first.description) == (
        "Tela de perfil não salva a foto", "Ao salvar a foto...")
    assert first.issue.url == "https://github.com/Acme/Api/issues/3"
    assert first.issue.labels == ["bug"] and first.issue.author == "fulano"
    assert first.issue.trusted is True
    last = get_run(records[8]["run_id"]).task_input
    assert last.description == ""
    assert last.issue.trusted is False and last.issue.author_association == "NONE"


def test_issue_aberta_depois_da_verificacao_nao_vira_tarefa_nem_fica_ignorada(client, gh):
    gh.issue_responses["acme/api"] = (0, "\n".join([
        _issue_line(3, "Tela de perfil"),
        _issue_line(5, "Adicionar busca por nome"),
        _issue_line(6, "Fechada antes do cadastro"),
    ]))
    verify = client.post("/api/repos/verify", json={"url": "https://github.com/acme/api"})
    assert verify.status_code == 200
    offered = [issue["number"] for issue in verify.json()["issues"]]
    assert offered == [3, 5, 6]

    # Entre o "Verificar" e o "Cadastrar": a #7 é aberta e a #6 é fechada no GitHub.
    gh.issue_responses["acme/api"] = (0, "\n".join([
        _issue_line(3, "Tela de perfil"),
        _issue_line(5, "Adicionar busca por nome"),
        _issue_line(7, "Aberta enquanto o formulário estava aberto"),
    ]))
    repo = _register(client, import_issues=[3], offered_issues=offered)
    assert repo["imported_issues"] == 1

    records = database.list_repo_issues(repo["id"])
    assert [(r["issue_number"], r["state"]) for r in records] == [
        (3, "imported"), (5, "ignored")]
    runs = database.list_runs(repo_id=repo["id"])
    assert [run["issue"]["number"] for run in runs] == [3]
    assert not any(ctx.task_input.issue and ctx.task_input.issue.number == 7
                   for ctx in RUNS.values())


def test_cadastro_sem_offered_issues_nao_registra_ignoradas(client, gh):
    gh.issue_responses["acme/api"] = (0, "\n".join([_issue_line(3, "A"), _issue_line(5, "B")]))
    repo = _register(client, import_issues=[3])
    records = database.list_repo_issues(repo["id"])
    assert [(r["issue_number"], r["state"]) for r in records] == [(3, "imported")]


def test_cadastro_publica_run_updated_depois_do_commit(client, gh, monkeypatch):
    gh.issue_responses["acme/api"] = (0, _issue_line(3, "Tela de perfil"))
    published = []
    original = global_bus.publish

    def spy(event):
        if event.get("type") == "run_updated":
            # Outra conexão só enxerga o que já foi commitado.
            other = sqlite3.connect(app_config.settings.db_path)
            try:
                row = other.execute("SELECT id FROM runs WHERE id = ?",
                                    (event["run"]["task_id"],)).fetchone()
            finally:
                other.close()
            published.append((event["run"], row is not None))
        original(event)

    monkeypatch.setattr(global_bus, "publish", spy)
    repo = _register(client, import_issues=[3], offered_issues=[3])

    assert len(published) == 1
    card, committed = published[0]
    assert committed
    assert card["issue"]["number"] == 3 and card["needs_completion"] is True
    assert (card["repo_id"], card["status"], card["phase"]) == (repo["id"], "idle", "backlog")


def test_numero_que_nao_esta_aberto_e_ignorado(client, gh):
    gh.issue_responses["acme/api"] = (0, _issue_line(3, "Tela de perfil"))
    repo = _register(client, import_issues=[3, 3, 99], offered_issues=[3, 99])
    assert repo["imported_issues"] == 1
    records = database.list_repo_issues(repo["id"])
    assert [(r["issue_number"], r["state"]) for r in records] == [(3, "imported")]
    assert len(database.list_runs(repo_id=repo["id"])) == 1


def test_falha_do_github_no_cadastro_nao_grava_nada(client, gh):
    gh.issue_responses["acme/api"] = (1, "gh: Server Error (HTTP 500)")
    before = dict(RUNS)
    response = client.post("/api/repos", json={"url": "https://github.com/acme/api", **DEFAULTS,
                                               "import_issues": [3], "offered_issues": [3]})
    assert response.status_code == 502
    assert database.list_repos() == []
    assert database.list_runs() == []
    assert database._fetchall("SELECT * FROM repo_issues") == []
    assert RUNS == before


def test_falha_na_gravacao_desfaz_o_cadastro_inteiro(gh, monkeypatch):
    gh.issue_responses["acme/api"] = (0, "\n".join([_issue_line(3, "A"), _issue_line(5, "B")]))
    original = database._write_run
    calls = []

    def flaky(conn, run, task_input, phase=None):
        calls.append(run.task_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disco cheio")
        return original(conn, run, task_input, phase)

    monkeypatch.setattr(database, "_write_run", flaky)
    req = RepoCreateRequest(url="https://github.com/acme/api", **DEFAULTS, import_issues=[3, 5],
                            offered_issues=[3, 5])
    with pytest.raises(sqlite3.OperationalError):
        repos.register(req)

    assert len(calls) == 2
    assert database.list_repos() == []
    assert database.list_runs() == []
    assert database._fetchall("SELECT * FROM repo_issues") == []
    assert RUNS == {}
    for task_id in calls:
        assert not (app_config.RUNS_DIR / task_id).exists()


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


def test_remover_repo_limpa_os_registros_de_issue(client, gh):
    gh.issue_responses["acme/api"] = (0, "\n".join([_issue_line(3, "A"), _issue_line(5, "B")]))
    repo = _register(client, import_issues=[], offered_issues=[3, 5])
    assert repo["imported_issues"] == 0
    assert [r["state"] for r in database.list_repo_issues(repo["id"])] == ["ignored", "ignored"]

    response = client.delete(f"/api/repos/{repo['id']}")
    assert response.status_code == 200
    assert database.list_repo_issues(repo["id"]) == []
    assert database.get_repo(repo["id"]) is None


# ── migração das runs antigas ──
def test_migracao_vincula_runs_antigas_sem_chamar_o_github(monkeypatch):
    def offline(owner, name):
        raise AssertionError("a migração não pode consultar o GitHub")
    monkeypatch.setattr(github_mod, "repo_api", offline)
    monkeypatch.setattr(github_mod, "list_open_issues", offline)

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
    task_input.pop("issue")
    task_input.pop("needs_completion")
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


# ── busca de issues novas: campos do repositório ──
def test_cadastro_grava_a_opcao_de_buscar_issues(client, gh):
    repo = _register(client, sync_issues=True)
    assert repo["sync_issues"] is True
    assert repo["last_sync_at"] is None and repo["last_sync_error"] == ""
    [listed] = client.get("/api/repos").json()["repos"]
    assert listed["sync_issues"] is True
    assert listed["last_sync_at"] is None and listed["last_sync_error"] == ""

    gh.responses["acme/web"] = (0, json.dumps({"full_name": "Acme/Web", "default_branch": "main",
                                               "permissions": {"push": True}}))
    other = _register(client, url="https://github.com/acme/web")
    assert other["sync_issues"] is False
    assert [r["id"] for r in database.list_sync_repos()] == [repo["id"]]


def test_editar_liga_desliga_e_mantem_a_opcao_de_buscar_issues(client, gh):
    repo = _register(client)
    body = {"base_branch": "develop"}
    on = client.put(f"/api/repos/{repo['id']}", json={**body, "sync_issues": True})
    assert on.status_code == 200 and on.json()["sync_issues"] is True

    kept = client.put(f"/api/repos/{repo['id']}", json=body)      # cliente sem o campo
    assert kept.status_code == 200 and kept.json()["sync_issues"] is True
    assert database.get_repo(repo["id"])["sync_issues"] is True

    off = client.put(f"/api/repos/{repo['id']}", json={**body, "sync_issues": False})
    assert off.status_code == 200 and off.json()["sync_issues"] is False
    assert database.list_sync_repos() == []


def test_registro_importado_no_cadastro_recebe_seen_hash(client, gh):
    gh.issue_responses["acme/api"] = (0, "\n".join([
        _issue_line(3, "Tela de perfil", body="Ao salvar"), _issue_line(5, "Outra")]))
    repo = _register(client, import_issues=[3], offered_issues=[3, 5])
    records = {r["issue_number"]: r for r in database.list_repo_issues(repo["id"])}
    assert records[3]["seen_hash"] == database.issue_fingerprint("Tela de perfil", "Ao salvar")
    assert records[5]["seen_hash"] is None


def test_issue_task_input_usa_os_padroes_do_repositorio():
    repo = database.create_repo({"slug": "acme/api", "full_name": "Acme/Api",
                                 "url": "https://github.com/Acme/Api", "base_branch": "develop",
                                 "model": "opus", "effort": "high", "checkpoint_enabled": False,
                                 "retry_max": 5, "cognitive_base_url": "https://base"})
    [issue] = github_mod.parse_issues(_issue_line(4, "Exportar CSV", body="Gerar", assoc="NONE"))
    task_input = repos.issue_task_input(issue, repo, repo["id"])
    assert (task_input.title, task_input.description) == ("Exportar CSV", "Gerar")
    assert (task_input.repo_url, task_input.repo_id) == ("https://github.com/Acme/Api", repo["id"])
    assert (task_input.base_branch, task_input.model, task_input.effort) == ("develop", "opus", "high")
    assert task_input.cognitive_base_url == "https://base"
    assert task_input.settings == TaskSettings(checkpoint_enabled=False, lint_enabled=True,
                                               retry_max=5)
    assert task_input.needs_completion is True and task_input.user_edited is False
    assert task_input.issue.number == 4 and task_input.issue.trusted is False


# ── conexão padrão do repositório ──
def test_cadastro_com_conexao_grava_no_repositorio(client, gh):
    conn = default_connection()
    repo = _register(client, connection_id=conn["id"])
    assert repo["connection_id"] == conn["id"]
    assert database.get_repo(repo["id"])["connection_id"] == conn["id"]
    assert client.get("/api/repos").json()["repos"][0]["connection_id"] == conn["id"]


def test_cadastro_com_conexao_inexistente_responde_422_sem_gravar(client, gh):
    response = client.post("/api/repos", json={"url": "https://github.com/acme/api", **DEFAULTS,
                                               "connection_id": str(uuid.uuid4())})
    assert response.status_code == 422
    assert "Conexão não encontrada" in response.json()["detail"]
    assert database.list_repos() == []
    assert gh.calls == []


def test_editar_padroes_mantem_troca_e_remove_a_conexao(client, gh):
    conn = default_connection()
    other = database.create_connection({"id": str(uuid.uuid4()), "kind": "claude_cli",
                                        "name": "Outra"})
    repo = _register(client, connection_id=conn["id"])
    body = {"base_branch": "develop"}
    kept = client.put(f"/api/repos/{repo['id']}", json=body)
    assert kept.status_code == 200 and kept.json()["connection_id"] == conn["id"]
    changed = client.put(f"/api/repos/{repo['id']}", json={**body, "connection_id": other["id"]})
    assert changed.status_code == 200 and changed.json()["connection_id"] == other["id"]
    bad = client.put(f"/api/repos/{repo['id']}", json={**body, "connection_id": str(uuid.uuid4())})
    assert bad.status_code == 422 and "Conexão não encontrada" in bad.json()["detail"]
    assert database.get_repo(repo["id"])["connection_id"] == other["id"]
    removed = client.put(f"/api/repos/{repo['id']}", json={**body, "connection_id": ""})
    assert removed.status_code == 200 and removed.json()["connection_id"] is None


def test_issue_task_input_copia_a_conexao_do_repositorio():
    conn = default_connection()
    repo = database.create_repo({"slug": "acme/api", "full_name": "Acme/Api",
                                 "url": "https://github.com/Acme/Api", "connection_id": conn["id"]})
    [issue] = github_mod.parse_issues(_issue_line(4, "Exportar CSV", body="Gerar"))
    task_input = repos.issue_task_input(issue, repo, repo["id"])
    assert (task_input.connection_id, task_input.connection_name, task_input.connection_kind) == (
        conn["id"], "Claude (CLI)", "claude_cli")

    loose = database.create_repo({"slug": "acme/web", "full_name": "Acme/Web",
                                  "url": "https://github.com/Acme/Web"})
    task_input = repos.issue_task_input(issue, loose, loose["id"])
    assert (task_input.connection_id, task_input.connection_name, task_input.connection_kind) == (
        None, "", "")


def test_tarefas_importadas_no_cadastro_herdam_a_conexao(client, gh):
    gh.issue_responses["acme/api"] = (0, _issue_line(3, "Tela de perfil"))
    conn = default_connection()
    repo = _register(client, import_issues=[3], offered_issues=[3], connection_id=conn["id"])
    [record] = database.list_repo_issues(repo["id"])
    task_input = get_run(record["run_id"]).task_input
    assert (task_input.connection_id, task_input.connection_name, task_input.connection_kind) == (
        conn["id"], "Claude (CLI)", "claude_cli")
    assert database.get_run(record["run_id"])["task_input"]["connection_name"] == "Claude (CLI)"
