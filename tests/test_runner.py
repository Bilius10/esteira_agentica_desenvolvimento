"""Comandos externos não travam o servidor e param junto com a run."""
import asyncio
import time

import pytest

import app.processes.docker_ops as docker_ops_mod
import app.processes.git_ops as git_ops_mod
from app.models import RunStatus, StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run
from app.processes import runner
from app.processes.runner import offload, run_cmd


def _ctx():
    ti = TaskInput(**TaskInputRequest(
        title="Tarefa", description="Descrição.", repo_url="https://github.com/acme/api",
    ).model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_run_cmd_retorna_codigo_e_saida():
    assert run_cmd(["sh", "-c", "echo a; echo b >&2; exit 3"]) == (3, "a\nb\n")
    assert run_cmd(["comando-que-nao-existe"])[0] == 127


def test_timeout_encerra_os_filhos_do_comando(tmp_path):
    marker = tmp_path / "vivo"
    code, out = run_cmd(["sh", "-c", f"(sleep 1.5; touch {marker}) & wait"], timeout=1)
    assert code == 124 and "timeout" in out
    time.sleep(1)
    assert not marker.exists()


def test_event_loop_responde_durante_o_comando():
    async def main():
        ticks = 0
        task = asyncio.create_task(offload(run_cmd, ["sleep", "0.5"]))
        while not task.done():
            await asyncio.sleep(0.01)
            ticks += 1
        assert (await task)[0] == 0
        assert ticks > 10
    asyncio.run(main())


@pytest.mark.parametrize("script", ["sleep 30", "trap '' TERM; sleep 30 & wait; sleep 30"])
def test_cancelar_encerra_o_comando_e_nao_inicia_o_proximo(monkeypatch, tmp_path, script):
    monkeypatch.setattr(runner, "STOP_GRACE_S", 0.3)
    marker = tmp_path / "segundo"

    def dois_comandos():
        run_cmd(["sh", "-c", script])
        run_cmd(["touch", str(marker)])

    async def main():
        task = asyncio.create_task(offload(dois_comandos))
        await asyncio.sleep(0.2)
        start = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - start < 5
    asyncio.run(main())
    assert not marker.exists()


def test_clone_lento_mostra_a_raia_ambiente_e_pode_ser_parado(monkeypatch):
    monkeypatch.setattr(git_ops_mod, "clone",
                        lambda url, dest, branch=None: (run_cmd(["sleep", "30"])[0] == 0, "x"))

    async def main():
        ctx = _ctx()
        ctx.task = asyncio.create_task(PipelineEngine().run(ctx))
        for _ in range(300):
            if ctx.run.phase == "ambiente":
                break
            await asyncio.sleep(0.01)
        assert ctx.run.phase == "ambiente"
        assert ctx.run.step("s6").status == StepStatus.RUNNING

        start = time.monotonic()
        ctx.request_stop()
        await asyncio.wait([ctx.task])
        assert time.monotonic() - start < 4
        assert ctx.run.status == RunStatus.ERROR
        assert ctx.run.step("s6").status == StepStatus.ERROR
    asyncio.run(main())


def test_duas_runs_avancam_ao_mesmo_tempo(monkeypatch):
    monkeypatch.setattr(docker_ops_mod, "build",
                        lambda ws, tag, target=None: (run_cmd(["sleep", "0.5"])[0] == 0, "built"))

    async def main():
        ctxs = [_ctx(), _ctx()]
        await asyncio.gather(*(PipelineEngine().run(c) for c in ctxs))
        assert all(c.run.status == RunStatus.DONE for c in ctxs)
        a, b = (c.run.step("s6b") for c in ctxs)
        assert a.started_at < b.ended_at and b.started_at < a.ended_at
    asyncio.run(main())
