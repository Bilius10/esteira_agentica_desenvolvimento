"""Testes da task-07 (Rodar testes + compilar)."""
import asyncio

from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.engine import PipelineEngine, create_run


def _ctx():
    req = TaskInputRequest(
        title="Adicionar auth JWT",
        description="RS256, 24h, com testes.",
        repo_url="github.com/acme/api",
    )
    ti = TaskInput(**req.model_dump())
    ti.settings.checkpoint_enabled = False
    return create_run(ti)


def test_test_result_contract():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.step("s8").status == StepStatus.DONE
    assert "test_result.json" in ctx.run.outputs
    tr = ctx.run.outputs["test_result.json"]
    assert tr["status"] == "pass"
    assert tr["build_ok"] is True
    assert tr["tests_run"] >= 1
    assert tr["coverage"] > 0
    assert tr["toolchain"]


def test_coder_output_test_result_mirrored():
    ctx = _ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.outputs["coder_output.json"]["test_result"] == "pass"


# ─────────── caminho de FALHA: usuário recebe o erro real ───────────
from app.models import TestResult as _TestResult  # noqa: E402
from app.pipeline.steps import step07_tests as s07  # noqa: E402

_MAVEN_SPRING_FAIL = """\
[INFO] Running med.voll.api.ApiApplicationTests
[ERROR] Tests run: 1, Failures: 0, Errors: 1, Skipped: 0 <<< FAILURE!
java.lang.IllegalStateException: Failed to load ApplicationContext
Caused by: org.postgresql.util.PSQLException: Connection to localhost:5432 refused.
[ERROR] Tests run: 1, Failures: 0, Errors: 1
[ERROR] BUILD FAILURE
"""


def test_extrai_contagens_maven():
    run, failed = s07._parse_test_counts(_MAVEN_SPRING_FAIL)
    # duas linhas "Tests run" são somadas: 2 execuções, 2 errors
    assert run == 2
    assert failed == 2


def test_extrai_linhas_de_erro_reais():
    lines = s07._extract_error_lines(_MAVEN_SPRING_FAIL)
    joined = "\n".join(lines)
    assert "Failed to load ApplicationContext" in joined
    assert "Connection to localhost:5432 refused" in joined
    # linha de INFO pura não entra
    assert "[INFO] Running" not in joined


def test_extract_fallback_usa_final_do_output():
    out = "linha a\nlinha b\nlinha c\n"
    lines = s07._extract_error_lines(out)
    assert lines[-1] == "linha c"


class _FakeCtx:
    def __init__(self):
        self.logs = []

    def log(self, step, level, msg):
        self.logs.append((level, msg))


def test_log_failure_mostra_motivo_quando_suite_nao_roda():
    ctx = _FakeCtx()
    result = _TestResult(
        task_id="t", status="fail", build_ok=True, tests_run=0, tests_failed=0,
        errors=["Failed to load ApplicationContext",
                "Connection to localhost:5432 refused"],
    )
    s07._log_failure(ctx, result)
    msgs = [m for _, m in ctx.logs]
    assert any("Nenhum teste concluiu" in m for m in msgs)
    assert any("ApplicationContext" in m for m in msgs)
    assert any("5432 refused" in m for m in msgs)


def test_log_failure_conta_testes_reprovados():
    ctx = _FakeCtx()
    result = _TestResult(task_id="t", status="fail", build_ok=True,
                        tests_run=12, tests_failed=2, errors=["x"])
    s07._log_failure(ctx, result)
    assert any("2 de 12 teste(s) falharam" in m for _, m in ctx.logs)
