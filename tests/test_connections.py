"""Conexões de LLM: API REST, teste rápido, modelos, remoção, vazamento da chave e migração."""
import asyncio
import logging
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
import app.pipeline.llm.registry as llm_registry
from app import database
from app.main import app
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS
from app.pipeline.llm.base import ConnectionTestResult
from app.pipeline.llm.claude_cli import ClaudeCliProvider
from app.pipeline.llm.errors import AuthError, NoCreditError, RateLimitError, TransientError
from app.processes import connections, keystore
from tests.conftest import ViaRunAgent, make_ctx

KEY = "sk-teste-SEGREDO-ABCD1234"
SECRET = "SEGREDO"
NEW_RUN = {"title": "Tarefa que usa", "description": "x", "repo_url": "github.com/a/b"}
REPO = {"slug": "acme/api", "full_name": "Acme/Api", "url": "https://github.com/Acme/Api"}
EMPTY_TEST = {"at": None, "ok": None, "message": ""}
# Chaves coladas errado: quebra de linha, espaço interno, acento, controle e tabulação.
INVALID_KEYS = ["sk-ant-abc\nSEGREDO-1", "sk-ant abc-SEGREDO", "sk-ant-SEGREDO-ação",
                "sk-ant-\x01-SEGREDO", "sk-ant-\tSEGREDO"]
INVALID_IDS = ["quebra", "espaco", "acento", "controle", "tab"]


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


def _keys_dir():
    return Path(app_config.settings.keys_dir).expanduser()


def _key_files():
    folder = _keys_dir()
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _create(client, **fields):
    body = {"kind": "claude_cli", "name": "Claude local", **fields}
    response = client.post("/api/connections", json=body)
    assert response.status_code == 201, response.text
    assert SECRET not in response.text
    return response.json()


def _provider():
    return llm_registry._PROVIDERS["claude_cli"]


# ── tipos e cadastro ──
def test_kinds_lista_so_os_tipos_com_provedor(client):
    response = client.get("/api/connections/kinds")
    assert response.status_code == 200
    assert response.json() == {"kinds": [
        {"kind": "claude_cli", "label": "Claude (CLI)", "uses_base_url": False},
        {"kind": "anthropic_api", "label": "Anthropic (API)", "uses_base_url": False}]}


def test_criar_com_chave_devolve_so_o_sufixo(client):
    created = _create(client, api_key=KEY)
    assert created["has_key"] is True and created["key_suffix"] == "1234"
    assert (created["kind"], created["kind_label"]) == ("claude_cli", "Claude (CLI)")
    assert created["name"] == "Claude local" and created["base_url"] == ""
    assert created["last_test"] == {"at": None, "ok": None, "message": ""}
    assert "api_key" not in created
    assert (_keys_dir() / created["id"]).read_text(encoding="utf-8") == KEY
    assert database.get_connection(created["id"])["name"] == "Claude local"


def test_criar_sem_chave(client):
    created = _create(client, name="  Sem chave  ", api_key="   ")
    assert created["name"] == "Sem chave"
    assert created["has_key"] is False and created["key_suffix"] == ""
    assert _key_files() == []


@pytest.mark.parametrize("body, fragment", [
    ({"kind": "openai_api", "name": "OpenAI"}, "ainda não está disponível"),
    ({"kind": "ollama", "name": "Local", "base_url": "http://localhost:11434"},
     "ainda não está disponível"),
    ({"kind": "xpto", "name": "X"}, "Tipo de conexão desconhecido"),
    ({"kind": "claude_cli", "name": "   "}, "Informe o nome"),
    ({"kind": "claude_cli", "name": "C", "base_url": "http://x"}, "não usa endereço"),
])
def test_criar_recusa_com_mensagem_em_portugues(client, body, fragment):
    response = client.post("/api/connections", json={**body, "api_key": KEY})
    assert response.status_code == 422
    assert fragment in response.json()["detail"]
    assert SECRET not in response.text
    assert database.count_connections() == 0
    assert _key_files() == []


@pytest.mark.parametrize("kind", ["claude_cli", "anthropic_api"])
@pytest.mark.parametrize("bad_key", INVALID_KEYS, ids=INVALID_IDS)
def test_criar_recusa_chave_com_caracteres_invalidos(client, kind, bad_key):
    response = client.post("/api/connections",
                           json={"kind": kind, "name": "Conexão", "api_key": bad_key})
    assert response.status_code == 422
    assert "caracteres inválidos" in response.json()["detail"]
    assert SECRET not in response.text
    assert database.count_connections() == 0
    assert _key_files() == []


@pytest.mark.parametrize("bad_key", INVALID_KEYS, ids=INVALID_IDS)
def test_editar_recusa_chave_com_caracteres_invalidos(client, bad_key):
    cid = _create(client, api_key=KEY)["id"]
    database.set_connection_test(cid, time.time(), True, "ok")
    response = client.put(f"/api/connections/{cid}", json={"name": "Outro", "api_key": bad_key})
    assert response.status_code == 422
    assert "caracteres inválidos" in response.json()["detail"]
    assert SECRET not in response.text
    assert (_keys_dir() / cid).read_text(encoding="utf-8") == KEY
    saved = database.get_connection(cid)
    assert saved["name"] == "Claude local"
    assert saved["last_test_ok"] is True
    kept = client.get(f"/api/connections/{cid}").json()
    assert kept["last_test"]["ok"] is True and kept["key_suffix"] == "1234"


def test_corpo_invalido_nao_devolve_a_chave(client):
    bodies = (
        {"kind": "claude_cli", "api_key": KEY},
        {"kind": "claude_cli", "name": "", "api_key": KEY},
        {"kind": "claude_cli", "name": "x", "api_key": {"valor": KEY}},
        {"kind": 5, "name": [KEY], "api_key": KEY},
    )
    for body in bodies:
        response = client.post("/api/connections", json=body)
        assert response.status_code == 422
        assert SECRET not in response.text
    created = _create(client)
    response = client.put(f"/api/connections/{created['id']}", json={"name": 5, "api_key": [KEY]})
    assert response.status_code == 422 and SECRET not in response.text
    assert database.count_connections() == 1 and _key_files() == []


# ── edição, leitura e 404 ──
def test_editar_mantem_ou_troca_a_chave(client):
    created = _create(client, api_key=KEY)
    cid = created["id"]
    renamed = client.put(f"/api/connections/{cid}", json={"name": "Novo nome"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Novo nome" and renamed.json()["key_suffix"] == "1234"
    assert renamed.json()["updated_at"]
    blank = client.put(f"/api/connections/{cid}", json={"api_key": "   "})
    assert blank.json()["key_suffix"] == "1234" and blank.json()["name"] == "Novo nome"
    changed = client.put(f"/api/connections/{cid}", json={"api_key": "sk-outra-9876"})
    assert changed.json()["key_suffix"] == "9876" and "sk-outra" not in changed.text
    assert (_keys_dir() / cid).read_text(encoding="utf-8") == "sk-outra-9876"

    no_name = client.put(f"/api/connections/{cid}", json={"name": "  "})
    assert no_name.status_code == 422 and "Informe o nome" in no_name.json()["detail"]
    with_url = client.put(f"/api/connections/{cid}", json={"base_url": "http://x"})
    assert with_url.status_code == 422 and "não usa endereço" in with_url.json()["detail"]
    assert database.get_connection(cid)["name"] == "Novo nome"


def test_listar_ler_e_ids_invalidos(client):
    beta = _create(client, name="Beta")
    _create(client, name="alfa")
    listing = client.get("/api/connections").json()["connections"]
    assert [c["name"] for c in listing] == ["alfa", "Beta"]
    assert client.get(f"/api/connections/{beta['id']}").json()["name"] == "Beta"

    for bad in ("nao-e-uuid", str(uuid.uuid4()), "{" + beta["id"] + "}"):
        for response in (client.get(f"/api/connections/{bad}"),
                         client.put(f"/api/connections/{bad}", json={"name": "x"}),
                         client.delete(f"/api/connections/{bad}"),
                         client.post(f"/api/connections/{bad}/test"),
                         client.get(f"/api/connections/{bad}/models")):
            assert response.status_code == 404
            assert response.json()["detail"] == "Conexão não encontrada."


# ── último teste: limpo com chave ou endereço novos ──
def _saved_test(cid):
    row = database.get_connection(cid)
    return {"at": row["last_test_at"], "ok": row["last_test_ok"],
            "message": row["last_test_message"]}


def test_trocar_a_chave_limpa_o_ultimo_teste_e_trocar_o_nome_mantem(client):
    cid = _create(client, api_key=KEY)["id"]
    tested = client.post(f"/api/connections/{cid}/test").json()
    last_test = tested["connection"]["last_test"]
    assert last_test["ok"] is True and last_test["at"]

    renamed = client.put(f"/api/connections/{cid}", json={"name": "Outro nome"})
    assert renamed.status_code == 200 and renamed.json()["last_test"] == last_test
    for blank in ("", "   "):
        kept = client.put(f"/api/connections/{cid}", json={"api_key": blank})
        assert kept.status_code == 200 and kept.json()["last_test"] == last_test
    assert _saved_test(cid) == last_test

    changed = client.put(f"/api/connections/{cid}", json={"api_key": "sk-nova-5678"})
    assert changed.status_code == 200
    assert changed.json()["last_test"] == EMPTY_TEST
    assert changed.json()["key_suffix"] == "5678" and changed.json()["name"] == "Outro nome"
    assert _saved_test(cid) == EMPTY_TEST


def test_trocar_o_endereco_limpa_o_ultimo_teste(client, monkeypatch):
    original = llm_registry.CONNECTION_KINDS["claude_cli"]
    monkeypatch.setitem(llm_registry.CONNECTION_KINDS, "claude_cli",
                        {**original, "uses_base_url": True})
    created = _create(client, base_url="http://localhost:1")
    cid = created["id"]
    assert created["base_url"] == "http://localhost:1"
    last_test = client.post(f"/api/connections/{cid}/test").json()["connection"]["last_test"]
    assert last_test["ok"] is True

    same = client.put(f"/api/connections/{cid}", json={"base_url": "http://localhost:1"})
    assert same.status_code == 200 and same.json()["last_test"] == last_test
    assert _saved_test(cid) == last_test

    moved = client.put(f"/api/connections/{cid}", json={"base_url": "http://localhost:2"})
    assert moved.status_code == 200
    assert moved.json()["base_url"] == "http://localhost:2"
    assert moved.json()["last_test"] == EMPTY_TEST
    assert _saved_test(cid) == EMPTY_TEST


# ── teste rápido ──
def test_testar_grava_o_resultado(client, monkeypatch):
    cid = _create(client)["id"]
    ok = client.post(f"/api/connections/{cid}/test").json()
    assert ok["ok"] is True and ok["message"] == ""
    assert ok["connection"]["last_test"]["ok"] is True and ok["connection"]["last_test"]["at"]

    reason = "CLI do Claude sem login. Rode claude login (ou defina ANTHROPIC_API_KEY)."
    monkeypatch.setattr(ViaRunAgent, "test_result", ConnectionTestResult(False, reason))
    failed = client.post(f"/api/connections/{cid}/test").json()
    assert failed["ok"] is False and failed["message"] == reason
    assert failed["connection"]["last_test"] == {
        "at": failed["connection"]["last_test"]["at"], "ok": False, "message": reason}
    saved = database.get_connection(cid)
    assert saved["last_test_ok"] is False and saved["last_test_message"] == reason


@pytest.mark.parametrize("error, reason", [
    (AuthError("401"), "Chave inválida ou sem login."),
    (NoCreditError("x"), "Conta sem saldo."),
    (TransientError("x"), "Servidor fora do ar ou sem resposta."),
    (RateLimitError("x"), "Servidor fora do ar ou sem resposta."),
    (ValueError("x"), "Falha ao testar a conexão."),
])
def test_testar_traduz_as_falhas_do_provedor(client, monkeypatch, error, reason):
    cid = _create(client)["id"]

    async def failing(config):
        raise error
    monkeypatch.setattr(_provider(), "test_connection", failing)
    result = client.post(f"/api/connections/{cid}/test").json()
    assert (result["ok"], result["message"]) == (False, reason)
    assert database.get_connection(cid)["last_test_message"] == reason


def test_testar_com_tempo_esgotado(client, monkeypatch):
    cid = _create(client)["id"]

    async def slow(config):
        await asyncio.sleep(5)
    monkeypatch.setattr(_provider(), "test_connection", slow)
    monkeypatch.setattr(connections, "_TEST_TIMEOUT_S", 0.05)
    result = client.post(f"/api/connections/{cid}/test").json()
    assert (result["ok"], result["message"]) == (False, "Servidor fora do ar ou sem resposta.")


def test_testar_esconde_a_chave_que_aparecer_na_mensagem(client, monkeypatch):
    cid = _create(client, api_key=KEY)["id"]
    seen = []

    async def echo(config):
        seen.append(config)
        return ConnectionTestResult(False, f"chave {config.api_key} recusada")
    monkeypatch.setattr(_provider(), "test_connection", echo)
    response = client.post(f"/api/connections/{cid}/test")
    assert SECRET not in response.text
    assert response.json()["message"] == "chave **** recusada"
    assert seen[0].api_key == KEY and KEY not in repr(seen[0])
    assert SECRET not in database.get_connection(cid)["last_test_message"]


def test_mascara_antes_de_cortar():
    masked = connections._mask("a" * 280 + KEY, KEY)
    assert KEY[:20] not in masked
    assert SECRET not in masked
    assert masked.endswith("****")
    assert len(masked) <= connections._MESSAGE_MAX

    long_text = "b" * 500
    assert connections._mask(long_text, KEY) == "b" * connections._MESSAGE_MAX
    assert connections._mask(long_text, None) == "b" * connections._MESSAGE_MAX
    assert connections._mask(None, KEY) == ""


def test_testar_nao_deixa_pedaco_da_chave_no_corte(client, monkeypatch):
    cid = _create(client, api_key=KEY)["id"]

    async def long_echo(config):
        return ConnectionTestResult(False, "a" * 280 + config.api_key)
    monkeypatch.setattr(_provider(), "test_connection", long_echo)
    response = client.post(f"/api/connections/{cid}/test")
    assert response.status_code == 200
    assert KEY[:20] not in response.text and SECRET not in response.text
    assert response.json()["message"].endswith("****")
    saved = database.get_connection(cid)["last_test_message"]
    assert KEY[:20] not in saved and SECRET not in saved


# ── modelos ──
def test_modelos_do_claude_cli(client, monkeypatch):
    cid = _create(client)["id"]
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli", ClaudeCliProvider())
    result = client.get(f"/api/connections/{cid}/models").json()
    assert [m["name"] for m in result["models"]] == ["default", "opus", "sonnet", "haiku"]
    assert result["models"][0] == {"name": "default", "context_window": None,
                                   "max_output_tokens": None}
    assert result["free_text"] is False


def test_modelos_vazios_liberam_texto_livre_e_falha_responde_502(client, monkeypatch):
    cid = _create(client)["id"]
    assert client.get(f"/api/connections/{cid}/models").json() == {"models": [], "free_text": True}

    async def failing(config):
        raise AuthError("401")
    monkeypatch.setattr(_provider(), "list_models", failing)
    response = client.get(f"/api/connections/{cid}/models")
    assert response.status_code == 502
    assert response.json()["detail"] == "Chave inválida ou sem login."


# ── remoção ──
def test_remover_recusa_em_uso_e_apaga_so_a_chave_dela(client):
    cid = _create(client, api_key=KEY)["id"]
    neighbor = _keys_dir() / str(uuid.uuid4())
    neighbor.write_text("chave de outra instalação", encoding="utf-8")

    run_id = client.post("/api/runs", json={**NEW_RUN, "connection_id": cid}).json()["task_id"]
    busy = client.delete(f"/api/connections/{cid}")
    assert busy.status_code == 409
    assert "'Tarefa que usa'" in busy.json()["detail"] and run_id in busy.json()["detail"]

    database.update_run_status(run_id, "done")       # tarefa concluída não bloqueia
    repo = database.create_repo({**REPO, "connection_id": cid})
    busy = client.delete(f"/api/connections/{cid}")
    assert busy.status_code == 409
    assert "Acme/Api" in busy.json()["detail"] and "Tarefa que usa" not in busy.json()["detail"]

    database.update_repo_defaults(repo["id"], {"connection_id": None})
    removed = client.delete(f"/api/connections/{cid}")
    assert removed.status_code == 200 and removed.json() == {"ok": True}
    assert database.get_connection(cid) is None
    assert not (_keys_dir() / cid).exists()
    assert neighbor.read_text(encoding="utf-8") == "chave de outra instalação"
    assert client.delete(f"/api/connections/{cid}").status_code == 404


def test_remover_nao_apaga_a_conexao_se_a_chave_nao_puder_ser_apagada(client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    cid = _create(client, api_key=KEY)["id"]
    original_delete = keystore.delete

    def failing_delete(connection_id):
        raise keystore.KeyStoreError("falha")
    monkeypatch.setattr(connections.keystore, "delete", failing_delete)
    response = client.delete(f"/api/connections/{cid}")
    assert response.status_code == 500
    assert "a conexão foi mantida" in response.json()["detail"]
    assert SECRET not in response.text
    kept = client.get(f"/api/connections/{cid}")
    assert kept.status_code == 200 and kept.json()["has_key"] is True
    assert database.get_connection(cid) is not None
    assert (_keys_dir() / cid).read_text(encoding="utf-8") == KEY
    assert SECRET not in caplog.text

    # Sem a falha, a remoção funciona, e a chave sai antes da linha do banco.
    row_present_when_key_deleted = []

    def spy_delete(connection_id):
        row_present_when_key_deleted.append(database.get_connection(connection_id) is not None)
        original_delete(connection_id)
    monkeypatch.setattr(connections.keystore, "delete", spy_delete)
    removed = client.delete(f"/api/connections/{cid}")
    assert removed.status_code == 200 and removed.json() == {"ok": True}
    assert row_present_when_key_deleted == [True]
    assert database.get_connection(cid) is None
    assert not (_keys_dir() / cid).exists()
    assert SECRET not in caplog.text


# ── a chave não vaza ──
def test_a_chave_nao_aparece_em_respostas_logs_banco_nem_artefatos(client, caplog):
    caplog.set_level(logging.DEBUG)
    cid = _create(client, api_key=KEY)["id"]
    run_id = client.post("/api/runs", json={**NEW_RUN, "connection_id": cid}).json()["task_id"]
    database.create_repo({**REPO, "connection_id": cid})
    responses = [
        client.get("/api/connections"),
        client.get(f"/api/connections/{cid}"),
        client.get("/api/connections/kinds"),
        client.get("/api/health"),
        client.get("/api/runs"),
        client.get(f"/api/runs/{run_id}"),
        client.post(f"/api/connections/{cid}/test"),
        client.get(f"/api/connections/{cid}/models"),
        client.put(f"/api/connections/{cid}", json={"name": "Outro nome"}),
    ]
    for response in responses:
        assert response.status_code == 200, response.text
        assert SECRET not in response.text
    assert SECRET not in caplog.text

    db_path = Path(app_config.settings.db_path)
    for path in [db_path, *db_path.parent.glob(db_path.name + "-*")]:
        assert SECRET.encode() not in path.read_bytes()
    artifacts = [p for p in app_config.RUNS_DIR.rglob("*") if p.is_file()]
    assert artifacts
    for path in artifacts:
        assert SECRET.encode() not in path.read_bytes()


# ── migração inicial ──
def _strip_connection(run_id):
    conn = database._get_conn()
    with database._lock, conn:
        conn.execute(
            "UPDATE runs SET task_input_json = json_remove(task_input_json, '$.connection_id', "
            "'$.connection_name', '$.connection_kind') WHERE id = ?", (run_id,))


def _quiet_loops(monkeypatch):
    """Laços periódicos do servidor parados: o teste só exercita a subida (lifespan)."""
    from app.processes import issue_sync

    async def idle():
        await asyncio.Event().wait()
    monkeypatch.setattr(lifecycle, "retention_loop", idle)
    monkeypatch.setattr(issue_sync, "sync_loop", idle)


def test_migracao_em_instalacao_nova_nao_cria_conexao():
    assert connections.migrate_initial() is None
    assert database.count_connections() == 0
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_SKIPPED

    # Depois de decidida, a migração não volta a ser avaliada.
    database.create_repo(REPO)
    make_ctx(connection=False)
    assert connections.migrate_initial() is None
    assert database.count_connections() == 0


def test_migracao_cria_uma_conexao_e_vincula_tudo():
    idle = make_ctx(connection=False).run.task_id
    done = make_ctx(connection=False).run.task_id
    for run_id in (idle, done):
        _strip_connection(run_id)
    database.update_run_status(done, "done")
    repo = database.create_repo(REPO)

    created = connections.migrate_initial()
    assert (created["name"], created["kind"]) == ("Claude (CLI)", "claude_cli")
    assert database.count_connections() == 1
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_CREATED
    for run_id in (idle, done):
        task_input = database.get_run(run_id)["task_input"]
        assert (task_input["connection_id"], task_input["connection_name"],
                task_input["connection_kind"]) == (created["id"], "Claude (CLI)", "claude_cli")
    assert database.get_repo(repo["id"])["connection_id"] == created["id"]

    assert connections.migrate_initial() is None
    assert database.count_connections() == 1
    later = make_ctx(connection=False).run.task_id
    assert connections.migrate_initial() is None
    assert database.get_run(later)["task_input"]["connection_id"] is None


def test_migracao_so_com_repositorio_tambem_cria():
    repo = database.create_repo(REPO)
    created = connections.migrate_initial()
    assert created is not None and database.count_connections() == 1
    assert database.get_repo(repo["id"])["connection_id"] == created["id"]


def test_servidor_novo_nao_cria_conexao_ao_reiniciar_com_repositorio_e_tarefa(monkeypatch):
    _quiet_loops(monkeypatch)
    RUNS.clear()
    with TestClient(app) as running:              # primeira subida: instalação nova
        assert running.get("/api/health").json()["has_connection"] is False
        response = running.post("/api/runs", json=NEW_RUN)
        assert response.status_code == 200
        run_id = response.json()["task_id"]
        repo = database.create_repo(REPO)
    assert database.count_connections() == 0

    RUNS.clear()
    with TestClient(app) as running:              # reinício com tarefa e repositório sem conexão
        assert running.get("/api/health").json()["has_connection"] is False
        assert running.get("/api/connections").json() == {"connections": []}
        assert RUNS[run_id].task_input.connection_id is None
    assert database.count_connections() == 0
    assert database.get_run(run_id)["task_input"]["connection_id"] is None
    assert database.get_repo(repo["id"])["connection_id"] is None
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_SKIPPED


def test_conexao_inicial_removida_nao_volta_ao_reiniciar(monkeypatch):
    _quiet_loops(monkeypatch)
    run_id = make_ctx(connection=False).run.task_id
    _strip_connection(run_id)
    repo = database.create_repo(REPO)

    RUNS.clear()
    with TestClient(app) as running:              # instalação antiga: a migração cria a conexão
        [created] = running.get("/api/connections").json()["connections"]
        assert (created["name"], created["kind"]) == ("Claude (CLI)", "claude_cli")
        assert database.get_repo(repo["id"])["connection_id"] == created["id"]
        # O usuário conclui a tarefa, desvincula o repositório e remove a conexão.
        database.update_run_status(run_id, "done")
        database.update_repo_defaults(repo["id"], {"connection_id": None})
        removed = running.delete(f"/api/connections/{created['id']}")
        assert removed.status_code == 200, removed.text
    assert database.count_connections() == 0

    RUNS.clear()
    with TestClient(app) as running:              # reinício: a conexão não volta
        assert running.get("/api/health").json()["has_connection"] is False
        assert running.get("/api/connections").json() == {"connections": []}
    assert database.count_connections() == 0
    assert database.get_repo(repo["id"])["connection_id"] is None
    # A tarefa concluída guarda só a cópia antiga da conexão removida.
    assert database.get_run(run_id)["task_input"]["connection_id"] == created["id"]
    assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_CREATED
