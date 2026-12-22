"""Ajuste pedido no PR volta ao Analyst; checkpoint ocupa a raia de aprovação."""
import asyncio

import pytest

import app.pipeline.steps.step02_analyst as step02_mod
import app.pipeline.steps.step03_planner as step03_mod
import app.pipeline.steps.step08_reviewer as step08_mod
import app.processes.github as github_mod
from app import database
from app.models import RunStatus, StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run
from app.pipeline.steps.step11_ci import _requested_changes

PEDIDO = "Traga o crm do médico também"


def _ctx(checkpoint=False):
    req = TaskInputRequest(
        title="Busca de médicos",
        description="Retornar nome, email e telefone.",
        repo_url="https://github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = checkpoint
    return create_run(ti)


@pytest.fixture
def prompts(monkeypatch):
    """Registra (agente, prompt) de cada chamada, mantendo as respostas do conftest."""
    calls = []
    for name, mod in (("analyst", step02_mod), ("planner", step03_mod), ("reviewer", step08_mod)):
        original = mod.run_agent_async

        async def spy(model, system, user, *args, _name=name, _original=original, **kwargs):
            calls.append((_name, user))
            return await _original(model, system, user, *args, **kwargs)

        monkeypatch.setattr(mod, "run_agent_async", spy)
    return calls


def _review_sequence(monkeypatch, *answers):
    """Cada consulta ao PR devolve a próxima resposta; a última se repete."""
    queue = list(answers)
    monkeypatch.setattr(
        github_mod, "review_decision",
        lambda ws, n: queue.pop(0) if len(queue) > 1 else queue[0],
    )


def _pr(decision="", reviews=(), comments=()):
    return {"state": "OPEN", "decision": decision, "reviews": list(reviews), "comments": list(comments)}


def test_comentario_no_pr_volta_ao_analyst_com_o_contexto_anterior(monkeypatch, prompts):
    comment = {"author": "user", "body": PEDIDO}
    _review_sequence(
        monkeypatch,
        _pr(), _pr(comments=[comment]),                        # 1ª validação: chega o pedido
        _pr("APPROVED", comments=[comment]),                   # 2ª validação: aprovado
    )
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))

    assert ctx.run.status == RunStatus.DONE
    assert [name for name, _ in prompts] == ["analyst", "planner", "reviewer"] * 2
    first, second = prompts[:3], prompts[3:]
    assert all(PEDIDO not in user for _, user in first)
    assert all(PEDIDO in user for _, user in second)
    for _, user in second[:2]:
        assert "MODO AJUSTE DE PR" in user
        assert "# Análise da Tarefa" in user
        assert "# Plano de Implementação" in user
        assert "def verify_token" in user                      # código já entregue
    assert "NÃO é gap" in second[2][1]
    assert ctx.run.step("s2").extra["pr_round"] == 1
    assert ctx.run.step("s6").status == StepStatus.DONE        # não clonou de novo


def test_ajuste_do_pr_reinicia_as_tentativas_do_reviewer(monkeypatch):
    comment = {"author": "user", "body": PEDIDO}
    _review_sequence(monkeypatch, _pr(), _pr(comments=[comment]), _pr("APPROVED", comments=[comment]))
    ctx = _ctx()
    ctx.attempt = 3
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.status == RunStatus.DONE
    assert ctx.attempt == 1


def test_pedido_ja_tratado_nao_se_repete():
    review = {"state": "CHANGES_REQUESTED", "body": PEDIDO}
    info = _pr("CHANGES_REQUESTED", reviews=[review])
    zero = {"reviews": 0, "comments": 0}
    seen = {"reviews": 1, "comments": 0}
    assert _requested_changes(info, zero, handled_before=False) == PEDIDO
    assert _requested_changes(info, seen, handled_before=True) == ""
    novo = _pr("CHANGES_REQUESTED", reviews=[review, {"state": "CHANGES_REQUESTED", "body": "Outro"}])
    assert _requested_changes(novo, seen, handled_before=True) == "Outro"


def test_todos_os_comentarios_novos_sao_considerados():
    info = _pr(comments=[{"body": "antigo"}, {"body": "um"}, {"body": "dois"}])
    assert _requested_changes(info, {"reviews": 0, "comments": 1}, handled_before=True) == "um\n\ndois"


async def _until_waiting(ctx):
    for _ in range(300):
        if ctx.run.status == RunStatus.WAITING:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("não chegou ao checkpoint")


def test_checkpoint_move_para_aprovacao():
    async def main():
        ctx = _ctx(checkpoint=True)
        task = asyncio.create_task(PipelineEngine().run(ctx))
        await _until_waiting(ctx)
        assert ctx.run.phase == "aprovacao"
        assert database.get_run(ctx.run.task_id)["phase"] == "aprovacao"
        assert ctx.run.step("s5").started_at is not None
        ctx.resolve_checkpoint({"decision": "approve"})
        await task
    asyncio.run(main())


def test_parar_no_checkpoint_permite_retry():
    async def main():
        ctx = _ctx(checkpoint=True)
        ctx.task = asyncio.create_task(PipelineEngine().run(ctx))
        await _until_waiting(ctx)
        ctx.request_stop()
        await asyncio.wait([ctx.task])
        assert ctx.run.status == RunStatus.ERROR
        assert ctx.run.step("s5").status == StepStatus.ERROR
        assert "checkpoint" not in ctx.run.step("s5").extra
    asyncio.run(main())


def test_link_do_pr_e_artefatos_ficam_no_banco():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    outputs = database.get_run(ctx.run.task_id)["outputs"]
    assert outputs["pr_result.json"]["pr_url"] == "https://github.com/acme/api/pull/42"
    assert outputs["_diff"]
    assert ctx.card()["pr_url"] == "https://github.com/acme/api/pull/42"
