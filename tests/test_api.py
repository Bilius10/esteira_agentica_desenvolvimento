"""Rotas da API: erros claros e dados do quadro."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import RunStatus
from tests.conftest import make_ctx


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
