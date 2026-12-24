"""Task-02 (Analyst: análise + skill do agente)."""
import asyncio

import app.pipeline.agents.base as base
from app import database
from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.agents.stream import Activity
from app.pipeline.engine import PipelineEngine
from tests.conftest import analyst_answer, make_ctx

SEPARATOR = "──── Nova execução do Analyst (#2) ────"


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


def saved_logs(ctx, step_id="s2"):
    return [log for log in database.get_run_full(ctx.run.task_id)["logs"] if log["step_id"] == step_id]


def first(msgs, prefix):
    return next(i for i, m in enumerate(msgs) if m.startswith(prefix))


def test_analyst_produces_output_and_steps_done(agents):
    ctx = make_ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s2").status == ctx.run.step("s3").status == StepStatus.DONE

    out = ctx.run.outputs["analyst_output.json"]
    assert out["impacted_files"] == ["app/auth.py"] and out["dependencies"] == ["pyjwt"]
    assert out["task_ref"] == ctx.run.task_id
    assert out["cognitive_base"] == "agents/analyst/CLAUDE.md"
    assert ctx.run.tokens == 4 * 300
    # O Analyst enxerga o repositório de verdade: árvore e arquivos-chave.
    prompt = agents.prompts("analyst")[0]
    assert "requirements.txt" in prompt and "pyjwt" in prompt


def test_skill_enviada_com_a_tarefa_substitui_a_padrao(agents):
    ctx = make_ctx()
    ctx.task_input.agent_prompts = {"analyst": "Você é o **Analyst** da casa."}
    asyncio.run(PipelineEngine().run(ctx))
    assert "Skill enviada com a tarefa" in ctx.run.step("s3").logs[0].msg


# ── acompanhamento ao vivo ──
def test_analyst_registra_atividade_e_resumo(agents):
    agents.activity["analyst"] = lambda ws: [
        Activity("read", f"{ws}/app/__init__.py"),
        Activity("search", "<script>", tool="Grep"),
        Activity("text", "Vou olhar o projeto"),
        Activity("generating"),
        Activity("file", "app/x.py"),
    ]
    ctx = run(make_ctx())
    step = ctx.run.step("s2")
    msgs = [line.msg for line in step.logs]
    text = "\n".join(msgs)

    assert ctx.run.status == RunStatus.DONE
    assert 'Lendo <span class="file">app/__init__.py</span>' in text
    assert str(ctx.workspace) not in text
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "Agente: Vou olhar o projeto" in text
    assert "Leitura concluída — gerando a resposta (1 leituras, 1 buscas)" in text
    assert "Gerado:" not in text

    summaries = [line for line in step.logs if line.msg.startswith("Resumo:")]
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.level == LogLevel.OK
    assert step.logs[-1].msg == summary.msg
    assert "complexidade média · 1 arquivo(s) afetado(s)" in summary.msg
    assert "300 tokens" in summary.msg
    assert "arquivo(s) entregue(s)" not in summary.msg
    assert (first(msgs, "Lendo tarefa") < first(msgs, "Agente iniciado")
            < first(msgs, "Escopo identificado") < first(msgs, "Resumo:"))
    assert "agent_live" not in step.extra


def test_analyst_escapa_arquivos_e_dependencias(agents):
    agents.sequence("analyst", {**analyst_answer(""), "impacted_files": ["app/a<b>.py"],
                                "dependencies": ["<img src=x>"]})
    ctx = run(make_ctx())
    text = "\n".join(line.msg for line in ctx.run.step("s2").logs)

    assert 'Escopo identificado: <span class="file">app/a&lt;b&gt;.py</span>' in text
    assert "Dependências detectadas: &lt;img src=x&gt;" in text
    assert "<img" not in text and "<b>" not in text


def test_falha_e_retry_preservam_logs_do_analyst(agents):
    agents.sequence("analyst", RuntimeError("caiu"), analyst_answer)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s2"
    (summary,) = [line for line in ctx.run.step("s2").logs if line.msg.startswith("Resumo:")]
    assert summary.level == LogLevel.ERR and "sem resultado" in summary.msg

    retry(ctx)
    assert ctx.run.status == RunStatus.DONE
    step = ctx.run.step("s2")
    memory = [line.msg for line in step.logs]
    assert [log["msg"] for log in saved_logs(ctx)] == memory
    for msgs in (memory, [log["msg"] for log in saved_logs(ctx)]):
        assert sum(m.startswith("Agente iniciado") for m in msgs) == 2
        assert sum(m.startswith("Resumo:") for m in msgs) == 2
        assert any(m.startswith("Falha no Analyst") for m in msgs)
        assert SEPARATOR in msgs
        assert msgs.index(SEPARATOR) > first(msgs, "Resumo:")
    assert step.extra.get("executions") == 2


def test_interromper_analyst_preserva_logs(monkeypatch):
    original = base.run_agent_async
    state = {}

    async def analyst_lento(*args, **kwargs):
        if "você é o **analyst**" in args[1].lower():
            on_activity = kwargs["on_activity"]
            on_activity(Activity("read", "app/__init__.py"))
            on_activity(Activity("search", "verify_token", tool="Grep"))
            await state["never"].wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(base, "run_agent_async", analyst_lento)

    async def main():
        state["never"] = asyncio.Event()
        ctx = make_ctx()
        step = ctx.run.step("s2")
        lifecycle.start(ctx)
        await until(lambda: any(line.msg.startswith("Buscando") for line in step.logs))
        assert ctx.request_stop()
        await ctx.task
        return ctx
    ctx = asyncio.run(main())

    step = ctx.run.step("s2")
    assert ctx.failed_step().id == "s2"
    for msgs in ([line.msg for line in step.logs], [log["msg"] for log in saved_logs(ctx)]):
        assert 'Lendo <span class="file">app/__init__.py</span>' in msgs
        assert any(m.startswith("Buscando (Grep)") for m in msgs)
        assert any(m.startswith("Resumo:") and "sem resultado" in m for m in msgs)
    (summary,) = [line for line in step.logs if line.msg.startswith("Resumo:")]
    assert summary.level == LogLevel.WARN
    assert any(log["msg"].startswith("Resumo:") and log["level"] == "WARN" for log in saved_logs(ctx))
    assert "agent_live" not in step.extra
