"""Task-06 (Coder): contrato, gravação segura e diff."""
import asyncio

import pytest

from app.models import LogLevel, StepStatus
from app.pipeline.engine import PipelineEngine
from tests.conftest import coder_answer, git, make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def with_files(*files):
    return {**coder_answer(""), "files": list(files)}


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


def ctx_origin(ctx):
    from app import config
    return config.WORKSPACES_DIR.parent / "origin.git"
