"""Task-10 (commit, push e PR), com push de verdade em um remoto local."""
import asyncio

import app.processes.git_ops as git_ops
import app.processes.github as github_mod
from app.models import RunStatus
from app.pipeline import lifecycle
from app.pipeline.engine import PipelineEngine
from tests.conftest import PR_URL, git, make_ctx, pr_info


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def retry(ctx):
    async def main():
        lifecycle.retry(ctx)
        await ctx.task
    asyncio.run(main())


def test_pr_result_contract(origin):
    ctx = run(make_ctx())
    pr = ctx.run.outputs["pr_result.json"]
    assert (pr["pr_url"], pr["pr_number"], pr["branch_name"]) == (PR_URL, 42, ctx.branch_name)
    assert pr["commit_sha"] == git(origin, "rev-parse", ctx.branch_name)


def test_artefatos_dos_testes_nao_vao_para_o_pr(origin, monkeypatch):
    import app.processes.docker_ops as docker

    def cria_lixo(tag, cmd, mount, timeout=0):
        (mount / ".coverage").write_text("x")
        (mount / "target").mkdir(exist_ok=True)
        (mount / "target" / "a.class").write_text("x")
        return 0, "2 passed in 0.1s"
    monkeypatch.setattr(docker, "run_in_container", cria_lixo)
    ctx = run(make_ctx())
    sent = git(origin, "diff", "--name-only", f"main...{ctx.branch_name}").splitlines()
    assert sent == ["app/auth.py", "tests/test_auth.py"]


def test_retry_depois_de_falha_no_push_envia_o_commit(origin, monkeypatch, agents):
    real_push = git_ops.push
    monkeypatch.setattr(git_ops, "push", lambda repo, branch: (False, "permission denied"))
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s11"
    monkeypatch.setattr(git_ops, "push", real_push)
    retry(ctx)
    assert ctx.run.status == RunStatus.DONE
    assert "verify_token" in git(origin, "show", f"{ctx.branch_name}:app/auth.py")
    assert agents.names().count("coder") == 1


def test_push_que_falha_no_ajuste_do_pr_nao_vira_concluida(origin, monkeypatch, github):
    comment = {"id": "1", "body": "troque o nome"}
    github.views = [pr_info(), pr_info(comments=[comment]), pr_info("APPROVED", comments=[comment])]
    real_push, calls = git_ops.push, []

    def segunda_falha(repo, branch):
        calls.append(branch)
        return (False, "permission denied") if len(calls) == 2 else real_push(repo, branch)
    monkeypatch.setattr(git_ops, "push", segunda_falha)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s11"
    retry(ctx)
    assert ctx.run.status == RunStatus.DONE
    assert "versão 2" in git(origin, "show", f"{ctx.branch_name}:app/auth.py")


def test_sem_alteracao_nao_abre_pr(agents, github):
    agents.sequence("coder", {"files": [{"path": "requirements.txt", "content": "fastapi\npyjwt\n"}]})
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s11" and github.created == []


def test_pr_criado_com_resposta_perdida_e_reaproveitado(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (
        1, f'a pull request for branch "x" into branch "main" already exists:\n{PR_URL}\n'))
    assert github_mod.create_pr(None, "t", "b", "main", "x") == (True, PR_URL)


def test_checks_distingue_sem_ci_de_falha_na_consulta(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (1, "no checks reported on the 'x' branch"))
    assert github_mod.checks_status(None, 1) == []
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (1, "could not resolve host"))
    assert github_mod.checks_status(None, 1) is None
