"""Task-08 (Reviewer): completude, retry, escalada e falha do próprio agente."""
import asyncio

import pytest

import app.processes.docker_ops as docker_ops
from app.models import RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx

GAP = {"complete": False, "gaps": ["falta validar o iat"]}
OK = {"complete": True, "gaps": []}


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def retry(ctx):
    async def main():
        step = lifecycle.retry(ctx)
        await ctx.task
        return step
    return asyncio.run(main())


def pytest_returns(monkeypatch, code, output):
    monkeypatch.setattr(docker_ops, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (code, output) if cmd[0] == "pytest" else (0, ""))


def test_reviewer_complete_happy_path():
    ctx = run(make_ctx())
    rev = ctx.run.outputs["review_output.json"]
    assert ctx.run.step("s9").status == StepStatus.DONE
    assert rev["complete"] is True and rev["verified_files"]


def test_reviewer_retry_then_complete(agents):
    agents.sequence("reviewer", GAP, OK)
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert ctx.run.outputs["coder_output.json"]["attempt"] == 2
    assert GAP["gaps"][0] in agents.prompts("coder")[1]


def test_retry_depois_da_escalada_volta_ao_coder_com_os_gaps(agents):
    agents.sequence("reviewer", GAP)
    ctx = run(make_ctx(retry_max=2))
    assert ctx.run.status == RunStatus.ERROR and agents.names().count("coder") == 2
    assert ctx.run.step("s9").extra["escalation"]["gaps"] == GAP["gaps"]

    agents.sequence("reviewer", GAP, OK)                      # nova série de tentativas
    retry(ctx)
    assert ctx.run.status == RunStatus.DONE
    assert agents.names().count("coder") == 4
    assert GAP["gaps"][0] in agents.prompts("coder")[2]


@pytest.mark.parametrize("answer", [RuntimeError("CLI caiu"), "tudo certo!", {"gaps": []},
                                    {"complete": False, "gaps": []}])
def test_sem_revisao_nao_ha_aprovacao(agents, github, answer):
    agents.sequence("reviewer", answer)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s9" and not ctx.run.step("s9").extra
    assert github.created == []

    agents.sequence("reviewer", OK)
    assert retry(ctx) == "s9"                                 # refaz só a revisão
    assert ctx.run.status == RunStatus.DONE and agents.names().count("coder") == 1


def test_testes_vermelhos_viram_gap_mesmo_se_o_reviewer_aprovar(agents, monkeypatch):
    pytest_returns(monkeypatch, 1, "E   AssertionError: 401 != 200\n1 failed in 0.1s")
    ctx = run(make_ctx(retry_max=1))
    assert "401 != 200" in ctx.run.step("s9").extra["escalation"]["gaps"][0]


def test_erro_de_compilacao_usa_todas_as_tentativas(agents, monkeypatch):
    pytest_returns(monkeypatch, 2, "SyntaxError: invalid syntax")
    run(make_ctx(retry_max=3))
    assert agents.names().count("coder") == 3


def test_comando_de_teste_inexistente_escala_na_segunda(agents, monkeypatch):
    pytest_returns(monkeypatch, 127, "exec: pytest: executable file not found in $PATH")
    ctx = run(make_ctx(retry_max=5))
    assert agents.names().count("coder") == 2
    assert ctx.run.step("s9").extra["escalation"]
