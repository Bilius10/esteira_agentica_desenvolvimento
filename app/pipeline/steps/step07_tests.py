"""Task-07 · Etapa ⑧ Rodar testes unitários + compilar (Processo — sem LLM).

Dentro da imagem Docker do projeto, executa build + testes e produz ``test_result.json`` (que
alimenta o Reviewer). Falha de teste não interrompe a esteira — o resultado
segue para o Reviewer decidir sobre retry.

Quando algo falha, o objetivo é SEMPRE devolver ao usuário o motivo real
(linhas de erro do runner), nunca uma mensagem genérica.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from app.models import LogLevel, StepStatus, TestResult
from app.pipeline.engine import CONTINUE, STOP, RunContext, register
from app.pipeline.steps.step05b_docker import ensure_image
from app.processes import docker_ops, toolchain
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

    Formatos suportados: Maven/Surefire, pytest, Jest, Vitest, Go, Mocha, RSpec,
    Cargo (Rust), PHPUnit, dotnet test. Retorna (0, 0) só se nenhum padrão
    reconhecido for encontrado.
    """
    # Maven/Surefire: uma linha por classe ("... Time elapsed") e uma de total por módulo.
    lines = re.findall(
        r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+)(.*)", output)
    totals = [m for m in lines if "Time elapsed" not in m[3] and "<<<" not in m[3]] or lines
    if totals:
        return (sum(int(m[0]) for m in totals), sum(int(m[1]) + int(m[2]) for m in totals))

    # pytest, com ou sem -q: "=== 3 failed, 61 passed, 2 warnings in 18.62s ==="
    found = re.findall(r"^[=\s]*((?:\d+ [a-z]+(?:, )?)+) in [\d.]+s", output, re.MULTILINE)
    if found:
        count = {word.rstrip("s"): int(n) for n, word in re.findall(r"(\d+) ([a-z]+)", found[-1])}
        bad = count.get("failed", 0) + count.get("error", 0)
        if bad or count.get("passed"):
            return count.get("passed", 0) + bad, bad

    # Jest: "Tests:  2 failed, 8 passed, 10 total"
    m = re.search(r"Tests:\s+.*?(\d+) total", output)
    if m:
        total = int(m.group(1))
        fm = re.search(r"(\d+) failed", output[m.start():m.end()])
        return total, int(fm.group(1)) if fm else 0

    # Vitest: "Tests  2 failed | 8 passed (10)"
    m = re.search(r"^\s*Tests\s+(?:(\d+) failed)?(?: \| )?(?:(\d+) passed)?", output, re.MULTILINE)
    if m and (m.group(1) or m.group(2)):
        f, p = int(m.group(1) or 0), int(m.group(2) or 0)
        return p + f, f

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
    # Uma linha por binário de teste (unidade, integração, doc): vale a soma.
    found = re.findall(r"(\d+) passed;\s*(\d+) failed", output)
    if found:
        f = sum(int(failed) for _, failed in found)
        return sum(int(passed) for passed, _ in found) + f, f

    # PHPUnit: "OK (10 tests, 25 assertions)" ou "Tests: 10, Assertions: 25, Errors: 1, Failures: 2"
    m = re.search(r"OK \((\d+) tests?, \d+ assertions?\)", output)
    if m:
        return int(m.group(1)), 0
    m = re.search(r"Tests:\s*(\d+),\s*Assertions:\s*\d+(.*)", output)
    if m:
        return int(m.group(1)), sum(
            int(n) for n in re.findall(r"(?:Errors|Failures):\s*(\d+)", m.group(2)))

    # dotnet: "Passed!  - Failed: 2, Passed: 8, Skipped: 0, Total: 10"
    m = re.search(r"Total:\s*(\d+)", output)
    if m:
        total = int(m.group(1))
        fm = re.search(r"Failed:\s*(\d+)", output)
        return total, int(fm.group(1)) if fm else 0

    return 0, 0


async def _run_cmd(ctx: RunContext, cmd: list[str], timeout: int) -> tuple[int, str]:
    """Roda um comando escolhido pelo Coder, sempre dentro da imagem do projeto."""
    return await offload(docker_ops.run_in_container, docker_ops.image_tag(ctx.run.task_id), cmd,
                         mount=ctx.workspace, timeout=timeout)


async def _real_tests(ctx: RunContext) -> TestResult:
    tc = toolchain.resolve(ctx.run.outputs.get("coder_output.json"), ctx.workspace) or {}
    name = tc.get("name", "desconhecida")

    def failed(status: str, output: str, **fields) -> TestResult:
        return TestResult(task_id=ctx.run.task_id, status=status, build_ok=status != "build_error",
                          errors=_extract_error_lines(output), raw_output=output[-4000:],
                          toolchain=name, **fields)

    if not tc.get("test"):
        # Sem comando de teste não há o que rodar. Reportar sucesso mascararia a realidade.
        return failed("build_error", "Nenhum comando de teste: a toolchain do projeto não foi "
                                     "detectada nem informada pelo Coder.", env_error=True)

    ok, out = await ensure_image(ctx, "s8")
    if not ok:
        return failed("build_error", out)

    if tc.get("build"):
        ctx.log("s8", LogLevel.INFO, f"$ {' '.join(tc['build'])}")
        code, out = await _run_cmd(ctx, tc["build"], timeout=600)
        if code != 0:
            return failed("build_error", out, env_error=code in docker_ops.NOT_EXECUTED)
        ctx.log("s8", LogLevel.OK, "Build OK")

    ctx.log("s8", LogLevel.INFO, f"$ {' '.join(tc['test'])}")
    code, out = await _run_cmd(ctx, tc["test"], timeout=900)
    run, bad = _parse_test_counts(out)
    counts = {"tests_run": run, "tests_failed": bad, "tests_passed": max(run - bad, 0),
              "coverage": toolchain.parse_coverage(out)}
    if code != 0:
        return failed("fail", out, env_error=code in docker_ops.NOT_EXECUTED, **counts)
    return TestResult(task_id=ctx.run.task_id, status="pass", raw_output=out[-4000:],
                      toolchain=name, **counts)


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
        ctx.log("s8", LogLevel.ERR, "O repositório clonado desta tarefa não existe mais")
        ctx.set_status("s8", StepStatus.ERROR)
        return STOP

    result = await _real_tests(ctx)

    if result.status == "pass":
        ctx.log("s8", LogLevel.OK, f"{result.tests_passed} teste(s) passaram" if result.tests_run
                else "Os testes passaram (o runner não informou quantos)")
        if result.coverage is not None:
            ctx.log("s8", LogLevel.OK, f"Cobertura: {result.coverage}%")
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
