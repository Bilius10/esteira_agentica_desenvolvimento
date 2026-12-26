"""Fila, parar, tentar de novo, reinício do servidor, exclusão, tarefas trazidas de issues e
a conexão de LLM exigida para iniciar."""
import asyncio
import contextlib
import json
import time
import uuid
from types import SimpleNamespace

import pytest

import app.config as app_config
import app.pipeline.engine as engine_mod
import app.pipeline.llm.registry as llm_registry
from app import database
from app.events import global_bus
from app.models import IssueInfo, RunStatus, StepStatus, TaskInput, TaskInputRequest, TaskSettings
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS
from app.pipeline.llm.base import ConnectionTestResult
from app.processes import connections
from tests.conftest import (
    ViaRunAgent,
    coder_answer,
    connection_fields,
    make_ctx,
    planner_answer,
    pr_info,
)

ISSUE_URL = "https://github.com/Acme/Api/issues/12"
IMPORTED_TITLE = "Login falha com e-mail maiúsculo"


async def until(condition, message="condição não atingida"):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


def limit(monkeypatch, n):
    monkeypatch.setattr(app_config.settings, "max_concurrent_runs", n)
    engine_mod.init_semaphore()


def restart():
    """Reinicia o servidor: a memória se perde e só o banco e o disco ficam."""
    RUNS.clear()
    lifecycle.restore_runs()


async def abandon(task):
    """Encerra a task da run antiga, como o fim do processo faria num reinício de verdade.

    Sem isso ela continua viva no mesmo event loop. No caso do s7, se ela ainda estiver no
    ``offload`` que vem antes da chamada ao agente quando o dublê travado é trocado de volta
    pelo original, ela chama o agente normal e segue a pipeline em paralelo com a run
    restaurada: mesmo workspace, mesma branch, e ao terminar apaga o workspace.
    """
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def wait_checkpoint(ctx):
    await until(lambda: ctx.run.status == RunStatus.WAITING, "não chegou ao checkpoint")


def _imported_ctx(description="", needs_completion=True, assoc="NONE"):
    """Tarefa trazida da issue #12 no cadastro do repositório (fixture de teste).

    Grava repositório, run e registro da issue numa transação só, como o cadastro faz,
    e só depois publica a run. A tarefa usa a conexão padrão do teste.
    """
    holder = []
    fields = connection_fields()       # lida antes da transação, como o cadastro faz

    def build_runs(repo_id):
        ctx = engine_mod.RunContext(TaskInput(
            title=IMPORTED_TITLE, description=description,
            repo_url="https://github.com/Acme/Api", repo_id=repo_id,
            settings=TaskSettings(checkpoint_enabled=False),
            issue=IssueInfo(number=12, url=ISSUE_URL, labels=["bug"], author="fulano",
                            author_association=assoc),
            needs_completion=needs_completion,
            **fields,
        ))
        holder.append(ctx)
        return [(ctx.run, ctx.task_input)]

    database.create_repo_with_issues(
        {"slug": "acme/api", "full_name": "Acme/Api", "url": "https://github.com/Acme/Api"},
        build_runs, [])
    engine_mod.publish_run(holder[0])
    return holder[0]


def _completion(ctx, description="Normalizar o e-mail antes de comparar.", **fields):
    return TaskInputRequest(**{
        "title": "Login com e-mail maiúsculo", "description": description,
        "repo_url": "https://github.com/Acme/Api", "repo_id": ctx.run.repo_id,
        "settings": TaskSettings(checkpoint_enabled=False), **fields,
    })


def _mark_issue(ctx, **flags):
    """Liga marcas da issue (``changed``/``closed``) direto na memória da run."""
    marked = ctx.task_input.issue.model_copy(update=flags)
    ctx.task_input = ctx.task_input.model_copy(update={"issue": marked})


def _strip_connection(run_id):
    """Simula um registro antigo: o task_input_json sem os campos de conexão."""
    conn = database._get_conn()
    with database._lock, conn:
        conn.execute(
            "UPDATE runs SET task_input_json = json_remove(task_input_json, '$.connection_id', "
            "'$.connection_name', '$.connection_kind') WHERE id = ?", (run_id,))


# ── vaga e fila ──
def test_quem_espera_aprovacao_nao_ocupa_vaga(monkeypatch):
    limit(monkeypatch, 1)

    async def main():
        a, b = make_ctx(checkpoint=True), make_ctx()
        lifecycle.start(a)
        await wait_checkpoint(a)
        lifecycle.start(b)
        await b.task
        assert b.run.status == RunStatus.DONE
        a.resolve_checkpoint({"decision": "approve"})
        await a.task
        assert a.run.status == RunStatus.DONE
        assert engine_mod._run_semaphore._value == 1
    asyncio.run(main())


def test_quem_espera_o_pr_nao_ocupa_vaga(monkeypatch, github):
    limit(monkeypatch, 1)
    github.views = [pr_info()]

    async def main():
        a, b = make_ctx(), make_ctx()
        lifecycle.start(a)
        await until(lambda: a.summary()["awaiting_review"])
        lifecycle.start(b)
        await until(lambda: b.summary()["awaiting_review"])
        for ctx in (a, b):
            assert ctx.request_stop()
            await ctx.task
            assert ctx.run.step("s12").status == StepStatus.ERROR
            assert not ctx.summary()["awaiting_review"]
        assert engine_mod._run_semaphore._value == 1
    asyncio.run(main())


def test_iniciar_duas_vezes_executa_uma(agents):
    async def main():
        ctx = make_ctx()
        lifecycle.start(ctx)
        with pytest.raises(lifecycle.RunConflict):
            lifecycle.start(ctx)
        await ctx.task
        assert agents.names() == ["analyst", "planner", "coder", "reviewer"]
    asyncio.run(main())


def test_parar_na_fila_devolve_ao_backlog_e_permite_iniciar(monkeypatch):
    limit(monkeypatch, 1)

    async def main():
        await engine_mod._run_semaphore.acquire()                 # outra run ocupa a vaga
        ctx = make_ctx()
        lifecycle.start(ctx)
        await until(lambda: ctx.queued)
        assert ctx.card()["queued"] and ctx.run.status == RunStatus.IDLE
        assert ctx.request_stop()
        await until(lambda: not ctx.active)
        assert (ctx.queued, ctx.run.status, ctx.run.phase) == (False, RunStatus.IDLE, "backlog")

        engine_mod._run_semaphore.release()
        lifecycle.start(ctx)
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
        assert engine_mod._run_semaphore._value == 1
    asyncio.run(main())


def test_parar_o_retry_na_fila_mantem_a_etapa_em_erro(monkeypatch, agents):
    limit(monkeypatch, 1)
    agents.sequence("planner", RuntimeError("caiu"))

    async def main():
        ctx = make_ctx()
        lifecycle.start(ctx)
        await ctx.task
        assert ctx.failed_step().id == "s4"
        logs = len(ctx.run.step("s4").logs)

        await engine_mod._run_semaphore.acquire()
        lifecycle.retry(ctx)
        await until(lambda: ctx.queued)
        ctx.request_stop()
        await until(lambda: not ctx.active)
        assert ctx.run.status == RunStatus.ERROR
        assert ctx.failed_step().id == "s4" and len(ctx.run.step("s4").logs) == logs
        engine_mod._run_semaphore.release()
    asyncio.run(main())


def test_parar_na_fila_depois_de_aprovar_o_plano(monkeypatch):
    limit(monkeypatch, 1)

    async def main():
        ctx = make_ctx(checkpoint=True)
        lifecycle.start(ctx)
        await wait_checkpoint(ctx)
        await engine_mod._run_semaphore.acquire()
        ctx.resolve_checkpoint({"decision": "approve"})
        await until(lambda: ctx.queued)
        ctx.request_stop()
        await ctx.task
        assert (ctx.run.status, ctx.failed_step().id, ctx.queued) == (RunStatus.ERROR, "s5", False)
        engine_mod._run_semaphore.release()
        assert engine_mod._run_semaphore._value == 1              # a vaga alheia não foi devolvida em dobro
    asyncio.run(main())


# ── tentar de novo ──
def test_erro_inesperado_deixa_a_etapa_pronta_para_retry(monkeypatch):
    handler = engine_mod.HANDLERS["s3"]

    async def quebra(ctx):
        ctx.set_status("s3", StepStatus.RUNNING)
        raise KeyError("x")

    async def main():
        ctx = make_ctx()
        monkeypatch.setitem(engine_mod.HANDLERS, "s3", quebra)
        lifecycle.start(ctx)
        await ctx.task
        assert ctx.run.status == RunStatus.ERROR
        assert ctx.run.step("s3").status == StepStatus.ERROR
        monkeypatch.setitem(engine_mod.HANDLERS, "s3", handler)
        assert lifecycle.retry(ctx) == "s3"
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
    asyncio.run(main())


def test_retry_so_vale_para_run_em_erro():
    async def main():
        ctx = make_ctx()
        with pytest.raises(lifecycle.RunConflict):
            lifecycle.retry(ctx)
        lifecycle.start(ctx)
        await ctx.task
        with pytest.raises(lifecycle.RunConflict):
            lifecycle.retry(ctx)
        assert not ctx.request_stop()
    asyncio.run(main())


def test_tentar_de_novo_preserva_os_logs_do_coder(agents):
    agents.sequence("coder", RuntimeError("caiu"), coder_answer)

    async def main():
        ctx = make_ctx()
        lifecycle.start(ctx)
        await ctx.task
        assert ctx.failed_step().id == "s7"
        lifecycle.retry(ctx)
        await ctx.task
        return ctx
    ctx = asyncio.run(main())

    assert ctx.run.status == RunStatus.DONE
    memory = [line.msg for line in ctx.run.step("s7").logs]
    saved = [log["msg"] for log in database.get_run_full(ctx.run.task_id)["logs"] if log["step_id"] == "s7"]
    for msgs in (memory, saved):
        failure = next(i for i, m in enumerate(msgs) if "Falha no Coder (caiu)" in m)
        separator = next(i for i, m in enumerate(msgs) if "Nova execução do Coder" in m)
        assert failure < separator
    assert "──── Nova execução do Coder (#2, tentativa 1) ────" in memory
    assert saved == memory


# ── reinício do servidor ──
def test_tarefa_do_backlog_sobrevive_ao_reinicio():
    async def main():
        run_id = make_ctx().run.task_id
        restart()
        ctx = RUNS[run_id]
        assert ctx.run.status == RunStatus.IDLE and ctx.run.started_at is None
        lifecycle.start(ctx)
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
    asyncio.run(main())


@pytest.mark.parametrize("step_id", ["s5", "s7", "s12"])
def test_run_interrompida_pelo_reinicio_continua_de_onde_parou(agents, github, step_id):
    async def main():
        never = asyncio.Event()
        ctx = make_ctx(checkpoint=step_id == "s5")
        run_id = ctx.run.task_id
        original = agents.run
        if step_id == "s7":
            async def travado(*args, **kwargs):
                if "você é o **coder**" in args[1].lower():
                    await never.wait()
                return await original(*args, **kwargs)
            engine_mod_base().run_agent_async = travado
        if step_id == "s12":
            github.views = [pr_info()]
        lifecycle.start(ctx)
        if step_id == "s12":
            await until(lambda: ctx.summary()["awaiting_review"])
        else:
            await until(lambda: ctx.run.step(step_id).status in (StepStatus.RUNNING, StepStatus.WAITING))
        branch, tokens = ctx.branch_name, ctx.run.tokens

        restart()                                                  # a task antiga ficou para trás
        await abandon(ctx.task)                                    # ...e morre com o processo antigo
        engine_mod_base().run_agent_async = original
        github.views = [pr_info("APPROVED")]
        new = RUNS[run_id]
        assert new is not ctx and new.run.status == RunStatus.ERROR
        assert new.failed_step().id == step_id
        assert "reiniciado" in new.run.step(step_id).logs[-1].msg
        assert not any(k in new.run.step(step_id).extra for k in ("checkpoint", "awaiting_review"))
        assert (new.branch_name, new.run.tokens) == (branch, tokens)
        assert new.workspace.is_dir()

        lifecycle.retry(new)
        if step_id == "s5":
            await wait_checkpoint(new)
            new.resolve_checkpoint({"decision": "approve"})
        await new.task
        assert new.run.status == RunStatus.DONE
        ctx.task.cancel()
    asyncio.run(main())


def engine_mod_base():
    import app.pipeline.agents.base as base
    return base


def test_registro_invalido_nao_impede_o_servidor_de_subir():
    good = make_ctx().run.task_id
    bad = make_ctx().run.task_id
    conn = database._get_conn()
    conn.execute("UPDATE runs SET task_input_json = NULL, status = 'running' WHERE id = ?", (bad,))
    conn.commit()
    restart()
    assert good in RUNS and bad not in RUNS
    assert database.get_run(bad)["status"] == "error"


def test_etapa_refeita_descarta_os_logs_antigos_no_banco():
    ctx = make_ctx()
    ctx.log("s2", "INFO", "antigo")
    ctx.set_extra("s2", {"pr_round": 1})
    ctx.reset_step("s2")
    row = database.get_run_full(ctx.run.task_id)
    assert row["logs"] == []
    assert row["steps"][0]["extra"] == {} and row["steps"][0]["status"] == "pending"


def test_reset_step_com_keep_logs_mantem_o_banco():
    ctx = make_ctx()
    ctx.log("s7", "INFO", "execução anterior")
    ctx.set_extra("s7", {"executions": 1, "x": 1})
    ctx.reset_step("s7", keep_logs=True)
    row = database.get_run_full(ctx.run.task_id)
    assert [log["msg"] for log in row["logs"] if log["step_id"] == "s7"] == ["execução anterior"]
    saved = next(s for s in row["steps"] if s["step_id"] == "s7")
    assert saved["extra"] == {"executions": 1} and saved["status"] == "pending"
    step = ctx.run.step("s7")
    assert [line.msg for line in step.logs] == ["execução anterior"]
    assert step.extra == {"executions": 1} and step.status == StepStatus.PENDING


# ── excluir e retenção ──
def test_excluir_apaga_banco_e_disco():
    async def main():
        ctx = make_ctx(checkpoint=True)
        run_id = ctx.run.task_id
        lifecycle.start(ctx)
        await wait_checkpoint(ctx)
        with pytest.raises(lifecycle.RunConflict):
            await lifecycle.delete(run_id)
        ctx.request_stop()
        await ctx.task
        events = global_bus.subscribe(global_bus.last_id)
        assert await lifecycle.delete(run_id)
        assert events.get_nowait()[1] == {"type": "run_deleted", "task_id": run_id}
        assert database.get_run(run_id) is None and run_id not in RUNS
        assert not (app_config.WORKSPACES_DIR / run_id).exists()
        assert not (app_config.RUNS_DIR / run_id).exists()
        assert not await lifecycle.delete(run_id)
    asyncio.run(main())


def test_retencao_ignora_run_antiga_que_voltou_a_executar():
    old = time.time() - 40 * 86400
    ctx, finished = make_ctx(), make_ctx()
    conn = database._get_conn()
    conn.execute("UPDATE runs SET status = 'error', ended_at = ?", (old,))
    conn.commit()
    ctx.begin()
    assert database.get_run(ctx.run.task_id)["ended_at"] is None
    assert database.expired_run_ids(30) == [finished.run.task_id]
    assert database.expired_run_ids(0) == []


def test_tempo_conta_a_partir_do_inicio():
    async def main():
        ctx = make_ctx()
        assert ctx.run.started_at is None
        before = time.time()
        lifecycle.start(ctx)
        await ctx.task
        assert ctx.run.started_at >= before
        assert database.get_run(ctx.run.task_id)["started_at"] == ctx.run.started_at
    asyncio.run(main())


# ── tarefas trazidas de issues ──
def test_start_recusa_tarefa_incompleta():
    ctx = _imported_ctx()
    with pytest.raises(lifecycle.RunConflict, match="Complete os dados"):
        lifecycle.start(ctx)
    assert ctx.task is None and not ctx.active
    assert ctx.run.status == RunStatus.IDLE
    assert database.get_run(ctx.run.task_id)["status"] == "idle"


def test_importada_incompleta_sobrevive_ao_reinicio():
    run_id = _imported_ctx().run.task_id
    restart()
    ctx = RUNS[run_id]
    assert ctx.run.status == RunStatus.IDLE
    assert database.get_run(run_id)["status"] == "idle"
    assert ctx.task_input.description == ""
    assert ctx.task_input.needs_completion is True
    assert ctx.task_input.issue == IssueInfo(number=12, url=ISSUE_URL, labels=["bug"],
                                             author="fulano", author_association="NONE")
    assert ctx.summary()["needs_completion"] is True
    assert ctx.summary()["issue"]["number"] == 12
    with pytest.raises(lifecycle.RunConflict):
        lifecycle.start(ctx)


def test_update_completa_e_preserva_a_issue():
    async def main():
        ctx = _imported_ctx()
        new = lifecycle.update(ctx, _completion(ctx))
        assert new.needs_completion is False
        assert new.issue == IssueInfo(number=12, url=ISSUE_URL, labels=["bug"], author="fulano",
                                      author_association="NONE")
        assert ctx.task_input is new
        saved = database.get_run(ctx.run.task_id)["task_input"]
        assert saved["needs_completion"] is False and saved["issue"]["number"] == 12
        assert ctx.run.outputs["task_input.json"]["needs_completion"] is False

        lifecycle.start(ctx)
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
    asyncio.run(main())


def test_update_recusa_trocar_o_repositorio_da_importada():
    ctx = _imported_ctx()
    original_repo = ctx.run.repo_id
    other = database.create_repo({"slug": "acme/web", "full_name": "Acme/Web",
                                  "url": "https://github.com/Acme/Web"})
    for repo_id in (other["id"], None):
        with pytest.raises(lifecycle.RunConflict, match="repositório"):
            lifecycle.update(ctx, _completion(ctx, repo_id=repo_id))
    assert ctx.run.repo_id == original_repo
    assert ctx.task_input.needs_completion is True
    assert database.get_run(ctx.run.task_id)["repo_id"] == original_repo


def test_update_com_descricao_em_branco_segue_incompleta():
    ctx = _imported_ctx()
    new = lifecycle.update(ctx, _completion(ctx, description="   ", title="Novo título"))
    assert new.needs_completion is True
    assert new.title == "Novo título" and new.issue.number == 12
    with pytest.raises(lifecycle.RunConflict, match="Complete os dados"):
        lifecycle.start(ctx)


def test_excluir_importada_marca_a_issue_como_excluida():
    async def main():
        ctx = _imported_ctx()
        run_id, repo_id = ctx.run.task_id, ctx.run.repo_id
        assert await lifecycle.delete(run_id)
        assert database.get_run(run_id) is None and run_id not in RUNS
        [record] = database.list_repo_issues(repo_id)
        assert (record["issue_number"], record["state"], record["run_id"]) == (12, "deleted", None)
    asyncio.run(main())


# ── marca de edição e busca de issues ──
def test_update_marca_user_edited_e_limpa_issue_alterada():
    ctx = _imported_ctx()
    _mark_issue(ctx, changed=True, closed=True)
    assert ctx.task_input.user_edited is False
    assert lifecycle.was_user_edited(ctx.task_input) is False

    new = lifecycle.update(ctx, _completion(ctx))
    assert new.user_edited is True
    assert new.issue.changed is False and new.issue.closed is True
    assert lifecycle.was_user_edited(new) is True
    saved = database.get_run(ctx.run.task_id)["task_input"]
    assert saved["user_edited"] is True
    assert saved["issue"]["changed"] is False and saved["issue"]["closed"] is True
    assert ctx.run.outputs["task_input.json"]["user_edited"] is True


def test_update_com_descricao_em_branco_tambem_marca_user_edited():
    ctx = _imported_ctx()
    new = lifecycle.update(ctx, _completion(ctx, description="  "))
    assert new.needs_completion is True and new.user_edited is True
    assert lifecycle.was_user_edited(new) is True


@pytest.mark.parametrize("needs_completion, description, expected", [
    (False, "Já revisada antes da marca existir", True),
    (True, "", False),
])
def test_restore_trata_importadas_antigas(needs_completion, description, expected):
    run_id = _imported_ctx(description=description, needs_completion=needs_completion).run.task_id
    conn = database._get_conn()
    with database._lock, conn:   # registro antigo: o task_input_json não tem user_edited
        conn.execute("UPDATE runs SET task_input_json = json_remove(task_input_json, '$.user_edited') "
                     "WHERE id = ?", (run_id,))
    assert "user_edited" not in database.get_run(run_id)["task_input"]

    restart()
    ctx = RUNS[run_id]
    assert ctx.task_input.user_edited is expected
    assert lifecycle.was_user_edited(ctx.task_input) is expected
    assert ctx.task_input.needs_completion is needs_completion


def test_restore_preserva_user_edited_gravado():
    ctx = _imported_ctx()
    lifecycle.update(ctx, _completion(ctx, description=" "))
    restart()
    restored = RUNS[ctx.run.task_id]
    assert restored.task_input.user_edited is True
    assert restored.task_input.needs_completion is True


@pytest.mark.parametrize("state", ["running", "waiting", "done", "error", "queued", "active"])
def test_apply_issue_sync_nao_mexe_em_tarefa_iniciada(state):
    ctx = _imported_ctx()
    if state == "queued":
        ctx.queued = True
    elif state == "active":
        ctx.task = SimpleNamespace(done=lambda: False)
    else:
        ctx.run.status = RunStatus(state)
    before = ctx.task_input

    changed = lifecycle.apply_issue_sync(ctx, title="Outro", description="Outra",
                                         changed=True, closed=True)
    assert changed is False
    assert ctx.task_input is before
    assert ctx.run.title == IMPORTED_TITLE
    saved = database.get_run(ctx.run.task_id)
    assert saved["title"] == IMPORTED_TITLE
    assert saved["task_input"]["description"] == ""
    assert saved["task_input"]["issue"]["changed"] is False
    assert saved["task_input"]["issue"]["closed"] is False


def test_apply_issue_sync_atualiza_tarefa_parada(monkeypatch):
    ctx = _imported_ctx()
    events = []
    original = global_bus.publish

    def spy(event):
        events.append(event)
        original(event)

    monkeypatch.setattr(global_bus, "publish", spy)
    assert lifecycle.apply_issue_sync(ctx, title="Título novo", description="Corpo novo") is True

    task_input = ctx.task_input
    assert (task_input.title, task_input.description) == ("Título novo", "Corpo novo")
    assert task_input.needs_completion is True and task_input.user_edited is False
    assert task_input.issue.changed is False and task_input.issue.closed is False
    assert ctx.run.title == "Título novo"
    row = database.get_run(ctx.run.task_id)
    assert row["title"] == "Título novo"
    assert row["task_input"]["description"] == "Corpo novo"
    artifact = app_config.RUNS_DIR / ctx.run.task_id / "task_input.json"
    assert json.loads(artifact.read_text(encoding="utf-8"))["title"] == "Título novo"
    cards = [event["run"] for event in events if event["type"] == "run_updated"]
    assert cards and cards[-1]["title"] == "Título novo"

    # Só a marca de fechada: o texto continua.
    assert lifecycle.apply_issue_sync(ctx, closed=True) is True
    assert ctx.task_input.issue.closed is True and ctx.task_input.title == "Título novo"
    assert database.get_run(ctx.run.task_id)["task_input"]["issue"]["closed"] is True
    assert cards and [e["run"] for e in events if e["type"] == "run_updated"][-1]["issue"]["closed"]

    # Nada mudou: não grava nem emite.
    published = len(events)
    assert lifecycle.apply_issue_sync(ctx, title="Título novo", closed=True) is False
    assert len(events) == published
    assert ctx.task is None and ctx.run.status == RunStatus.IDLE


def test_apply_issue_sync_ignora_tarefa_manual():
    ctx = make_ctx()
    assert lifecycle.apply_issue_sync(ctx, title="Outro", closed=True) is False
    assert ctx.run.title == "Adicionar auth JWT"


# ── conexão de LLM exigida para iniciar ──
def test_start_checked_sem_conexao_recusa_e_mantem_no_backlog():
    ctx = make_ctx(connection=False)

    async def main():
        with pytest.raises(lifecycle.RunConflict, match="Escolha uma conexão"):
            await lifecycle.start_checked(ctx)
    asyncio.run(main())
    with pytest.raises(lifecycle.RunConflict, match="Escolha uma conexão"):
        lifecycle.start(ctx)
    assert ctx.task is None and not ctx.active
    assert ctx.run.status == RunStatus.IDLE
    assert database.get_run(ctx.run.task_id)["status"] == "idle"


def test_start_checked_com_conexao_apagada_recusa():
    ctx = make_ctx()
    database.delete_connection(ctx.task_input.connection_id)

    async def main():
        with pytest.raises(lifecycle.RunConflict, match="não existe mais"):
            await lifecycle.start_checked(ctx)
    asyncio.run(main())
    with pytest.raises(lifecycle.RunConflict, match="não existe mais"):
        lifecycle.start(ctx)
    assert ctx.task is None and database.get_run(ctx.run.task_id)["status"] == "idle"


def test_start_checked_com_teste_falhando_nao_inicia_e_grava_o_resultado(monkeypatch, agents):
    reason = "CLI do Claude sem login. Rode claude login (ou defina ANTHROPIC_API_KEY)."
    monkeypatch.setattr(ViaRunAgent, "test_result", ConnectionTestResult(False, reason))
    ctx = make_ctx()

    async def main():
        with pytest.raises(lifecycle.RunConflict) as err:
            await lifecycle.start_checked(ctx)
        return str(err.value)
    message = asyncio.run(main())
    assert "Claude (CLI)" in message and "não passou no teste" in message and reason in message
    assert ctx.task is None and ctx.run.status == RunStatus.IDLE
    assert database.get_run(ctx.run.task_id)["status"] == "idle"
    saved = database.get_connection(ctx.task_input.connection_id)
    assert saved["last_test_ok"] is False and saved["last_test_message"] == reason
    assert saved["last_test_at"]
    assert agents.calls == []
    assert lifecycle._STARTING == set()


def test_start_checked_com_teste_ok_inicia_e_conclui(agents):
    async def main():
        ctx = make_ctx()
        await lifecycle.start_checked(ctx)
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE
    assert agents.names() == ["analyst", "planner", "coder", "reviewer"]
    assert database.get_connection(ctx.task_input.connection_id)["last_test_ok"] is True


def test_duplo_clique_no_iniciar_lanca_uma_run_so(monkeypatch, agents):
    async def slow_test(config):
        await asyncio.sleep(0.05)
        return ConnectionTestResult(ok=True)
    monkeypatch.setattr(llm_registry._PROVIDERS["claude_cli"], "test_connection", slow_test)

    async def main():
        ctx = make_ctx()
        results = await asyncio.gather(lifecycle.start_checked(ctx), lifecycle.start_checked(ctx),
                                       return_exceptions=True)
        conflicts = [r for r in results if isinstance(r, lifecycle.RunConflict)]
        assert len(conflicts) == 1 and results.count(None) == 1
        assert "sendo iniciada" in str(conflicts[0])
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE
    assert agents.names() == ["analyst", "planner", "coder", "reviewer"]
    assert lifecycle._STARTING == set()


def test_retry_nao_testa_a_conexao_nem_troca_conexao_e_modelo(monkeypatch, agents):
    agents.sequence("planner", RuntimeError("caiu"), planner_answer)
    calls = []

    async def counted(config):
        calls.append(config.kind)
        return ConnectionTestResult(ok=True)
    monkeypatch.setattr(llm_registry._PROVIDERS["claude_cli"], "test_connection", counted)

    async def main():
        ctx = make_ctx()
        connection_id, model = ctx.task_input.connection_id, ctx.task_input.model
        await lifecycle.start_checked(ctx)
        await ctx.task
        assert ctx.failed_step().id == "s4"
        assert lifecycle.retry(ctx) == "s4"
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
        assert (ctx.task_input.connection_id, ctx.task_input.model) == (connection_id, model)
        saved = database.get_run(ctx.run.task_id)["task_input"]
        assert (saved["connection_id"], saved["model"]) == (connection_id, model)
    asyncio.run(main())
    assert calls == ["claude_cli"]


def test_tarefa_antiga_sem_conexao_volta_no_reinicio_mas_nao_inicia():
    run_id = make_ctx(connection=False).run.task_id
    _strip_connection(run_id)
    assert "connection_id" not in database.get_run(run_id)["task_input"]

    restart()
    ctx = RUNS[run_id]
    assert ctx.run.status == RunStatus.IDLE
    assert ctx.task_input.connection_id is None and ctx.task_input.connection_name == ""
    assert ctx.summary()["connection_id"] is None

    async def main():
        with pytest.raises(lifecycle.RunConflict, match="Escolha uma conexão"):
            await lifecycle.start_checked(ctx)
    asyncio.run(main())
    assert ctx.task is None and database.get_run(run_id)["status"] == "idle"


def test_update_sem_conexao_mantem_a_atual_e_a_copia():
    ctx = make_ctx()
    before = ctx.task_input
    body = {"title": "Outro título", "description": "Nova descrição",
            "repo_url": "https://github.com/acme/api"}
    new = lifecycle.update(ctx, TaskInputRequest(**body))
    assert (new.connection_id, new.connection_name, new.connection_kind) == (
        before.connection_id, "Claude (CLI)", "claude_cli")
    saved = database.get_run(ctx.run.task_id)["task_input"]
    assert (saved["connection_id"], saved["connection_name"]) == (before.connection_id, "Claude (CLI)")

    other = database.create_connection({"id": str(uuid.uuid4()), "kind": "claude_cli", "name": "Outra"})
    new = lifecycle.update(ctx, TaskInputRequest(**body, connection_id=other["id"]))
    assert (new.connection_id, new.connection_name) == (other["id"], "Outra")
    with pytest.raises(connections.ConnectionsError) as err:
        lifecycle.update(ctx, TaskInputRequest(**body, connection_id=str(uuid.uuid4())))
    assert err.value.status_code == 422
    assert ctx.task_input.connection_id == other["id"]
