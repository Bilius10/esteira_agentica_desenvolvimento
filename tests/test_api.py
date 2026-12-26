"""Rotas da API: erros claros e dados do quadro."""
import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.config as app_config
from app import database
from app.main import app
from app.models import IssueInfo, RunState, RunStatus, TaskInput, TaskInputRequest
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS, RunContext, get_run, publish_run
from app.pipeline.llm.base import ConnectionTestResult
from app.processes import attachments, connections
from tests.conftest import ViaRunAgent, connection_fields, default_connection, make_ctx

EDIT = {
    "title": "Busca v2", "description": "nova desc", "repo_url": "github.com/c/d",
    "base_branch": "develop", "model": "opus", "effort": "high",
    "cognitive_base_url": "https://base",
    "settings": {"retry_max": 5, "checkpoint_enabled": False, "lint_enabled": False},
}


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


def test_criar_listar_e_excluir(client):
    body = {"title": "Busca", "description": "x", "repo_url": "github.com/a/b"}
    run_id = client.post("/api/runs", json=body).json()["task_id"]
    listing = client.get("/api/runs").json()
    assert listing["total"] == 1
    card = listing["runs"][0]
    assert (card["task_id"], card["status"], card["started_at"], card["queued"]) == (run_id, "idle", None, False)
    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["steps"][0]["id"] == "s1" and "last_event_id" in detail
    assert client.delete(f"/api/runs/{run_id}").status_code == 200
    assert client.get(f"/api/runs/{run_id}").status_code == 404
    assert client.delete(f"/api/runs/{run_id}").status_code == 404


def test_acoes_fora_de_hora_respondem_409_com_o_motivo(client):
    run_id = make_ctx().run.task_id
    for path, body in (("stop", None), ("retry", None), ("checkpoint", {"decision": "approve"})):
        response = client.post(f"/api/runs/{run_id}/{path}", json=body)
        assert response.status_code == 409 and response.json()["detail"]
    assert client.post(f"/api/runs/{run_id}/checkpoint", json={"decision": "talvez"}).status_code == 422


def test_resumo_conta_so_o_que_esta_ativo(client):
    for status in (RunStatus.IDLE, RunStatus.RUNNING, RunStatus.WAITING, RunStatus.ERROR):
        ctx = make_ctx()
        ctx.run.status = status
        ctx.emit_run()
    assert client.get("/api/runs/summary").json() == {"active": 2, "awaiting": 1, "total": 4}


# ── edição de run não iniciada ──
def test_editar_run_parada_atualiza_tudo(client):
    body = {"title": "Busca", "description": "x", "repo_url": "github.com/a/b",
            "agent_prompts": {"coder": "skill custom"}}
    run_id = client.post("/api/runs", json=body).json()["task_id"]

    response = client.put(f"/api/runs/{run_id}", json=EDIT)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "task_id": run_id}

    detail = client.get(f"/api/runs/{run_id}").json()
    assert (detail["title"], detail["model"], detail["repo_url"], detail["base_branch"]) == (
        "Busca v2", "opus", "github.com/c/d", "develop")
    assert detail["status"] == "idle" and detail["phase"] == "backlog"
    saved_input = detail["outputs"]["task_input.json"]
    assert saved_input["title"] == "Busca v2"
    assert saved_input["description"] == "nova desc"
    assert saved_input["effort"] == "high"
    assert saved_input["cognitive_base_url"] == "https://base"
    assert saved_input["task_id"] == run_id
    assert saved_input["agent_prompts"] == {"coder": "skill custom"}

    row = database.get_run(run_id)
    assert row["title"] == "Busca v2"
    assert row["task_input"]["title"] == "Busca v2"
    assert row["task_input"]["base_branch"] == "develop"
    assert row["phase"] == "backlog"

    ctx = get_run(run_id)
    assert ctx.task_input.settings.retry_max == 5
    assert ctx.task_input.settings.checkpoint_enabled is False

    artifact = app_config.RUNS_DIR / run_id / "task_input.json"
    assert json.loads(artifact.read_text(encoding="utf-8"))["title"] == "Busca v2"

    response = client.put(f"/api/runs/{run_id}", json={**EDIT, "agent_prompts": {"coder": "outra"}})
    assert response.status_code == 200
    assert get_run(run_id).task_input.agent_prompts == {"coder": "outra"}


def test_edicao_sobrevive_ao_reinicio(client):
    run_id = make_ctx().run.task_id
    assert client.put(f"/api/runs/{run_id}", json=EDIT).status_code == 200

    RUNS.clear()
    lifecycle.restore_runs()

    ctx = get_run(run_id)
    assert ctx is not None
    assert ctx.task_input.title == "Busca v2"
    assert ctx.run.title == "Busca v2"
    assert ctx.run.base_branch == "develop"
    assert ctx.task_input.base_branch == "develop"
    assert ctx.run.status == RunStatus.IDLE


def _assert_edit_conflict(client, ctx, original_title):
    response = client.put(f"/api/runs/{ctx.run.task_id}", json=EDIT)
    assert response.status_code == 409 and response.json()["detail"]
    assert database.get_run(ctx.run.task_id)["title"] == original_title
    assert ctx.task_input.title == original_title


def test_editar_fora_de_hora_responde_409(client):
    for status in (RunStatus.RUNNING, RunStatus.WAITING, RunStatus.ERROR):
        ctx = make_ctx()
        ctx.run.status = status
        _assert_edit_conflict(client, ctx, "Adicionar auth JWT")

    queued = make_ctx()
    queued.queued = True
    _assert_edit_conflict(client, queued, "Adicionar auth JWT")

    running_task = make_ctx()
    running_task.task = SimpleNamespace(done=lambda: False)
    _assert_edit_conflict(client, running_task, "Adicionar auth JWT")


def test_editar_run_inexistente_responde_404(client):
    assert client.put("/api/runs/nao-existe", json=EDIT).status_code == 404


def test_editar_com_corpo_invalido_responde_422(client):
    ctx = make_ctx()
    run_id = ctx.run.task_id
    without_description = {k: v for k, v in EDIT.items() if k != "description"}
    invalid_bodies = (
        {**EDIT, "title": ""},
        {**EDIT, "settings": {**EDIT["settings"], "retry_max": 11}},
        without_description,
    )
    for body in invalid_bodies:
        assert client.put(f"/api/runs/{run_id}", json=body).status_code == 422
        assert database.get_run(run_id)["title"] == "Adicionar auth JWT"
        assert get_run(run_id).run.title == "Adicionar auth JWT"


# ── anexos ──
def _upload(client, run_id, *files):
    return client.post(
        f"/api/runs/{run_id}/attachments",
        files=[("files", (name, data, "application/octet-stream")) for name, data in files],
    )


def _attachments_dir(run_id):
    return app_config.RUNS_DIR / run_id / "attachments"


def test_enviar_anexos_grava_em_disco_no_banco_e_no_artefato(client):
    run_id = make_ctx().run.task_id
    response = client.post(f"/api/runs/{run_id}/attachments", files=[
        ("files", ("notas.md", b"# oi", "text/markdown")),
        ("files", ("tela.png", b"\x89PNG", "image/png")),
    ])
    assert response.status_code == 200
    names = ["notas.md", "tela.png"]
    assert response.json() == {"ok": True, "attachments": names}

    folder = _attachments_dir(run_id)
    assert (folder / "notas.md").read_bytes() == b"# oi"
    assert (folder / "tela.png").read_bytes() == b"\x89PNG"
    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["outputs"]["task_input.json"]["attachments"] == names
    assert database.get_run_full(run_id)["task_input"]["attachments"] == names
    artifact = app_config.RUNS_DIR / run_id / "task_input.json"
    assert json.loads(artifact.read_text(encoding="utf-8"))["attachments"] == names
    assert get_run(run_id).task_input.attachments == names


def test_nome_do_anexo_e_limpo_e_nao_sobrescreve(client):
    run_id = make_ctx().run.task_id
    response = _upload(client, run_id, ("../../etc/passwd", b"x"), ("notas.md", b"1"))
    assert response.json()["attachments"] == ["passwd", "notas.md"]
    response = _upload(client, run_id, ("notas.md", b"2"))
    assert response.json()["attachments"] == ["passwd", "notas.md", "notas (2).md"]

    folder = _attachments_dir(run_id)
    assert (folder / "passwd").read_bytes() == b"x"
    assert (folder / "notas.md").read_bytes() == b"1"
    assert (folder / "notas (2).md").read_bytes() == b"2"
    assert sorted(p.name for p in folder.iterdir()) == ["notas (2).md", "notas.md", "passwd"]


@pytest.mark.parametrize("raw, expected", [
    ("../../etc/passwd", "passwd"),
    ("C:\\Users\\x\\nota.txt", "nota.txt"),
    (".env", "env"),
    ("  a\x00b\u202e.md  ", "ab.md"),
])
def test_sanitize_name(raw, expected):
    assert attachments.sanitize_name(raw, []) == expected


@pytest.mark.parametrize("raw", ["", ".", "..", "a/..", "/", "..."])
def test_nome_invalido_e_recusado_com_400(raw):
    with pytest.raises(attachments.AttachmentError) as err:
        attachments.sanitize_name(raw, [])
    assert err.value.status_code == 400


def test_nome_longo_preserva_extensao_e_duplicatas_sao_numeradas():
    name = attachments.sanitize_name("a" * 300 + ".md", [])
    assert len(name) == 120 and name.endswith(".md")
    assert attachments.sanitize_name("notas.md", ["notas.md", "notas (2).md"]) == "notas (3).md"


def test_limites_de_anexos_respondem_400_e_413_sem_gravar(client, monkeypatch):
    run_id = make_ctx().run.task_id

    monkeypatch.setattr(app_config.settings, "attachments_max_files", 1)
    response = _upload(client, run_id, ("a.md", b"1"), ("b.md", b"2"))
    assert response.status_code == 400 and "1" in response.json()["detail"]
    assert not _attachments_dir(run_id).exists()
    assert get_run(run_id).task_input.attachments == []

    monkeypatch.setattr(app_config.settings, "attachments_max_files", 10)
    monkeypatch.setattr(app_config.settings, "attachments_max_file_bytes", 3)
    response = _upload(client, run_id, ("notas.md", b"# oi"))
    assert response.status_code == 413 and response.json()["detail"]
    assert not _attachments_dir(run_id).exists()
    assert get_run(run_id).task_input.attachments == []
    assert database.get_run(run_id)["task_input"]["attachments"] == []


def test_limite_total_considera_os_anexos_ja_gravados(client, monkeypatch):
    run_id = make_ctx().run.task_id
    monkeypatch.setattr(app_config.settings, "attachments_max_total_bytes", 5)
    assert _upload(client, run_id, ("a.md", b"123")).status_code == 200
    response = _upload(client, run_id, ("b.md", b"123"))
    assert response.status_code == 413
    assert not (_attachments_dir(run_id) / "b.md").exists()
    assert get_run(run_id).task_input.attachments == ["a.md"]


def test_anexos_de_run_inexistente_respondem_404(client):
    assert _upload(client, "nao-existe", ("a.md", b"x")).status_code == 404
    assert client.delete("/api/runs/nao-existe/attachments/a.md").status_code == 404


def test_anexos_fora_de_hora_respondem_409(client):
    running = make_ctx()
    lifecycle.add_attachments(running, [("a.md", b"x")])
    running.run.status = RunStatus.RUNNING
    running.emit_run()

    queued = make_ctx()
    lifecycle.add_attachments(queued, [("a.md", b"x")])
    queued.queued = True

    for ctx in (running, queued):
        run_id = ctx.run.task_id
        response = _upload(client, run_id, ("b.md", b"y"))
        assert response.status_code == 409 and response.json()["detail"]
        response = client.delete(f"/api/runs/{run_id}/attachments/a.md")
        assert response.status_code == 409 and response.json()["detail"]
        assert ctx.task_input.attachments == ["a.md"]
        assert (_attachments_dir(run_id) / "a.md").exists()
        assert not (_attachments_dir(run_id) / "b.md").exists()


def test_excluir_anexo_apaga_arquivo_e_nome(client):
    run_id = make_ctx().run.task_id
    _upload(client, run_id, ("a.md", b"1"), ("b.md", b"2"))

    response = client.delete(f"/api/runs/{run_id}/attachments/a.md")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "attachments": ["b.md"]}
    assert not (_attachments_dir(run_id) / "a.md").exists()
    assert (_attachments_dir(run_id) / "b.md").exists()
    assert database.get_run(run_id)["task_input"]["attachments"] == ["b.md"]
    artifact = app_config.RUNS_DIR / run_id / "task_input.json"
    assert json.loads(artifact.read_text(encoding="utf-8"))["attachments"] == ["b.md"]

    response = client.delete(f"/api/runs/{run_id}/attachments/a.md")
    assert response.status_code == 404 and response.json()["detail"] == "anexo não encontrado"


def test_editar_textos_mantem_os_anexos(client):
    run_id = make_ctx().run.task_id
    _upload(client, run_id, ("notas.md", b"# oi"))
    assert client.put(f"/api/runs/{run_id}", json=EDIT).status_code == 200
    assert get_run(run_id).task_input.attachments == ["notas.md"]
    assert database.get_run(run_id)["task_input"]["attachments"] == ["notas.md"]
    assert (_attachments_dir(run_id) / "notas.md").exists()


def test_anexos_sobrevivem_ao_reinicio(client):
    run_id = make_ctx().run.task_id
    _upload(client, run_id, ("notas.md", b"# oi"), ("tela.png", b"\x89PNG"))

    RUNS.clear()
    lifecycle.restore_runs()

    assert get_run(run_id).task_input.attachments == ["notas.md", "tela.png"]


def test_excluir_run_apaga_os_anexos(client):
    run_id = make_ctx().run.task_id
    _upload(client, run_id, ("notas.md", b"# oi"))
    assert _attachments_dir(run_id).exists()
    assert client.delete(f"/api/runs/{run_id}").status_code == 200
    assert not (app_config.RUNS_DIR / run_id).exists()


def test_health_expoe_os_limites_de_anexos(client):
    limits = client.get("/api/health").json()["attachments"]
    assert limits["max_files"] == app_config.settings.attachments_max_files
    assert limits["max_file_bytes"] == app_config.settings.attachments_max_file_bytes
    assert limits["max_total_bytes"] == app_config.settings.attachments_max_total_bytes


# ── tarefa vinculada a um repositório cadastrado ──
REPO = {"slug": "acme/api", "full_name": "Acme/Api", "url": "https://github.com/Acme/Api",
        "base_branch": "develop", "model": "opus"}
OTHER_REPO = {"slug": "acme/web", "full_name": "Acme/Web", "url": "https://github.com/Acme/Web"}
NEW_RUN = {"title": "Busca", "description": "x", "repo_url": "github.com/a/b"}


def test_criar_run_com_repo_id_vincula_e_usa_a_url_canonica(client):
    repo = database.create_repo(REPO)
    body = {**NEW_RUN, "repo_id": repo["id"], "repo_url": "https://github.com/qualquer/coisa",
            "base_branch": "feature", "model": "sonnet", "effort": "high",
            "settings": {"retry_max": 2, "checkpoint_enabled": False, "lint_enabled": True}}
    response = client.post("/api/runs", json=body)
    assert response.status_code == 200
    run_id = response.json()["task_id"]

    row = database.get_run(run_id)
    assert row["repo_id"] == repo["id"]
    assert row["repo_url"] == "https://github.com/Acme/Api"
    saved = row["outputs"]["task_input.json"]
    assert saved["repo_id"] == repo["id"]
    assert saved["repo_url"] == "https://github.com/Acme/Api"
    # Valem os valores enviados com a tarefa, não os padrões do repositório.
    assert (saved["base_branch"], saved["model"], saved["effort"]) == ("feature", "sonnet", "high")
    assert saved["settings"] == {"retry_max": 2, "checkpoint_enabled": False, "lint_enabled": True}

    card = client.get("/api/runs").json()["runs"][0]
    assert card["repo_id"] == repo["id"]
    assert client.get(f"/api/runs/{run_id}").json()["repo_id"] == repo["id"]


def test_listar_runs_filtra_por_repo_id(client):
    first = database.create_repo(REPO)
    second = database.create_repo(OTHER_REPO)
    first_run = client.post("/api/runs", json={**NEW_RUN, "repo_id": first["id"]}).json()["task_id"]
    second_run = client.post("/api/runs", json={**NEW_RUN, "repo_id": second["id"]}).json()["task_id"]
    loose_run = client.post("/api/runs", json=NEW_RUN).json()["task_id"]

    response = client.get(f"/api/runs?repo_id={first['id']}")
    assert response.status_code == 200
    listing = response.json()
    assert len(listing["runs"]) == 1
    assert listing["runs"][0]["task_id"] == first_run
    assert listing["runs"][0]["repo_id"] == first["id"]
    assert listing["total"] == 3                      # o total continua global

    every = client.get("/api/runs").json()
    assert len(every["runs"]) == 3
    assert {r["task_id"] for r in every["runs"]} == {first_run, second_run, loose_run}

    nothing = client.get("/api/runs?repo_id=999").json()
    assert nothing["runs"] == [] and nothing["total"] == 3
    assert client.get("/api/runs?repo_id=abc").status_code == 422


def test_criar_run_com_repo_id_inexistente_responde_422(client):
    response = client.post("/api/runs", json={**NEW_RUN, "repo_id": 999})
    assert response.status_code == 422
    assert "Repositório não cadastrado" in response.json()["detail"]
    assert client.get("/api/runs").json()["total"] == 0


def test_criar_run_so_com_a_url_vincula_quando_o_repo_esta_cadastrado(client):
    repo = database.create_repo(REPO)
    linked = client.post("/api/runs", json={**NEW_RUN, "repo_url": "github.com/acme/api"}).json()["task_id"]
    row = database.get_run(linked)
    assert row["repo_id"] == repo["id"]
    assert row["repo_url"] == "github.com/acme/api"      # a URL enviada é mantida
    assert get_run(linked).run.repo_id == repo["id"]

    loose = client.post("/api/runs", json=NEW_RUN).json()["task_id"]
    assert database.get_run(loose)["repo_id"] is None
    assert get_run(loose).task_input.repo_id is None
    assert get_run(loose).run.repo_url == "github.com/a/b"


def test_editar_run_troca_o_repositorio(client):
    first = database.create_repo(REPO)
    second = database.create_repo(OTHER_REPO)
    run_id = client.post("/api/runs", json={**NEW_RUN, "repo_id": first["id"]}).json()["task_id"]

    response = client.put(f"/api/runs/{run_id}", json={**EDIT, "repo_id": second["id"]})
    assert response.status_code == 200
    row = database.get_run(run_id)
    assert row["repo_id"] == second["id"]
    assert row["repo_url"] == "https://github.com/Acme/Web"
    ctx = get_run(run_id)
    assert ctx.run.repo_id == second["id"] and ctx.task_input.repo_id == second["id"]

    response = client.put(f"/api/runs/{run_id}", json={**EDIT, "title": "Outro", "repo_id": 999})
    assert response.status_code == 422 and response.json()["detail"]
    assert database.get_run(run_id)["repo_id"] == second["id"]
    assert get_run(run_id).run.title == "Busca v2"
    assert get_run(run_id).run.repo_id == second["id"]


def test_editar_padroes_do_repo_nao_muda_tarefas_ja_criadas(client):
    repo = database.create_repo(REPO)
    body = {**NEW_RUN, "repo_id": repo["id"], "base_branch": "develop", "model": "opus"}
    run_id = client.post("/api/runs", json=body).json()["task_id"]

    response = client.put(f"/api/repos/{repo['id']}", json={"base_branch": "release", "model": "haiku"})
    assert response.status_code == 200
    assert (response.json()["base_branch"], response.json()["model"]) == ("release", "haiku")

    ctx = get_run(run_id)
    assert (ctx.task_input.base_branch, ctx.task_input.model) == ("develop", "opus")
    assert (ctx.run.base_branch, ctx.run.model) == ("develop", "opus")
    row = database.get_run(run_id)
    assert (row["base_branch"], row["model"]) == ("develop", "opus")
    assert row["task_input"]["base_branch"] == "develop"
    assert row["outputs"]["task_input.json"]["model"] == "opus"


def test_vinculo_com_o_repositorio_sobrevive_ao_reinicio(client):
    repo = database.create_repo(REPO)
    run_id = client.post("/api/runs", json={**NEW_RUN, "repo_id": repo["id"]}).json()["task_id"]

    RUNS.clear()
    lifecycle.restore_runs()

    ctx = get_run(run_id)
    assert ctx.run.repo_id == repo["id"]
    assert ctx.task_input.repo_id == repo["id"]
    assert ctx.summary()["repo_id"] == repo["id"]


# ── tarefa trazida de uma issue do GitHub ──
ISSUE_URL = "https://github.com/Acme/Api/issues/15"


def _imported_run(description=""):
    """Cadastra o repositório com a issue #15 importada, como o cadastro faz.

    A tarefa usa a conexão padrão do teste (lida antes da transação, como o cadastro faz).
    """
    holder = []
    fields = connection_fields()

    def build_runs(repo_id):
        ctx = RunContext(TaskInput(
            title="Exportar pedidos em CSV", description=description,
            repo_url=REPO["url"], repo_id=repo_id, base_branch="develop",
            issue=IssueInfo(number=15, url=ISSUE_URL, labels=["melhoria"], author="fulano",
                            author_association="NONE"),
            needs_completion=True,
            **fields,
        ))
        holder.append(ctx)
        return [(ctx.run, ctx.task_input)]

    repo = database.create_repo_with_issues(REPO, build_runs, [])
    publish_run(holder[0])
    return repo, holder[0].run.task_id


def test_criar_tarefa_manual_com_descricao_vazia_continua_422(client):
    response = client.post("/api/runs", json={**NEW_RUN, "description": ""})
    assert response.status_code == 422
    # Forjar a issue ou a marca de incompleta no corpo não libera a descrição vazia...
    forged = {**NEW_RUN, "description": "", "issue": {"number": 1}, "needs_completion": True}
    assert client.post("/api/runs", json=forged).status_code == 422
    assert client.get("/api/runs").json()["total"] == 0
    # ...e com descrição os campos forjados são ignorados.
    response = client.post("/api/runs", json={**forged, "description": "x"})
    assert response.status_code == 200
    ctx = get_run(response.json()["task_id"])
    assert ctx.task_input.issue is None and ctx.task_input.needs_completion is False


def test_iniciar_tarefa_incompleta_responde_409_em_portugues(client):
    _, run_id = _imported_run()
    response = client.post(f"/api/runs/{run_id}/start")
    assert response.status_code == 409
    assert "Complete os dados" in response.json()["detail"]
    assert get_run(run_id).task is None
    assert database.get_run(run_id)["status"] == "idle"


def test_completar_importada_sem_descricao_responde_422_e_segue_incompleta(client):
    repo, run_id = _imported_run()
    response = client.put(f"/api/runs/{run_id}", json={**EDIT, "repo_id": repo["id"],
                                                       "description": ""})
    assert response.status_code == 422
    assert get_run(run_id).task_input.needs_completion is True
    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["needs_completion"] is True and detail["title"] == "Exportar pedidos em CSV"


def test_completar_importada_libera_o_inicio(client, monkeypatch):
    repo, run_id = _imported_run()
    response = client.put(f"/api/runs/{run_id}", json={**EDIT, "repo_id": repo["id"]})
    assert response.status_code == 200

    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["needs_completion"] is False
    assert detail["issue"]["number"] == 15
    assert detail["issue"]["url"] == ISSUE_URL
    assert detail["issue"]["labels"] == ["melhoria"] and detail["issue"]["author"] == "fulano"
    assert detail["outputs"]["task_input.json"]["issue"]["number"] == 15
    assert detail["repo_url"] == "https://github.com/Acme/Api"

    launched = []
    monkeypatch.setattr(lifecycle, "_launch", lambda ctx, start_at=None: launched.append(ctx))
    assert client.post(f"/api/runs/{run_id}/start").status_code == 200
    assert launched == [get_run(run_id)]

    # Fora da memória, o detalhe lido do banco traz os mesmos campos.
    RUNS.clear()
    from_db = client.get(f"/api/runs/{run_id}").json()
    assert from_db["needs_completion"] is False
    assert from_db["issue"]["number"] == 15


def test_trocar_repo_de_importada_responde_409(client):
    repo, run_id = _imported_run()
    other = database.create_repo(OTHER_REPO)
    response = client.put(f"/api/runs/{run_id}", json={**EDIT, "repo_id": other["id"]})
    assert response.status_code == 409
    assert "repositório" in response.json()["detail"]
    assert database.get_run(run_id)["repo_id"] == repo["id"]
    assert get_run(run_id).task_input.needs_completion is True


def test_listar_runs_traz_issue_e_needs_completion(client):
    _, run_id = _imported_run()
    manual = client.post("/api/runs", json=NEW_RUN).json()["task_id"]

    cards = {c["task_id"]: c for c in client.get("/api/runs").json()["runs"]}
    assert cards[run_id]["issue"]["number"] == 15
    assert cards[run_id]["needs_completion"] is True
    assert cards[manual]["issue"] is None and cards[manual]["needs_completion"] is False

    RUNS.clear()                       # só o banco: as linhas trazem os mesmos dados
    rows = {r["id"]: r for r in client.get("/api/runs").json()["runs"]}
    assert rows[run_id]["issue"]["labels"] == ["melhoria"]
    assert rows[run_id]["needs_completion"] is True
    assert rows[manual]["issue"] is None and rows[manual]["needs_completion"] is False


def test_task_input_sem_issue_nao_aceita_descricao_vazia():
    with pytest.raises(ValidationError):
        TaskInput(title="x", description="", repo_url="x")
    with pytest.raises(ValidationError):
        TaskInput(title="x", description="", repo_url="x", issue=IssueInfo(number=1))
    with pytest.raises(ValidationError):
        TaskInput(title="x", description="", repo_url="x", needs_completion=True)
    with pytest.raises(ValidationError):
        TaskInputRequest(title="x", description="", repo_url="x")
    with pytest.raises(ValidationError):
        IssueInfo(number=0)
    imported = TaskInput(title="x", description="", repo_url="x",
                         issue=IssueInfo(number=1), needs_completion=True)
    assert imported.description == "" and imported.issue.number == 1


# ── marca de edição: o corpo da API não forja nada ──
def test_put_nao_forja_user_edited_issue_nem_needs_completion(client):
    repo, run_id = _imported_run()
    ctx = get_run(run_id)
    marked = ctx.task_input.issue.model_copy(update={"changed": True, "closed": True})
    ctx.task_input = ctx.task_input.model_copy(update={"issue": marked})

    forged = {**EDIT, "repo_id": repo["id"], "user_edited": False, "needs_completion": True,
              "issue": {"number": 99, "url": "https://github.com/evil/x/issues/99",
                        "trusted": True, "changed": True, "closed": False}}
    assert client.put(f"/api/runs/{run_id}", json=forged).status_code == 200

    task_input = get_run(run_id).task_input
    assert task_input.user_edited is True           # só porque o usuário salvou
    assert task_input.needs_completion is False
    assert (task_input.issue.number, task_input.issue.url) == (15, ISSUE_URL)
    assert task_input.issue.trusted is False
    assert task_input.issue.closed is True and task_input.issue.changed is False
    saved = database.get_run(run_id)["task_input"]
    assert saved["user_edited"] is True and saved["issue"]["number"] == 15
    assert saved["issue"]["closed"] is True and saved["issue"]["changed"] is False


def test_post_nao_forja_user_edited(client):
    response = client.post("/api/runs", json={**NEW_RUN, "user_edited": True})
    assert response.status_code == 200
    run_id = response.json()["task_id"]
    assert get_run(run_id).task_input.user_edited is False
    assert database.get_run(run_id)["task_input"]["user_edited"] is False


# ── fechamento da issue de origem ──
def test_detalhe_do_banco_traz_o_fechamento_da_issue(client):
    run = RunState(task_id="db-done", title="Corrigir fuso horário", status=RunStatus.DONE,
                   phase="concluida",
                   outputs={"issue_close.json": {"closed": False, "error": "falhou"}})
    database.save_run(run)
    assert get_run("db-done") is None

    detail = client.get("/api/runs/db-done").json()
    assert detail["issue_closed"] is False and detail["issue_close_error"] == "falhou"
    assert detail["issue"] is None

    run.outputs = {"issue_close.json": {"closed": True}}
    database.save_run(run)
    detail = client.get("/api/runs/db-done").json()
    assert detail["issue_closed"] is True and detail["issue_close_error"] == ""

    [row] = [r for r in client.get("/api/runs").json()["runs"] if r["id"] == "db-done"]
    assert row["issue_closed"] is True


def test_detalhe_em_memoria_traz_o_indicador_desligado(client):
    run_id = make_ctx().run.task_id
    detail = client.get(f"/api/runs/{run_id}").json()
    assert detail["issue_closed"] is False and detail["issue_close_error"] == ""


def test_servidor_sobe_e_encerra_os_lacos_periodicos(monkeypatch):
    import asyncio

    from app.pipeline import lifecycle
    from app.processes import issue_sync

    events = []

    def loop(name):
        async def run():
            events.append(f"{name} iniciou")
            try:
                await asyncio.Event().wait()
            finally:
                events.append(f"{name} encerrou")
        return run

    monkeypatch.setattr(lifecycle, "retention_loop", loop("retenção"))
    monkeypatch.setattr(issue_sync, "sync_loop", loop("busca"))
    with TestClient(app) as running:
        assert running.get("/api/health").json()["ok"] is True
        assert sorted(events) == ["busca iniciou", "retenção iniciou"]
    assert sorted(events[2:]) == ["busca encerrou", "retenção encerrou"]


# ── conexão de LLM da tarefa ──
def test_health_informa_se_ha_conexao(client):
    health = client.get("/api/health").json()
    assert health["ok"] is True and health["has_connection"] is False
    assert "claude_cli" not in health
    default_connection()
    assert client.get("/api/health").json()["has_connection"] is True


def test_criar_run_com_conexao_grava_a_copia_e_ignora_campos_forjados(client):
    conn = default_connection()
    body = {**NEW_RUN, "connection_id": conn["id"], "connection_name": "Forjado",
            "connection_kind": "ollama"}
    response = client.post("/api/runs", json=body)
    assert response.status_code == 200
    run_id = response.json()["task_id"]
    saved = database.get_run(run_id)["task_input"]
    assert (saved["connection_id"], saved["connection_name"], saved["connection_kind"]) == (
        conn["id"], "Claude (CLI)", "claude_cli")
    detail = client.get(f"/api/runs/{run_id}").json()
    assert (detail["connection_id"], detail["connection_name"], detail["connection_kind"]) == (
        conn["id"], "Claude (CLI)", "claude_cli")
    assert client.get("/api/runs").json()["runs"][0]["connection_name"] == "Claude (CLI)"

    missing = client.post("/api/runs", json={**NEW_RUN, "connection_id": str(uuid.uuid4())})
    assert missing.status_code == 422
    assert "Conexão não encontrada" in missing.json()["detail"]
    assert client.get("/api/runs").json()["total"] == 1


def test_criar_run_com_repositorio_herda_a_conexao_padrao(client):
    conn = default_connection()
    repo = database.create_repo({**REPO, "connection_id": conn["id"]})
    run_id = client.post("/api/runs", json={**NEW_RUN, "repo_id": repo["id"]}).json()["task_id"]
    task_input = get_run(run_id).task_input
    assert (task_input.connection_id, task_input.connection_name, task_input.connection_kind) == (
        conn["id"], "Claude (CLI)", "claude_cli")


def test_editar_run_sem_conexao_mantem_a_atual(client):
    conn = default_connection()
    run_id = client.post("/api/runs", json={**NEW_RUN, "connection_id": conn["id"]}).json()["task_id"]
    assert client.put(f"/api/runs/{run_id}", json=EDIT).status_code == 200
    task_input = get_run(run_id).task_input
    assert (task_input.connection_id, task_input.connection_name) == (conn["id"], "Claude (CLI)")
    assert database.get_run(run_id)["task_input"]["connection_id"] == conn["id"]


def test_iniciar_sem_conexao_responde_409_e_segue_no_backlog(client):
    run_id = client.post("/api/runs", json=NEW_RUN).json()["task_id"]
    response = client.post(f"/api/runs/{run_id}/start")
    assert response.status_code == 409
    assert "Escolha uma conexão" in response.json()["detail"]
    assert get_run(run_id).task is None
    assert database.get_run(run_id)["status"] == "idle"


def test_iniciar_com_teste_falhando_responde_409_com_o_motivo(client, monkeypatch):
    reason = "CLI do Claude sem login. Rode claude login (ou defina ANTHROPIC_API_KEY)."
    monkeypatch.setattr(ViaRunAgent, "test_result", ConnectionTestResult(False, reason))
    launched = []
    monkeypatch.setattr(lifecycle, "_launch", lambda ctx, start_at=None: launched.append(ctx))
    run_id = make_ctx().run.task_id
    response = client.post(f"/api/runs/{run_id}/start")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "não passou no teste" in detail and reason in detail
    assert launched == [] and get_run(run_id).task is None
    assert database.get_run(run_id)["status"] == "idle"


def test_renomear_a_conexao_nao_muda_a_copia_da_tarefa(client):
    conn = default_connection()
    run_id = client.post("/api/runs", json={**NEW_RUN, "connection_id": conn["id"]}).json()["task_id"]
    response = client.put(f"/api/connections/{conn['id']}", json={"name": "Claude do time"})
    assert response.status_code == 200 and response.json()["name"] == "Claude do time"
    assert client.get(f"/api/runs/{run_id}").json()["connection_name"] == "Claude (CLI)"
    assert database.get_run(run_id)["task_input"]["connection_name"] == "Claude (CLI)"


# ── conexão nas tarefas concluídas (lidas do banco) ──
CONNECTION_KEYS = ("connection_id", "connection_name", "connection_kind")
NO_CONNECTION = (None, "", "")


def _connection_of(data):
    return tuple(data[key] for key in CONNECTION_KEYS)


def _listed(client, run_id):
    response = client.get("/api/runs")
    assert response.status_code == 200
    [row] = [r for r in response.json()["runs"] if r["id"] == run_id]
    return row


def test_tarefa_concluida_traz_a_conexao_na_lista_e_no_detalhe(client):
    conn = default_connection()
    run_id = client.post("/api/runs", json={**NEW_RUN, "connection_id": conn["id"]}).json()["task_id"]
    database.update_run_status(run_id, "done")
    RUNS.clear()
    expected = (conn["id"], conn["name"], "claude_cli")

    assert _connection_of(_listed(client, run_id)) == expected
    detail = client.get(f"/api/runs/{run_id}").json()
    assert "last_event_id" not in detail                  # lido do banco, não da memória
    assert detail["status"] == "done"
    assert _connection_of(detail) == expected

    # A cópia não acompanha a edição da conexão.
    database.update_connection(conn["id"], {"name": "Outro nome"})
    assert _connection_of(_listed(client, run_id)) == expected
    assert _connection_of(client.get(f"/api/runs/{run_id}").json()) == expected


def test_tarefa_concluida_sem_conexao_traz_campos_vazios(client):
    database.save_run(RunState(task_id="db-sem-conexao", title="x", status=RunStatus.DONE,
                               phase="concluida"))
    database.save_run(RunState(task_id="db-antiga", title="antiga", status=RunStatus.DONE,
                               phase="concluida"))
    conn = database._get_conn()
    with database._lock, conn:
        conn.execute("UPDATE runs SET task_input_json = ? WHERE id = ?",
                     ('{"title": "antiga"}', "db-antiga"))
    assert database.get_run("db-sem-conexao")["task_input"] is None

    for run_id in ("db-sem-conexao", "db-antiga"):
        assert get_run(run_id) is None
        assert _connection_of(_listed(client, run_id)) == NO_CONNECTION
        detail = client.get(f"/api/runs/{run_id}")
        assert detail.status_code == 200
        assert _connection_of(detail.json()) == NO_CONNECTION


def test_run_viva_continua_com_a_conexao_do_card(client):
    with_connection = make_ctx()
    without_connection = make_ctx(connection=False)
    conn = default_connection()
    for ctx, expected in ((with_connection, (conn["id"], conn["name"], "claude_cli")),
                          (without_connection, NO_CONNECTION)):
        row = _listed(client, ctx.run.task_id)
        card = ctx.card()
        assert _connection_of(row) == _connection_of(card) == expected
        assert row["task_id"] == ctx.run.task_id          # veio do card da run viva
        assert isinstance(row["connection_name"], str) and isinstance(row["connection_kind"], str)


def _quiet_loops(monkeypatch):
    from app.processes import issue_sync

    async def idle():
        await asyncio.Event().wait()
    monkeypatch.setattr(lifecycle, "retention_loop", idle)
    monkeypatch.setattr(issue_sync, "sync_loop", idle)


def test_servidor_cria_a_conexao_inicial_e_vincula_a_run_antiga(monkeypatch):
    _quiet_loops(monkeypatch)
    run_id = make_ctx(connection=False).run.task_id
    conn = database._get_conn()
    with database._lock, conn:
        conn.execute("UPDATE runs SET task_input_json = json_remove(task_input_json, "
                     "'$.connection_id', '$.connection_name', '$.connection_kind') WHERE id = ?",
                     (run_id,))
    RUNS.clear()
    with TestClient(app) as running:
        assert running.get("/api/health").json()["has_connection"] is True
        [created] = database.list_connections()
        assert (created["name"], created["kind"]) == ("Claude (CLI)", "claude_cli")
        task_input = RUNS[run_id].task_input
        assert (task_input.connection_id, task_input.connection_name,
                task_input.connection_kind) == (created["id"], "Claude (CLI)", "claude_cli")


def test_servidor_sobe_mesmo_com_falha_na_migracao_da_conexao(monkeypatch):
    _quiet_loops(monkeypatch)

    def boom():
        raise RuntimeError("falhou")
    monkeypatch.setattr(connections, "migrate_initial", boom)
    with TestClient(app) as running:
        assert running.get("/api/health").json()["ok"] is True
