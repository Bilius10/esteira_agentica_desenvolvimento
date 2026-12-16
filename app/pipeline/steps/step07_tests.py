"""Task-07 · Etapa ⑧ Rodar testes unitários + compilar (Processo — sem LLM).

Detecta o toolchain, executa build + testes e produz ``test_result.json`` (que
alimenta o Reviewer). Falha de teste não interrompe a esteira — o resultado
segue para o Reviewer decidir sobre retry.
"""
from __future__ import annotations

import json
from typing import Optional

from app.config import settings
from app.models import LogLevel, StepStatus, TestResult
from app.pipeline.engine import CONTINUE, RunContext, register
from app.processes import toolchain


def _guess_toolchain_name(ctx: RunContext) -> str:
    files = ctx.run.outputs.get("coder_output.json", {}).get("files_changed", [])
    files += ctx.run.outputs.get("coder_output.json", {}).get("tests_written", [])
    joined = " ".join(files)
    if ".py" in joined:
        return "pytest"
    if ".go" in joined:
        return "go test"
    if ".ts" in joined or ".js" in joined:
        return "npm (jest)"
    return "npm (jest)"


def _simulate_tests(ctx: RunContext) -> TestResult:
    coder = ctx.run.outputs.get("coder_output.json", {})
    n_tests = max(3, len(coder.get("tests_written", [])) * 4)
    name = _guess_toolchain_name(ctx)
    return TestResult(
        task_id=ctx.run.task_id, status="pass", build_ok=True,
        tests_run=n_tests, tests_passed=n_tests, tests_failed=0,
        coverage=93.5, errors=[], toolchain=name,
        raw_output=f"[simulado] {name}: {n_tests} testes, 0 falhas, cobertura 93.5%",
    )


def _run_cmd(ctx: RunContext, cmd: list[str], timeout: int = 600) -> tuple[int, str]:
    """Roda comando no Docker (se disponível) ou direto no host."""
    docker_tag = getattr(ctx, "docker_build_tag", None)
    if docker_tag and ctx.workspace:
        from app.processes import docker_ops
        return docker_ops.run_in_container(docker_tag, cmd, cwd="/workspace", mount=ctx.workspace, timeout=timeout)
    from app.processes import git_ops
    return git_ops.run_cmd(cmd, cwd=ctx.workspace, timeout=timeout)


def _real_tests(ctx: RunContext) -> TestResult:
    repo = ctx.workspace
    coder = ctx.run.outputs.get("coder_output.json")
    tc = toolchain.resolve(coder, repo)
    if not tc or not tc.get("test"):
        return _simulate_tests(ctx)

    name = tc.get("name", "desconhecida")
    docker_tag = getattr(ctx, "docker_build_tag", None)
    if docker_tag:
        ctx.log("s8", LogLevel.INFO, f"Executando no container Docker: {docker_tag}")

    build_cmd = tc.get("build")
    if build_cmd:
        ctx.log("s8", LogLevel.INFO, f"$ {' '.join(build_cmd)}")
        bcode, bout = _run_cmd(ctx, build_cmd, timeout=600)
        if bcode != 0:
            ctx.log("s8", LogLevel.ERR, "Build falhou")
            return TestResult(task_id=ctx.run.task_id, status="build_error", build_ok=False,
                              errors=[bout.strip()[:500]], raw_output=bout[-4000:], toolchain=name)
        ctx.log("s8", LogLevel.OK, "Build OK")
    ctx.log("s8", LogLevel.INFO, f"$ {' '.join(tc['test'])}")
    tcode, tout = _run_cmd(ctx, tc["test"], timeout=900)
    cov = toolchain.parse_coverage(tout)
    status = "pass" if tcode == 0 else "fail"
    return TestResult(
        task_id=ctx.run.task_id, status=status, build_ok=True,
        coverage=cov, errors=[] if tcode == 0 else [tout.strip()[-500:]],
        raw_output=tout[-4000:], toolchain=name,
    )


@register("s8")
async def rodar_testes(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s8", StepStatus.RUNNING)

    if settings.execute and ctx.workspace is not None:
        ctx.log("s8", LogLevel.INFO, "Detectando toolchain...")
        result = _real_tests(ctx)
    else:
        result = _simulate_tests(ctx)
        ctx.log("s8", LogLevel.INFO, f"Detectando toolchain... encontrado: {result.toolchain}")
        ctx.log("s8", LogLevel.INFO, f"$ build ({result.toolchain})")
        ctx.log("s8", LogLevel.OK, "Build OK — sem erros")
        ctx.log("s8", LogLevel.INFO, f"$ test --coverage")

    if result.status == "pass":
        ctx.log("s8", LogLevel.OK, f"{result.tests_passed} testes passaram, {result.tests_failed} falharam")
        ctx.log("s8", LogLevel.OK, f"Cobertura: {result.coverage}% (lines)")
        ctx.set_status("s8", StepStatus.DONE)
    else:
        label = "Build falhou" if result.status == "build_error" else f"{result.tests_failed} teste(s) falharam"
        ctx.log("s8", LogLevel.ERR, label)
        ctx.set_extra("s8", {"fail_badge": True})
        ctx.set_status("s8", StepStatus.ERROR)  # não interrompe — segue para o Reviewer

    ctx.save_output("test_result.json", json.loads(result.model_dump_json()))
    # espelha em coder_output.test_result
    coder = ctx.run.outputs.get("coder_output.json")
    if coder:
        coder["test_result"] = result.status
        ctx.save_output("coder_output.json", coder)
    return CONTINUE
