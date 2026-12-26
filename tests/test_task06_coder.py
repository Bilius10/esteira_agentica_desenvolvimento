"""Task-06 (Coder): contrato, gravação segura, diff e acompanhamento ao vivo."""
import asyncio

import pytest

import app.config as app_config
import app.pipeline.agents.base as base
from app import database
from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.agents.prompting import GENERATING_ANSWER, ActivityReporter, planner_result
from app.pipeline.agents.stream import Activity
from app.pipeline.engine import PipelineEngine
from tests.conftest import coder_answer, git, make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def with_files(*files):
    return {**coder_answer(""), "files": list(files)}


async def until(condition, message="condição não atingida", timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


def is_coder(system):
    return "você é o **coder**" in system.lower()


def summary_of(logs):
    return [line for line in logs if line.msg.startswith("Resumo:")]


def saved_logs(ctx, step_id="s7"):
    return [log for log in database.get_run_full(ctx.run.task_id)["logs"] if log["step_id"] == step_id]


def test_coder_output_contract():
    ctx = run(make_ctx())
    out = ctx.run.outputs["coder_output.json"]
    assert ctx.run.step("s7").status == StepStatus.DONE
    assert (out["attempt"], out["test_result"]) == (1, "pass")
    assert out["files_changed"] == ["app/auth.py"] and out["tests_written"] == ["tests/test_auth.py"]


def test_diff_e_o_real():
    diff = run(make_ctx()).run.outputs["_diff"]
    assert "diff --git a/app/auth.py b/app/auth.py" in diff
    assert "+def verify_token(token): pass" in diff


@pytest.mark.parametrize("path", ["../fora.py", "/tmp/fora.py", ".git/hooks/pre-commit"])
def test_caminho_fora_do_repositorio_nao_grava_nada(agents, tmp_path, path):
    agents.sequence("coder", with_files({"path": "app/ok.py", "content": "x"}, {"path": path, "content": "x"}))
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s7"
    assert not (ctx.workspace / "app" / "ok.py").exists()
    assert not (ctx.workspace / ".git" / "hooks" / "pre-commit").exists()


def test_caminho_absoluto_do_workspace_vira_relativo(agents):
    ctx = make_ctx()
    agents.answers["coder"] = lambda prompt: with_files(
        {"path": f"{ctx.workspace}/app/x.py", "content": "x = 1\n"})
    run(ctx)
    assert ctx.run.outputs["coder_output.json"]["files_changed"] == ["app/x.py"]


def test_arquivo_que_encolhe_muito_gera_aviso(agents, github):
    from tests.conftest import pr_info
    github.views = [pr_info(state="CLOSED")]
    long = "".join(f"linha {i}\n" for i in range(100))
    agents.sequence("coder", with_files({"path": "app/g.py", "content": long}),
                    with_files({"path": "app/g.py", "content": "curto\n"}))
    agents.sequence("reviewer", {"complete": False, "gaps": ["x"]}, {"complete": True})
    ctx = run(make_ctx())
    assert any(l.level == LogLevel.WARN and "encolheu de 101 para 2" in l.msg for l in ctx.run.step("s7").logs)


def test_segunda_tentativa_recebe_erros_e_codigo_entregue(agents, monkeypatch):
    import app.processes.docker_ops as docker
    outputs = [(1, "E   AssertionError: esperado 200\n1 failed in 0.1s"), (0, "2 passed in 0.1s")]
    monkeypatch.setattr(docker, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (outputs.pop(0) if len(outputs) > 1 else outputs[0])
                        if cmd[0] == "pytest" else (0, ""))
    agents.sequence("reviewer", {"complete": False, "gaps": ["status errado"]}, {"complete": True})
    ctx = run(make_ctx())
    first, second = agents.prompts("coder")
    assert "AJUSTE OBRIGATÓRIO" not in first
    assert "- status errado" in second and "esperado 200" in second
    assert "### tests/test_auth.py" in second                      # entregue e fora do plano original
    assert ctx.run.status.value == "done"
    assert "versão 1" not in git(ctx_origin(ctx), "show", f"{ctx.branch_name}:app/auth.py")


def test_ajuste_sem_arquivos_testa_de_novo_o_codigo_entregue(agents, monkeypatch):
    """O gap era do comando de teste: o Coder só corrige o comando e a entrega segue."""
    import app.processes.docker_ops as docker
    seen = []

    def container(tag, cmd, mount, timeout=0):
        if cmd[0] != "pytest":
            return 0, ""
        seen.append(cmd)
        return (4, "pytest: error: unrecognized arguments: --cov") if "--cov" in cmd else (0, "2 passed in 0.1s")

    monkeypatch.setattr(docker, "run_in_container", container)
    first = coder_answer("")
    agents.sequence("coder", {**first, "pr_description": "o PR inteiro", "toolchain": {"test": ["pytest", "-q", "--cov"]}},
                    {"files": [], "pr_description": "nada a mudar", "toolchain": {"test": ["pytest", "-q"]}})
    agents.sequence("reviewer", {"complete": False, "gaps": ["nenhum teste rodou"]}, {"complete": True})
    ctx = run(make_ctx())
    assert seen == [["pytest", "-q", "--cov"], ["pytest", "-q"]]
    assert ctx.run.status == RunStatus.DONE
    assert ctx.run.outputs["coder_output.json"]["pr_description"] == "o PR inteiro"
    assert "verify_token" in git(ctx_origin(ctx), "show", f"{ctx.branch_name}:app/auth.py")


def test_ajuste_sem_arquivos_nao_aprova_sozinho(agents):
    """Responder sem arquivos não pula a revisão: se o gap continua, a tarefa não é entregue."""
    agents.sequence("coder", coder_answer(""), with_files())
    agents.sequence("reviewer", {"complete": False, "gaps": ["falta X"]}, {"complete": False, "gaps": ["falta X"]})
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s9"


def test_primeira_entrega_sem_arquivos_continua_sendo_erro(agents):
    agents.sequence("coder", with_files())
    assert run(make_ctx()).failed_step().id == "s7"


def ctx_origin(ctx):
    from app import config
    return config.WORKSPACES_DIR.parent / "origin.git"


# ── acompanhamento ao vivo ──
def test_coder_registra_atividade_escapada(agents):
    agents.activity["coder"] = lambda workspace: [
        Activity("read", f"{workspace}/app/__init__.py"),
        Activity("search", "<script>x</script>", tool="Grep"),
        Activity("text", "Vou conferir o módulo de auth"),
        Activity("generating"),
        Activity("file", "app/auth.py"),
    ]
    ctx = run(make_ctx())
    step = ctx.run.step("s7")
    text = "\n".join(line.msg for line in step.logs)

    assert ctx.run.status == RunStatus.DONE
    assert 'Lendo <span class="file">app/__init__.py</span>' in text
    assert str(ctx.workspace) not in text
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "Agente: Vou conferir o módulo de auth" in text
    assert "Leitura concluída — gerando o código (1 leituras, 1 buscas)" in text
    assert 'Gerado: <span class="file">app/auth.py</span>' in text
    (summary,) = summary_of(step.logs)
    assert summary.level == LogLevel.OK
    for part in ("1 leituras (0 repetidas)", "1 buscas", "300 tokens", "2 arquivo(s) entregue(s)"):
        assert part in summary.msg
    assert "agent_live" not in step.extra
    # Os quatro agentes recebem o callback do acompanhamento ao vivo.
    assert agents.activity_calls == ["analyst", "planner", "coder", "reviewer"]


def test_leituras_repetidas_sao_agrupadas(agents):
    agents.activity["coder"] = [Activity("read", f"app/m{i % 40}.py") for i in range(300)]
    ctx = run(make_ctx())
    logs = ctx.run.step("s7").logs
    assert len(logs) < 80
    # Só as linhas de leitura agrupada ('Lendo contexto: planner_context.md' é do próprio Coder).
    grouped = [line for line in logs if line.msg.startswith('Lendo <span class="file">')]
    assert len(grouped) == 8                                       # 40 arquivos, 5 por linha
    (summary,) = summary_of(logs)
    assert "300 leituras (260 repetidas)" in summary.msg


def test_registros_alem_do_teto_vao_para_o_resumo():
    ctx = make_ctx()

    async def main():
        reporter = ActivityReporter(ctx, "s7", idle_warn_s=0, max_lines=3)
        reporter.start()
        for i in range(10):
            reporter.on_activity(Activity("search", f"termo{i}", tool="Grep"))
        reporter.finish("erro")
        reporter.finish("ok", 1)                                   # idempotente
    asyncio.run(main())

    logs = ctx.run.step("s7").logs
    assert sum(line.msg.startswith("Buscando") for line in logs) == 3
    assert sum("Muitas atividades" in line.msg for line in logs) == 1
    (summary,) = summary_of(logs)
    assert summary.level == LogLevel.ERR
    for part in ("10 buscas", "— tokens", "nenhum arquivo entregue", "7 registros agrupados"):
        assert part in summary.msg


def test_estado_ao_vivo_com_throttling(monkeypatch):
    ctx = make_ctx()
    pushes = []
    emit_step = ctx.emit_step

    def spy(step):
        if step.id == "s7" and "agent_live" in step.extra:
            pushes.append(dict(step.extra["agent_live"]))
        emit_step(step)
    monkeypatch.setattr(ctx, "emit_step", spy)
    now = [1000.0]

    async def main():
        reporter = ActivityReporter(ctx, "s7", idle_warn_s=0, clock=lambda: now[0])
        reporter.start()
        for _ in range(100):
            reporter.on_activity(Activity("event"))
        assert len(pushes) <= 2
        before = len(pushes)
        reporter.on_activity(Activity("generating"))
        assert len(pushes) == before + 1 and pushes[-1]["phase"] == "generating"
        assert ctx.run.step("s7").extra["agent_live"]["phase"] == "generating"
        now[0] += 5
        reporter.on_activity(Activity("event"))
        assert len(pushes) == before + 2 and pushes[-1]["last_activity_at"] == 1005.0
        reporter.finish("ok", 1)
    asyncio.run(main())
    assert "agent_live" not in ctx.run.step("s7").extra


def test_estado_ao_vivo_tem_rotulo_por_agente():
    ctx = make_ctx()
    labels = {}

    async def main():
        coder = ActivityReporter(ctx, "s7", idle_warn_s=0)
        coder.start()
        labels["s7"] = ctx.run.step("s7").extra["agent_live"]["generating_label"]
        coder.finish("ok", 1)

        answer = ActivityReporter(ctx, "s2", idle_warn_s=0, generating=GENERATING_ANSWER, show_files=False)
        answer.start()
        labels["s2"] = ctx.run.step("s2").extra["agent_live"]["generating_label"]
        answer.on_activity(Activity("generating"))
        answer.on_activity(Activity("file", "app/x.py"))
        answer.finish("ok", result=planner_result(3))

        failed = ActivityReporter(ctx, "s4", idle_warn_s=0, generating=GENERATING_ANSWER, show_files=False)
        failed.start()
        failed.finish("erro")
    asyncio.run(main())

    assert labels == {"s7": "gerando o código", "s2": "gerando a resposta"}
    msgs = [line.msg for line in ctx.run.step("s2").logs]
    assert "Leitura concluída — gerando a resposta (0 leituras, 0 buscas)" in msgs
    assert not any(m.startswith("Gerado:") for m in msgs)
    (summary,) = summary_of(ctx.run.step("s2").logs)
    assert summary.level == LogLevel.OK and "3 passo(s)" in summary.msg
    assert "arquivo(s) entregue(s)" not in summary.msg and "nenhum arquivo entregue" not in summary.msg
    (failed_summary,) = summary_of(ctx.run.step("s4").logs)
    assert failed_summary.level == LogLevel.ERR and "sem resultado" in failed_summary.msg
    assert "nenhum arquivo entregue" not in failed_summary.msg


def test_atividade_depois_do_aviso_retoma():
    ctx = make_ctx()
    now = [0.0]

    async def main():
        reporter = ActivityReporter(ctx, "s7", idle_warn_s=10, clock=lambda: now[0])
        reporter.start()
        now[0] = 11
        reporter._check_idle()
        reporter._check_idle()
        assert reporter.idle and ctx.run.step("s7").extra["agent_live"]["idle"] is True
        reporter.on_activity(Activity("event"))
        assert not reporter.idle and ctx.run.step("s7").extra["agent_live"]["idle"] is False
        reporter.finish("ok", 1)
    asyncio.run(main())
    msgs = [line.msg for line in ctx.run.step("s7").logs]
    assert sum("Sem atividade do agente há 11s" in m for m in msgs) == 1
    assert "Atividade retomada" in msgs


def test_aviso_de_inatividade_so_informa(monkeypatch):
    monkeypatch.setattr(app_config.settings, "agent_idle_warn_s", 0.05)
    original = base.run_agent_async
    state = {}

    async def coder_parado(*args, **kwargs):
        if is_coder(args[1]):
            await state["release"].wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(base, "run_agent_async", coder_parado)

    async def main():
        state["release"] = asyncio.Event()
        ctx = make_ctx()
        step = ctx.run.step("s7")
        lifecycle.start(ctx)
        await until(lambda: any("Sem atividade" in line.msg for line in step.logs), "sem aviso")
        assert step.status == StepStatus.RUNNING
        assert step.extra["agent_live"]["idle"] is True
        await asyncio.sleep(0.7)                                   # outra volta do vigia
        warns = [line for line in step.logs if "Sem atividade" in line.msg]
        assert len(warns) == 1 and warns[0].level == LogLevel.WARN
        assert "a execução continua" in warns[0].msg
        assert step.status == StepStatus.RUNNING and not ctx.task.done()
        state["release"].set()
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
        assert "agent_live" not in step.extra
    asyncio.run(main())


def test_interromper_preserva_logs_e_resumo(monkeypatch):
    original = base.run_agent_async
    state = {}

    async def coder_lento(*args, **kwargs):
        if is_coder(args[1]):
            on_activity = kwargs["on_activity"]
            on_activity(Activity("read", "app/__init__.py"))
            on_activity(Activity("search", "verify_token", tool="Grep"))
            await state["never"].wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(base, "run_agent_async", coder_lento)

    async def main():
        state["never"] = asyncio.Event()
        ctx = make_ctx()
        step = ctx.run.step("s7")
        lifecycle.start(ctx)
        await until(lambda: any(line.msg.startswith("Buscando") for line in step.logs))
        assert ctx.request_stop()
        await ctx.task
        return ctx
    ctx = asyncio.run(main())

    step = ctx.run.step("s7")
    assert ctx.failed_step().id == "s7"
    for msgs in ([line.msg for line in step.logs], [log["msg"] for log in saved_logs(ctx)]):
        assert 'Lendo <span class="file">app/__init__.py</span>' in msgs
        assert any(m.startswith("Buscando (Grep)") for m in msgs)
        assert any(m.startswith("Resumo:") and "nenhum arquivo entregue" in m for m in msgs)
    (summary,) = summary_of(step.logs)
    assert summary.level == LogLevel.WARN
    assert any(log["msg"].startswith("Resumo:") and log["level"] == "WARN" for log in saved_logs(ctx))
    assert "agent_live" not in step.extra


def test_relancamento_pelo_reviewer_mantem_logs(agents):
    agents.sequence("reviewer", {"complete": False, "gaps": ["falta validar expiração"]}, {"complete": True})
    ctx = run(make_ctx())
    msgs = [line.msg for line in ctx.run.step("s7").logs]

    assert ctx.run.status == RunStatus.DONE
    assert sum(m.startswith("Agente iniciado") for m in msgs) == 2
    assert sum(m.startswith("Resumo:") for m in msgs) == 2
    assert "──── Nova execução do Coder (#2, tentativa 2) ────" in msgs
    assert msgs.index("──── Nova execução do Coder (#2, tentativa 2) ────") > msgs.index(
        next(m for m in msgs if m.startswith("Resumo:")))
    assert [log["msg"] for log in saved_logs(ctx)] == msgs
    assert ctx.run.step("s7").extra.get("executions") == 2


def test_resumo_e_a_ultima_linha_de_cada_execucao_do_coder(agents):
    agents.sequence("reviewer", {"complete": False, "gaps": ["falta validar expiração"]}, {"complete": True})
    ctx = run(make_ctx())
    msgs = [line.msg for line in ctx.run.step("s7").logs]
    separator = msgs.index("──── Nova execução do Coder (#2, tentativa 2) ────")
    # As conclusões (arquivos entregues, contexto salvo) vêm antes do resumo.
    assert msgs[separator - 1].startswith("Resumo:")
    assert msgs[-1].startswith("Resumo:")
    first_summary = msgs.index(msgs[separator - 1])
    assert msgs.index("2 arquivo(s) entregue(s)") < first_summary
    assert msgs.index('Contexto salvo: <span class="file">coder_context.md</span>') < first_summary
