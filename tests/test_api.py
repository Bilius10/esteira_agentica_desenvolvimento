"""Rotas da API: erros claros e dados do quadro."""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
from app import database
from app.main import app
from app.models import RunStatus
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS, get_run
from app.processes import attachments
from tests.conftest import make_ctx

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
