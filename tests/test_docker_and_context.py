"""Imagem Docker da run e arquivos de contexto .md."""
import asyncio

import app.config as app_config
import app.processes.docker_ops as docker_ops
from app.models import RunStatus, StepStatus
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def test_contextos_dos_agentes_sao_gerados():
    ctx = run(make_ctx())
    assert ctx.run.step("s6b").status == StepStatus.DONE
    for name, title in (("analyst", "# Análise da Tarefa"), ("planner", "# Plano de Implementação"),
                        ("coder", "# Resultado da Implementação")):
        assert title in ctx.read_context(f"{name}_context.md")


def test_concluida_apaga_o_workspace_e_mantem_os_artefatos():
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert not (app_config.WORKSPACES_DIR / ctx.run.task_id).exists()
    assert (app_config.RUNS_DIR / ctx.run.task_id / "plan_output.json").exists()


def test_sem_dockerfile_para_com_erro(monkeypatch):
    monkeypatch.setattr(docker_ops, "has_dockerfile", lambda repo: False)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s6b"
    assert "Dockerfile não encontrado" in ctx.run.step("s6b").logs[-1].msg


def test_stage_build_e_usado_quando_existe(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM jdk AS build\nRUN x\nFROM jre\nCOPY --from=build /a /b\n")
    assert docker_ops.has_build_stage(tmp_path)
    (tmp_path / "Dockerfile").write_text("FROM python AS builder\n# as build\nFROM python\n")
    assert not docker_ops.has_build_stage(tmp_path)


def test_hash_muda_so_com_o_que_afeta_a_imagem(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM python\n")
    (tmp_path / "api").mkdir()
    before = docker_ops.sources_hash(tmp_path)
    (tmp_path / "app.py").write_text("x = 1\n")
    assert docker_ops.sources_hash(tmp_path) == before
    (tmp_path / "api" / "requirements.txt").write_text("redis\n")
    assert docker_ops.sources_hash(tmp_path) != before
