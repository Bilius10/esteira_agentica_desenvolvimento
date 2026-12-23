"""Task-05 (clone e feature branch)."""
import asyncio

import app.config as app_config
import app.processes.docker_ops as docker_ops
import app.processes.git_ops as git_ops
from app.models import StepStatus
from app.pipeline import lifecycle
from app.pipeline.engine import PipelineEngine
from app.pipeline.steps.step05b_docker import IMAGE_HASH, ensure_image
from tests.conftest import analyst_answer, git, make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def test_normalize_repo_url(monkeypatch):
    monkeypatch.undo()
    assert git_ops.normalize_repo_url("github.com/a/b") == "https://github.com/a/b"
    assert git_ops.normalize_repo_url("https://github.com/a/b") == "https://github.com/a/b"
    assert git_ops.normalize_repo_url("git@github.com:a/b.git") == "git@github.com:a/b.git"


def test_tarefas_de_mesmo_titulo_nao_disputam_a_branch(origin):
    a, b = run(make_ctx("Busca de médicos")), run(make_ctx("Busca de médicos"))
    assert a.run.step("s6").status == b.run.step("s6").status == StepStatus.DONE
    assert a.branch_name == f"feat/busca-de-medicos-{a.run.task_id[:6]}"
    branches = git(origin, "branch", "--format=%(refname:short)").splitlines()
    assert {a.branch_name, b.branch_name} <= set(branches)


def test_clone_que_falhou_pode_ser_refeito(origin):
    away = origin.with_suffix(".fora")
    origin.rename(away)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s6" and ctx.workspace is None
    away.rename(origin)

    async def main():
        lifecycle.retry(ctx)
        await ctx.task
    asyncio.run(main())
    assert ctx.run.status.value == "done"


# ── anexos no workspace ──
def test_anexos_vao_ao_workspace_mas_nunca_ao_commit(agents, origin):
    ctx = make_ctx()
    lifecycle.add_attachments(ctx, [("notas.md", b"# contexto")])
    workspace = app_config.WORKSPACES_DIR / ctx.run.task_id
    seen = {}

    def analyst(prompt):
        seen["file"] = (workspace / ".esteira" / "attachments" / "notas.md").is_file()
        seen["status"] = git(workspace, "status", "--porcelain")
        seen["exclude"] = (workspace / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        return analyst_answer(prompt)

    agents.sequence("analyst", analyst)
    run(ctx)

    assert ctx.run.status.value == "done"
    assert seen["file"] is True
    assert ".esteira" not in seen["status"]
    assert "/.esteira/" in seen["exclude"].splitlines()
    tracked = git(origin, "ls-tree", "-r", "--name-only", ctx.branch_name).splitlines()
    assert tracked and not any(path.startswith(".esteira") for path in tracked)
    s6_logs = " ".join(line.msg for line in ctx.run.step("s6").logs)
    assert "1 anexo(s)" in s6_logs


def test_anexos_voltam_ao_workspace_depois_do_reclone(agents, origin):
    away = origin.with_suffix(".fora")
    origin.rename(away)
    ctx = make_ctx()
    lifecycle.add_attachments(ctx, [("notas.md", b"# contexto")])
    run(ctx)
    assert ctx.failed_step().id == "s6"
    away.rename(origin)

    workspace = app_config.WORKSPACES_DIR / ctx.run.task_id
    seen = []

    def analyst(prompt):
        seen.append((workspace / ".esteira" / "attachments" / "notas.md").read_bytes())
        return analyst_answer(prompt)

    agents.sequence("analyst", analyst)

    async def main():
        lifecycle.retry(ctx)
        await ctx.task
    asyncio.run(main())

    assert ctx.run.status.value == "done"
    assert seen == [b"# contexto"]


def test_pasta_de_servico_sai_antes_do_docker_build(monkeypatch, tmp_path):
    ctx = make_ctx()
    workspace = tmp_path / "ws"
    (workspace / ".esteira" / "attachments").mkdir(parents=True)
    (workspace / ".esteira" / "attachments" / "notas.md").write_text("x")
    (workspace / "Dockerfile").write_text("FROM python:3.12\n")
    ctx.workspace = workspace
    ctx.run.outputs[IMAGE_HASH] = "hash-antigo"
    builds = []

    def build(repo, tag, target=None):
        builds.append((repo / ".esteira").exists())
        return True, "built"

    monkeypatch.setattr(docker_ops, "build", build)
    ok, _ = asyncio.run(ensure_image(ctx, "s6b"))
    assert ok is True
    assert builds == [False]
