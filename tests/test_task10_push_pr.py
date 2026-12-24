"""Task-10 (commit, push e PR), com push de verdade em um remoto local."""
import asyncio

import pytest

import app.processes.git_ops as git_ops
import app.processes.github as github_mod
from app.models import LogLevel, RunStatus
from app.pipeline import lifecycle
from app.pipeline.engine import PipelineEngine
from app.pipeline.steps import step10_push_pr as step10
from tests.conftest import PR_URL, coder_answer, git, make_ctx, pr_info

ISSUE = {"number": 7, "url": "https://github.com/acme/api/issues/7"}
ORIGINAL_BODY = "## Autenticação JWT\n\nImplementação completa."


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


# ── PR ligado à issue de origem ──
def test_pr_de_issue_na_branch_padrao_ganha_closes(github):
    ctx = run(make_ctx(issue=ISSUE))
    assert github.bodies[-1] == f"{ORIGINAL_BODY}\n\nCloses #7"
    assert github.default_branch_calls == 1
    logs = [line.msg for line in ctx.run.step("s11").logs]
    assert any("Closes #7" in msg and "é a branch padrão" in msg for msg in logs)


def test_pr_de_issue_fora_da_branch_padrao_ganha_refs(github):
    github.default_branch = "develop"
    ctx = run(make_ctx(issue=ISSUE, base_branch="main"))
    body = github.bodies[-1]
    assert body.endswith("Refs #7") and "Closes" not in body
    logs = [line.msg for line in ctx.run.step("s11").logs]
    assert any("não é a branch padrão develop" in msg for msg in logs)


def test_branch_padrao_desconhecida_vira_refs_com_aviso(github):
    github.default_branch = None
    ctx = run(make_ctx(issue=ISSUE))
    assert github.bodies[-1].endswith("Refs #7")
    assert ctx.run.status == RunStatus.DONE
    warns = [line.msg for line in ctx.run.step("s11").logs if line.level == LogLevel.WARN]
    assert any("branch padrão" in msg and "Refs #7" in msg for msg in warns)


def test_corpo_que_ja_cita_a_issue_nao_muda(agents, github):
    def coder_com_fixes(prompt):
        answer = coder_answer(prompt)
        answer["pr_description"] += "\n\nFixes #7"
        return answer
    agents.answers["coder"] = coder_com_fixes
    ctx = run(make_ctx(issue=ISSUE))
    assert github.bodies[-1] == f"{ORIGINAL_BODY}\n\nFixes #7"
    assert "Closes #7" not in github.bodies[-1]
    assert github.default_branch_calls == 0
    assert any("já cita a issue #7" in line.msg for line in ctx.run.step("s11").logs)


def test_tarefa_manual_nao_mexe_no_corpo_nem_consulta_o_gh(github):
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert github.bodies[-1] == ORIGINAL_BODY
    assert github.default_branch_calls == 0


@pytest.mark.parametrize("body, expected", [
    ("closes #7", True),
    ("Refs #7", True),
    ("Ref #7", True),
    ("Fixes: #7", True),
    ("resolved #7", True),
    ("Corpo\n\nCLOSES #7.", True),
    ("Closes #70", False),
    ("Closes #12", False),
    ("veja #7", False),
    ("", False),
])
def test_has_issue_reference(body, expected):
    assert step10.has_issue_reference(body, 7) is expected


def test_issue_reference_body():
    assert step10.issue_reference_body("Corpo  \n", 7, True) == "Corpo\n\nCloses #7"
    assert step10.issue_reference_body("Corpo", 7, False) == "Corpo\n\nRefs #7"
    assert step10.issue_reference_body("Fixes #7", 7, True) == "Fixes #7"
    assert step10.issue_reference_body("Closes #12", 1, True) == "Closes #12\n\nCloses #1"


def test_default_branch_le_a_saida_do_gh(monkeypatch):
    monkeypatch.undo()
    calls = []

    def gh_ok(repo, *args):
        calls.append(args)
        return 0, "main\n"
    monkeypatch.setattr(github_mod, "_gh", gh_ok)
    assert github_mod.default_branch(None) == "main"
    assert calls[-1] == ("repo", "view", "--json", "defaultBranchRef",
                         "--jq", ".defaultBranchRef.name")
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (1, "HTTP 404"))
    assert github_mod.default_branch(None) is None
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (0, "  \n"))
    assert github_mod.default_branch(None) is None
