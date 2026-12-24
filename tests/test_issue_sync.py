"""Busca de issues novas: botão, busca automática, marcas de issue alterada/fechada e concorrência.

Só o gh é dublado (``github.repo_api`` e ``github.list_open_issues``), com linhas no
formato do jq, como em ``test_repos``.
"""
import asyncio
import contextlib
import json

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
import app.processes.github as github_mod
from app import database
from app.events import global_bus
from app.main import app
from app.models import RunStatus
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS, get_run
from app.processes import issue_sync

DEFAULTS = {"base_branch": "", "model": "opus", "effort": "high", "checkpoint_enabled": False,
            "lint_enabled": True, "retry_max": 4, "cognitive_base_url": ""}


def _repo_json(full_name):
    return json.dumps({"full_name": full_name, "default_branch": "develop",
                       "permissions": {"push": True}})


class FakeGh:
    """Dublê do gh: respostas mutáveis por ``dono/repo``."""

    def __init__(self):
        self.responses = {}
        self.calls = []
        self.issue_responses = {}
        self.issue_calls = []

    def __call__(self, owner, name):
        slug = f"{owner}/{name}".lower()
        self.calls.append(slug)
        return self.responses.get(slug, (0, _repo_json("Acme/Api")))

    def issues(self, owner, name):
        slug = f"{owner}/{name}".lower()
        self.issue_calls.append(slug)
        return self.issue_responses.get(slug, (0, ""))

    def set_issues(self, slug, *lines):
        self.issue_responses[slug] = (0, "\n".join(lines))


def _issue_line(number, title, body="", assoc="OWNER", labels=("bug",)):
    return json.dumps({
        "number": number, "title": title, "body": body,
        "html_url": f"https://github.com/Acme/Api/issues/{number}",
        "author_association": assoc, "login": "fulano", "labels": list(labels),
        "pull_request": False,
    })


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(github_mod, "repo_api", fake)
    monkeypatch.setattr(github_mod, "list_open_issues", fake.issues)
    return fake


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


@pytest.fixture
def events(monkeypatch):
    seen = []
    original = global_bus.publish

    def spy(event):
        seen.append(event)
        original(event)

    monkeypatch.setattr(global_bus, "publish", spy)
    return seen


def _register(client, url="https://github.com/acme/api", **fields):
    response = client.post("/api/repos", json={"url": url, **DEFAULTS, **fields})
    assert response.status_code == 201, response.text
    return response.json()


def _sync(client, repo_id):
    return client.post(f"/api/repos/{repo_id}/sync")


def _record(repo_id, number):
    return next(r for r in database.list_repo_issues(repo_id) if r["issue_number"] == number)


def _ctx_for(repo_id, number):
    return get_run(_record(repo_id, number)["run_id"])


def _imported_repo(client, gh, title="Tela de perfil", body="Ao salvar"):
    """Repositório cadastrado com a issue #3 importada."""
    gh.set_issues("acme/api", _issue_line(3, title, body=body))
    return _register(client, import_issues=[3], offered_issues=[3])


# ── issues novas ──
def test_busca_manual_importa_issue_desconhecida(client, gh, events):
    repo = _register(client, sync_issues=True)
    gh.set_issues("acme/api", _issue_line(4, "Exportar pedidos em CSV", body="Gerar CSV"))
    events.clear()

    response = _sync(client, repo["id"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["imported"] == 1
    assert body["repo"]["id"] == repo["id"]
    assert body["repo"]["last_sync_at"] and body["repo"]["last_sync_error"] == ""

    record = _record(repo["id"], 4)
    assert record["state"] == "imported"
    assert record["seen_hash"] == database.issue_fingerprint("Exportar pedidos em CSV", "Gerar CSV")
    ctx = get_run(record["run_id"])
    assert ctx.task is None and not ctx.active
    assert (ctx.run.status, ctx.run.phase) == (RunStatus.IDLE, "backlog")
    task_input = ctx.task_input
    assert task_input.needs_completion is True and task_input.user_edited is False
    assert (task_input.title, task_input.description) == ("Exportar pedidos em CSV", "Gerar CSV")
    assert task_input.issue.number == 4
    assert (task_input.base_branch, task_input.model, task_input.effort) == ("develop", "opus", "high")
    assert task_input.settings.checkpoint_enabled is False and task_input.settings.retry_max == 4
    assert (task_input.repo_id, task_input.repo_url) == (repo["id"], "https://github.com/Acme/Api")
    assert (app_config.RUNS_DIR / ctx.run.task_id / "task_input.json").exists()

    cards = [e["run"] for e in events if e["type"] == "run_updated"]
    assert [c["task_id"] for c in cards] == [ctx.run.task_id]
    synced = [e for e in events if e["type"] == "repo_synced"]
    assert synced == [{"type": "repo_synced", "repo_id": repo["id"], "imported": 1, "error": ""}]


def test_busca_sem_novidade_devolve_zero(client, gh, events):
    repo = _imported_repo(client, gh)
    events.clear()
    response = _sync(client, repo["id"])
    assert response.status_code == 200 and response.json()["imported"] == 0
    assert len(database.list_runs(repo_id=repo["id"])) == 1
    assert [e for e in events if e["type"] == "run_updated"] == []
    assert [e["imported"] for e in events if e["type"] == "repo_synced"] == [0]


def test_issue_ignored_ou_deleted_nao_volta(client, gh):
    gh.set_issues("acme/api", _issue_line(3, "A"), _issue_line(5, "B"))
    repo = _register(client, import_issues=[3], offered_issues=[3, 5])
    run_id = _record(repo["id"], 3)["run_id"]
    assert client.delete(f"/api/runs/{run_id}").status_code == 200

    response = _sync(client, repo["id"])
    assert response.status_code == 200 and response.json()["imported"] == 0
    states = {r["issue_number"]: r["state"] for r in database.list_repo_issues(repo["id"])}
    assert states == {3: "deleted", 5: "ignored"}
    assert database.list_runs(repo_id=repo["id"]) == []


def test_issue_aberta_depois_da_verificacao_entra_na_busca(client, gh):
    gh.set_issues("acme/api", _issue_line(3, "A"), _issue_line(7, "Aberta depois"))
    repo = _register(client, import_issues=[3], offered_issues=[3])
    assert [r["issue_number"] for r in database.list_repo_issues(repo["id"])] == [3]

    response = _sync(client, repo["id"])
    assert response.json()["imported"] == 1
    assert _record(repo["id"], 7)["state"] == "imported"
    assert _ctx_for(repo["id"], 7).task_input.title == "Aberta depois"


# ── issues alteradas ──
def test_atualiza_tarefa_sem_edicao(client, gh, events):
    repo = _imported_repo(client, gh)
    gh.set_issues("acme/api", _issue_line(3, "Título novo", body="Corpo novo"))
    events.clear()
    assert _sync(client, repo["id"]).json()["imported"] == 0

    ctx = _ctx_for(repo["id"], 3)
    assert (ctx.task_input.title, ctx.task_input.description) == ("Título novo", "Corpo novo")
    assert ctx.run.title == "Título novo"
    assert ctx.task_input.issue.changed is False and ctx.task_input.needs_completion is True
    row = database.get_run(ctx.run.task_id)
    assert row["title"] == "Título novo" and row["task_input"]["description"] == "Corpo novo"
    artifact = app_config.RUNS_DIR / ctx.run.task_id / "task_input.json"
    assert json.loads(artifact.read_text(encoding="utf-8"))["description"] == "Corpo novo"
    record = _record(repo["id"], 3)
    assert record["title"] == "Título novo"
    assert record["seen_hash"] == database.issue_fingerprint("Título novo", "Corpo novo")
    assert [e["run"]["title"] for e in events if e["type"] == "run_updated"][-1] == "Título novo"


def test_tarefa_editada_so_ganha_aviso(client, gh):
    repo = _imported_repo(client, gh)
    ctx = _ctx_for(repo["id"], 3)
    edit = {"title": "Meu título", "description": "Minha descrição", "repo_url": "x",
            "repo_id": repo["id"]}
    assert client.put(f"/api/runs/{ctx.run.task_id}", json=edit).status_code == 200
    assert ctx.task_input.user_edited is True

    gh.set_issues("acme/api", _issue_line(3, "Título novo", body="Corpo novo"))
    assert _sync(client, repo["id"]).status_code == 200
    assert (ctx.task_input.title, ctx.task_input.description) == ("Meu título", "Minha descrição")
    assert ctx.task_input.issue.changed is True
    assert database.get_run(ctx.run.task_id)["task_input"]["issue"]["changed"] is True
    [card] = database.list_runs(repo_id=repo["id"])
    assert card["issue"]["changed"] is True

    assert _sync(client, repo["id"]).status_code == 200        # sem nova mudança: nada muda
    assert ctx.task_input.issue.changed is True and ctx.task_input.title == "Meu título"

    assert client.put(f"/api/runs/{ctx.run.task_id}", json=edit).status_code == 200
    assert ctx.task_input.issue.changed is False
    assert database.get_run(ctx.run.task_id)["task_input"]["issue"]["changed"] is False


def test_registro_antigo_sem_hash_nao_gera_aviso(client, gh):
    repo = _imported_repo(client, gh)
    conn = database._get_conn()
    with database._lock, conn:
        conn.execute("UPDATE repo_issues SET seen_hash = NULL")
    gh.set_issues("acme/api", _issue_line(3, "Título novo", body="Corpo novo"))

    assert _sync(client, repo["id"]).status_code == 200
    ctx = _ctx_for(repo["id"], 3)
    assert ctx.task_input.title == "Tela de perfil" and ctx.task_input.issue.changed is False
    record = _record(repo["id"], 3)
    assert record["seen_hash"] == database.issue_fingerprint("Título novo", "Corpo novo")
    assert record["title"] == "Título novo"


# ── issues fechadas ──
def test_issue_fechada_marca_e_nao_exclui(client, gh):
    repo = _imported_repo(client, gh)
    ctx = _ctx_for(repo["id"], 3)
    gh.set_issues("acme/api")                                    # nenhuma issue aberta
    assert _sync(client, repo["id"]).status_code == 200
    assert ctx.task_input.issue.closed is True
    assert database.get_run(ctx.run.task_id)["task_input"]["issue"]["closed"] is True
    record = _record(repo["id"], 3)
    assert (record["state"], record["run_id"]) == ("imported", ctx.run.task_id)
    assert get_run(ctx.run.task_id) is ctx

    gh.set_issues("acme/api", _issue_line(3, "Tela de perfil", body="Ao salvar"))  # reaberta
    assert _sync(client, repo["id"]).status_code == 200
    assert ctx.task_input.issue.closed is False
    assert database.get_run(ctx.run.task_id)["task_input"]["issue"]["closed"] is False


@pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.DONE])
def test_tarefa_iniciada_intocada(client, gh, status):
    repo = _imported_repo(client, gh)
    ctx = _ctx_for(repo["id"], 3)
    ctx.run.status = status

    gh.set_issues("acme/api", _issue_line(3, "Título novo", body="Corpo novo"))
    assert _sync(client, repo["id"]).status_code == 200
    gh.set_issues("acme/api")
    assert _sync(client, repo["id"]).status_code == 200

    assert (ctx.task_input.title, ctx.task_input.description) == ("Tela de perfil", "Ao salvar")
    assert ctx.task_input.issue.changed is False and ctx.task_input.issue.closed is False
    saved = database.get_run(ctx.run.task_id)["task_input"]
    assert saved["title"] == "Tela de perfil" and saved["issue"]["closed"] is False


@pytest.mark.parametrize("response, status", [
    ((1, "gh: Issues are disabled for this repo (HTTP 410)"), 409),
    ((0, "isto não é json"), 502),
    ((1, "gh: Server Error (HTTP 500)"), 502),
])
def test_issues_desativadas_nao_marcam_fechadas(client, gh, events, response, status):
    repo = _imported_repo(client, gh)
    ctx = _ctx_for(repo["id"], 3)
    gh.issue_responses["acme/api"] = response
    events.clear()

    result = _sync(client, repo["id"])
    assert result.status_code == status
    detail = result.json()["detail"]
    if status == 409:
        assert detail == "As issues estão desativadas neste repositório no GitHub."
    assert ctx.task_input.issue.closed is False
    saved = database.get_repo(repo["id"])
    assert saved["last_sync_error"] == detail and saved["last_sync_at"]
    assert [e for e in events if e["type"] == "repo_synced"] == [
        {"type": "repo_synced", "repo_id": repo["id"], "imported": 0, "error": detail}]

    gh.set_issues("acme/api", _issue_line(3, "Tela de perfil", body="Ao salvar"))
    assert _sync(client, repo["id"]).status_code == 200      # sucesso limpa o erro
    assert database.get_repo(repo["id"])["last_sync_error"] == ""


# ── concorrência, busca automática e início ──
def test_concorrencia_nao_duplica(client, gh):
    repo = _register(client)
    gh.set_issues("acme/api", _issue_line(3, "A"), _issue_line(5, "B"))

    async def main():
        return await asyncio.gather(issue_sync.sync_repo(repo["id"]),
                                    issue_sync.sync_repo(repo["id"]))

    results = asyncio.run(main())
    assert sorted(r["imported"] for r in results) == [0, 2]
    records = database.list_repo_issues(repo["id"])
    assert [(r["issue_number"], r["state"]) for r in records] == [(3, "imported"), (5, "imported")]
    assert len(database.list_runs(repo_id=repo["id"])) == 2
    assert sum(1 for ctx in RUNS.values() if ctx.run.repo_id == repo["id"]) == 2


def test_busca_automatica_so_repos_ligados_e_falha_isolada(gh):
    def create(slug, full_name, sync):
        return database.create_repo({"slug": slug, "full_name": full_name, "sync_issues": sync,
                                     "url": f"https://github.com/{full_name}"})

    api = create("acme/api", "Acme/Api", True)
    web = create("acme/web", "Acme/Web", True)
    off = create("acme/off", "Acme/Off", False)
    gh.issue_responses["acme/api"] = (1, "gh: Not Found (HTTP 404)")
    gh.set_issues("acme/web", _issue_line(2, "Nova"))
    gh.set_issues("acme/off", _issue_line(9, "Não deveria vir"))

    asyncio.run(issue_sync.sync_enabled_repos())

    assert sorted(gh.issue_calls) == ["acme/api", "acme/web"]
    failed = database.get_repo(api["id"])
    assert "não encontrado no GitHub" in failed["last_sync_error"] and failed["last_sync_at"]
    ok = database.get_repo(web["id"])
    assert ok["last_sync_error"] == "" and ok["last_sync_at"]
    assert [(r["issue_number"], r["state"]) for r in database.list_repo_issues(web["id"])] == [
        (2, "imported")]
    assert database.list_repo_issues(off["id"]) == []
    assert database.get_repo(off["id"])["last_sync_at"] is None


def test_nenhuma_tarefa_inicia_sozinha(client, gh, monkeypatch):
    launched = []
    monkeypatch.setattr(lifecycle, "_launch", lambda ctx, start_at=None: launched.append(ctx))
    gh.set_issues("acme/api", _issue_line(3, "A"))
    repo = _register(client, sync_issues=True, import_issues=[3], offered_issues=[3])
    gh.set_issues("acme/api", _issue_line(3, "A mudou"), _issue_line(5, "B"))
    assert _sync(client, repo["id"]).json()["imported"] == 1
    gh.set_issues("acme/api", _issue_line(3, "A mudou"), _issue_line(5, "B"), _issue_line(8, "C"))
    asyncio.run(issue_sync.sync_enabled_repos())

    assert launched == []
    ctxs = [ctx for ctx in RUNS.values() if ctx.run.repo_id == repo["id"]]
    assert len(ctxs) == 3
    for ctx in ctxs:
        assert ctx.task is None and ctx.run.status == RunStatus.IDLE
        assert ctx.task_input.needs_completion is True


def test_sync_repositorio_inexistente_404(client, gh):
    response = _sync(client, 999)
    assert response.status_code == 404
    assert response.json()["detail"] == "Repositório não encontrado."
    assert gh.issue_calls == []


def test_laco_automatico_repete_a_busca(monkeypatch):
    calls = []

    async def fake():
        calls.append(1)

    monkeypatch.setattr(issue_sync, "sync_enabled_repos", fake)
    monkeypatch.setattr(app_config.settings, "issue_sync_interval", 0.01)

    async def main():
        task = asyncio.create_task(issue_sync.sync_loop())
        for _ in range(500):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert len(calls) >= 2
