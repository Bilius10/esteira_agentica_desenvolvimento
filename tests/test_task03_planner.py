"""Task-03 (Planner): plano, branch real e replanejamento."""
import asyncio

import app.pipeline.agents.base as base
from app import database
from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.agents.stream import Activity
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx, planner_answer

SEPARATOR = "──── Nova execução do Planner (#2) ────"


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def retry(ctx):
    async def main():
        lifecycle.retry(ctx)
        await ctx.task
    asyncio.run(main())
    return ctx


async def until(condition, message="condição não atingida", timeout=10.0):
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


def saved_logs(ctx, step_id="s4"):
    return [log for log in database.get_run_full(ctx.run.task_id)["logs"] if log["step_id"] == step_id]


def first(msgs, prefix):
    return next(i for i, m in enumerate(msgs) if m.startswith(prefix))


def test_plan_output_contract(agents):
    ctx = run(make_ctx())
    plan = ctx.run.outputs["plan_output.json"]
    assert ctx.run.step("s4").status == StepStatus.DONE
    assert [s["order"] for s in plan["steps"]] == [1, 2]
    assert plan["pr_description"] and plan["cognitive_base"] == "agents/planner/CLAUDE.md"
    assert "# Análise da Tarefa" in agents.prompts("planner")[0]


def test_plano_mostra_a_branch_que_existe(agents):
    agents.sequence("planner", {"branch_name": "feat/inventada", "steps": [{"order": 1, "action": "x"}]})
    ctx = run(make_ctx())
    assert ctx.run.outputs["plan_output.json"]["branch_name"] == ctx.branch_name
    assert ctx.branch_name in ctx.read_context("planner_context.md")


def test_sem_passos_e_erro(agents):
    agents.sequence("planner", {"steps": []})
    assert run(make_ctx()).failed_step().id == "s4"


# ── acompanhamento ao vivo ──
def test_planner_registra_atividade_e_resumo(agents):
    agents.activity["planner"] = [Activity("read", f"app/m{i % 6}.py") for i in range(12)] + [
        Activity("generating")]
    ctx = run(make_ctx())
    step = ctx.run.step("s4")
    msgs = [line.msg for line in step.logs]

    assert ctx.run.status == RunStatus.DONE
    grouped = [m for m in msgs if m.startswith('Lendo <span class="file">')]
    assert len(grouped) == 2                                       # 6 arquivos: 5 + 1
    assert grouped[0].count('class="file"') == 5 and grouped[1].count('class="file"') == 1
    assert "Leitura concluída — gerando a resposta (12 leituras, 0 buscas)" in msgs
    assert not any(m.startswith("Gerado:") for m in msgs)

    assert sum(m.startswith("Resumo:") for m in msgs) == 1
    assert msgs[-1].startswith("Resumo:")
    assert "12 leituras (6 repetidas)" in msgs[-1] and "2 passo(s)" in msgs[-1]
    assert step.logs[-1].level == LogLevel.OK
    assert (msgs.index('Lendo contexto: <span class="file">analyst_context.md</span>')
            < first(msgs, "Agente iniciado") < first(msgs, "1. Implementar autenticação")
            < first(msgs, "Resumo:"))
    assert "agent_live" not in step.extra


def test_planner_escapa_passos(agents):
    agents.sequence("planner", {"steps": [
        {"order": 1, "action": "<b>Criar</b>", "file": "app/a&b.py"},
        {"order": 2, "action": "Testes", "file": "tests/test_auth.py"},
    ], "pr_description": "x"})
    ctx = run(make_ctx())
    text = "\n".join(line.msg for line in ctx.run.step("s4").logs)

    assert '1. &lt;b&gt;Criar&lt;/b&gt; → <span class="file">app/a&amp;b.py</span>' in text
    assert '2. Testes → <span class="file">tests/test_auth.py</span>' in text
    assert "<b>" not in text


def test_passo_sem_arquivo_nao_mostra_caminho_vazio(agents):
    agents.sequence("planner", {**planner_answer(""), "steps": [{"order": 1, "action": "Revisar"}]})
    ctx = run(make_ctx())
    msgs = [line.msg for line in ctx.run.step("s4").logs]
    assert "1. Revisar" in msgs


def test_falha_e_retry_preservam_logs_do_planner(agents):
    agents.sequence("planner", RuntimeError("caiu"), planner_answer)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s4"
    (summary,) = [line for line in ctx.run.step("s4").logs if line.msg.startswith("Resumo:")]
    assert summary.level == LogLevel.ERR and "sem resultado" in summary.msg

    retry(ctx)
    assert ctx.run.status == RunStatus.DONE
    step = ctx.run.step("s4")
    memory = [line.msg for line in step.logs]
    assert [log["msg"] for log in saved_logs(ctx)] == memory
    for msgs in (memory, [log["msg"] for log in saved_logs(ctx)]):
        assert sum(m.startswith("Agente iniciado") for m in msgs) == 2
        assert sum(m.startswith("Resumo:") for m in msgs) == 2
        assert any(m.startswith("Falha no Planner") for m in msgs)
        assert SEPARATOR in msgs
        assert msgs.index(SEPARATOR) > first(msgs, "Resumo:")
    summaries = [line for line in step.logs if line.msg.startswith("Resumo:")]
    assert summaries[0].level == LogLevel.ERR and "sem resultado" in summaries[0].msg
    assert summaries[1].level == LogLevel.OK and "2 passo(s)" in summaries[1].msg
    assert step.extra.get("executions") == 2


def test_interromper_planner_preserva_logs(monkeypatch):
    original = base.run_agent_async
    state = {}

    async def planner_lento(*args, **kwargs):
        if "você é o **planner**" in args[1].lower():
            on_activity = kwargs["on_activity"]
            on_activity(Activity("read", "app/__init__.py"))
            on_activity(Activity("search", "verify_token", tool="Grep"))
            await state["never"].wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(base, "run_agent_async", planner_lento)

    async def main():
        state["never"] = asyncio.Event()
        ctx = make_ctx()
        step = ctx.run.step("s4")
        lifecycle.start(ctx)
        await until(lambda: any(line.msg.startswith("Buscando") for line in step.logs))
        assert ctx.request_stop()
        await ctx.task
        return ctx
    ctx = asyncio.run(main())

    step = ctx.run.step("s4")
    assert ctx.failed_step().id == "s4"
    for msgs in ([line.msg for line in step.logs], [log["msg"] for log in saved_logs(ctx)]):
        assert 'Lendo <span class="file">app/__init__.py</span>' in msgs
        assert any(m.startswith("Buscando (Grep)") for m in msgs)
        assert any(m.startswith("Resumo:") for m in msgs)
    (summary,) = [line for line in step.logs if line.msg.startswith("Resumo:")]
    assert summary.level == LogLevel.WARN
    assert any(log["msg"].startswith("Resumo:") and log["level"] == "WARN" for log in saved_logs(ctx))
    assert "agent_live" not in step.extra
