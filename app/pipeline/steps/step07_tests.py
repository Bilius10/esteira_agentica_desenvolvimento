"""Task-07 · Etapa ⑧ Rodar testes unitários + compilar (Processo — sem LLM).

Detecta o toolchain, executa build + testes e produz ``test_result.json`` (que
alimenta o Reviewer). Falha de teste não interrompe a esteira — o resultado
segue para o Reviewer decidir sobre retry.

Quando algo falha, o objetivo é SEMPRE devolver ao usuário o motivo real
(linhas de erro do runner), nunca uma mensagem genérica ou um resultado
simulado.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from app.config import settings
from app.models import LogLevel, StepStatus, TestResult
from app.pipeline.engine import CONTINUE, RunContext, register
from app.processes import toolchain
from app.processes.runner import offload

# Linhas que indicam a causa real de uma falha (compile/test/contexto).
_ERROR_MARKERS = (
    "[ERROR]",
    "BUILD FAILURE",
    "FAILED",
    "<<< ERROR",
    "<<< FAILURE",
    "AssertionError",
    "Caused by:",
    "Failed to load ApplicationContext",
    "No tests were executed",
    "Exception",
    "Error:",
    "error:",
    "E   ",          # pytest
    "panic:",        # go
)

# Quantas linhas de erro mostrar no log da UI (o raw_output completo vai no JSON).
_MAX_ERR_LINES = 10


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



def _extract_error_lines(output: str) -> list[str]:
    """Seleciona as linhas de erro mais relevantes do output do runner.

    Mantém a ordem, remove duplicatas e limita a ``_MAX_ERR_LINES``. Se nada
    casar com os marcadores, devolve as últimas linhas não vazias (fallback).
    """
    picked: list[str] = []
    seen: set[str] = set()
    for raw in output.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if any(marker in line for marker in _ERROR_MARKERS):
            if stripped not in seen:
                seen.add(stripped)
                picked.append(stripped)

    if picked:
        return picked[-_MAX_ERR_LINES:]

    # Fallback: nenhuma linha marcada — devolve o final do output cru.
    tail = [ln.strip() for ln in output.splitlines() if ln.strip()]
    return tail[-_MAX_ERR_LINES:]


def _parse_test_counts(output: str) -> tuple[int, int]:
    """Extrai (tests_run, tests_failed) do output de qualquer test runner.

    Formatos suportados: Maven/Surefire, pytest, Jest, Go, Mocha, RSpec,
    Cargo (Rust), PHPUnit, dotnet test. Retorna (0, 0) só se nenhum padrão
    reconhecido for encontrado.
    """
    # Maven/Surefire: Tests run: 10, Failures: 2, Errors: 1
    total_run = total_failed = 0
    for m in re.finditer(
        r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+)", output
    ):
        total_run += int(m.group(1))
        total_failed += int(m.group(2)) + int(m.group(3))
    if total_run:
        return total_run, total_failed

    # pytest: "3 failed, 61 passed in 18.62s" ou "61 passed in 5.0s"
    m = re.search(
        r"(?:(\d+) failed)?[,\s]*(?:(\d+) passed)?[,\s]*(?:(\d+) error)?.*in \d",
        output,
    )
    if m and any(m.group(i) for i in (1, 2, 3)):
        failed = int(m.group(1) or 0)
        passed = int(m.group(2) or 0)
        errors = int(m.group(3) or 0)
        return passed + failed + errors, failed + errors

    # Jest: "Tests:  2 failed, 8 passed, 10 total"
    m = re.search(r"Tests:\s+.*?(\d+) total", output)
    if m:
        total = int(m.group(1))
        fm = re.search(r"(\d+) failed", output[m.start():m.end()])
        return total, int(fm.group(1)) if fm else 0

    # Go: "ok" / "FAIL" lines + "--- FAIL:" counts
    go_ok = len(re.findall(r"^ok\s+\S+", output, re.MULTILINE))
    go_fail_pkg = len(re.findall(r"^FAIL\s+\S+", output, re.MULTILINE))
    go_fail_test = len(re.findall(r"^--- FAIL:", output, re.MULTILINE))
    go_pass_test = len(re.findall(r"^--- PASS:", output, re.MULTILINE))
    if go_pass_test or go_fail_test:
        return go_pass_test + go_fail_test, go_fail_test
    if go_ok or go_fail_pkg:
        return go_ok + go_fail_pkg, go_fail_pkg

    # Mocha: "5 passing" + "2 failing"
    mp = re.search(r"(\d+) passing", output)
    mf = re.search(r"(\d+) failing", output)
    if mp:
        p, f = int(mp.group(1)), int(mf.group(1)) if mf else 0
        return p + f, f

    # RSpec: "10 examples, 2 failures"
    m = re.search(r"(\d+) examples?,\s*(\d+) failures?", output)
    if m:
        return int(m.group(1)), int(m.group(2))

    # Cargo (Rust): "test result: ok. 10 passed; 2 failed; 0 ignored"
    m = re.search(r"(\d+) passed;\s*(\d+) failed", output)
    if m:
        p, f = int(m.group(1)), int(m.group(2))
        return p + f, f

    # PHPUnit: "Tests: 10, Assertions: 25, Failures: 2"
    m = re.search(r"Tests:\s*(\d+),\s*Assertions:\s*\d+(?:,\s*Failures:\s*(\d+))?", output)
    if m:
        return int(m.group(1)), int(m.group(2) or 0)

    # dotnet: "Passed!  - Failed: 2, Passed: 8, Skipped: 0, Total: 10"
    m = re.search(r"Total:\s*(\d+)", output)
    if m:
        total = int(m.group(1))
        fm = re.search(r"Failed:\s*(\d+)", output)
        return total, int(fm.group(1)) if fm else 0

    return 0, 0


async def _run_cmd(ctx: RunContext, cmd: list[str], timeout: int = 600) -> tuple[int, str]:
    """Roda comando no Docker (se disponível) ou direto no host."""
    docker_tag = getattr(ctx, "docker_build_tag", None)
    if docker_tag and ctx.workspace:
        from app.processes import docker_ops
        return await offload(docker_ops.run_in_container, docker_tag, cmd,
                             cwd="/workspace", mount=ctx.workspace, timeout=timeout)
    from app.processes import git_ops
    return await offload(git_ops.run_cmd, cmd, cwd=ctx.workspace, timeout=timeout)


async def _real_tests(ctx: RunContext) -> TestResult:
    repo = ctx.workspace
    coder = ctx.run.outputs.get("coder_output.json")
    tc = toolchain.resolve(coder, repo)
    if not tc or not tc.get("test"):
        # Sem toolchain de teste resolvível: não dá para rodar nada de verdade.
        # NÃO simulamos sucesso — isso mascararia a realidade. Reportamos falha
        # explícita para o usuário/Reviewer decidirem.
        return TestResult(
            task_id=ctx.run.task_id, status="build_error", build_ok=False,
            errors=["Toolchain de testes não detectada — nenhum comando de teste "
                    "para executar (ver detecção em app/processes/toolchain.py)."],
            raw_output="", toolchain=(tc or {}).get("name", "desconhecida"),
        )

    name = tc.get("name", "desconhecida")
    docker_tag = getattr(ctx, "docker_build_tag", None)
    if docker_tag:
        ctx.log("s8", LogLevel.INFO, f"Executando no container Docker: {docker_tag}")

    build_cmd = tc.get("build")
    if build_cmd:
        ctx.log("s8", LogLevel.INFO, f"$ {' '.join(build_cmd)}")
        bcode, bout = await _run_cmd(ctx, build_cmd, timeout=600)
        if bcode != 0:
            return TestResult(
                task_id=ctx.run.task_id, status="build_error", build_ok=False,
                errors=_extract_error_lines(bout), raw_output=bout[-4000:], toolchain=name,
            )
        ctx.log("s8", LogLevel.OK, "Build OK")

    ctx.log("s8", LogLevel.INFO, f"$ {' '.join(tc['test'])}")
    tcode, tout = await _run_cmd(ctx, tc["test"], timeout=900)
    cov = toolchain.parse_coverage(tout)

    if tcode != 0:
        t_run, t_failed = _parse_test_counts(tout)
        return TestResult(
            task_id=ctx.run.task_id, status="fail", build_ok=True,
            coverage=cov, tests_run=t_run, tests_passed=max(t_run - t_failed, 0),
            tests_failed=t_failed, errors=_extract_error_lines(tout),
            raw_output=tout[-4000:], toolchain=name,
        )

    t_run, t_failed = _parse_test_counts(tout)
    return TestResult(
        task_id=ctx.run.task_id, status="pass", build_ok=True,
        coverage=cov, tests_run=t_run, tests_passed=t_run, tests_failed=t_failed,
        errors=[], raw_output=tout[-4000:], toolchain=name,
    )


def _log_failure(ctx: RunContext, result: TestResult) -> None:
    """Emite no log da UI o motivo real da falha, linha a linha."""
    if result.status == "build_error":
        headline = "Build falhou"
    elif result.tests_failed > 0:
        total = f" de {result.tests_run}" if result.tests_run else ""
        headline = f"{result.tests_failed}{total} teste(s) falharam"
    elif result.tests_run == 0:
        # Exit code != 0 mas nenhum teste chegou a rodar: erro ao iniciar a
        # suíte (ex.: contexto Spring não sobe, dependência externa indisponível).
        headline = "Nenhum teste concluiu — erro ao iniciar a suíte (detalhes abaixo)"
    else:
        headline = "Testes falharam"
    ctx.log("s8", LogLevel.ERR, headline)

    if result.errors:
        for line in result.errors[:_MAX_ERR_LINES]:
            ctx.log("s8", LogLevel.ERR, line)
    else:
        ctx.log("s8", LogLevel.WARN,
                "Sem detalhes capturados do runner — ver raw_output em test_result.json")


@register("s8")
async def rodar_testes(ctx: RunContext) -> Optional[str]:
    ctx.set_status("s8", StepStatus.RUNNING)

    if not ctx.workspace:
        ctx.log("s8", LogLevel.ERR, "Workspace não disponível — testes não podem rodar")
        ctx.set_status("s8", StepStatus.ERROR)
        result = TestResult(
            task_id=ctx.run.task_id, status="fail", build_ok=False,
            errors=["Workspace não disponível"], raw_output="",
        )
        ctx.save_output("test_result.json", json.loads(result.model_dump_json()))
        return CONTINUE

    ctx.log("s8", LogLevel.INFO, "Detectando toolchain...")
    result = await _real_tests(ctx)

    if result.status == "pass":
        ctx.log("s8", LogLevel.OK, f"{result.tests_passed} testes passaram, {result.tests_failed} falharam")
        ctx.log("s8", LogLevel.OK, f"Cobertura: {result.coverage}% (lines)")
        ctx.set_status("s8", StepStatus.DONE)
    else:
        _log_failure(ctx, result)
        ctx.set_extra("s8", {"fail_badge": True})
        ctx.set_status("s8", StepStatus.ERROR)  # não interrompe — segue para o Reviewer

    ctx.save_output("test_result.json", json.loads(result.model_dump_json()))
    # espelha em coder_output.test_result
    coder = ctx.run.outputs.get("coder_output.json")
    if coder:
        coder["test_result"] = result.status
        ctx.save_output("coder_output.json", coder)
    return CONTINUE
