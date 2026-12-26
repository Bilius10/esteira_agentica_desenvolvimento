"""Task-07 (build e testes na imagem do projeto) e leitura da saída dos runners."""
import asyncio

import pytest

import app.processes.docker_ops as docker_ops
from app.models import StepStatus, TestResult as _TestResult
from app.pipeline.engine import PipelineEngine
from app.pipeline.steps import step07_tests as s07
from app.processes import toolchain
from tests.conftest import coder_answer, make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def test_test_result_contract():
    ctx = run(make_ctx())
    tr = ctx.run.outputs["test_result.json"]
    assert ctx.run.step("s8").status == StepStatus.DONE
    assert (tr["status"], tr["build_ok"], tr["tests_run"], tr["coverage"]) == ("pass", True, 2, 85.0)
    assert ctx.run.outputs["coder_output.json"]["test_result"] == "pass"


def test_comando_do_coder_roda_sempre_no_container(monkeypatch):
    calls = []
    monkeypatch.setattr(docker_ops, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: calls.append((tag, cmd[0], mount)) or (0, "1 passed in 1s"))
    ctx = make_ctx()
    run(ctx)
    tag = docker_ops.image_tag(ctx.run.task_id)
    assert (tag, "pytest", ctx.workspace) in calls
    assert all(t == tag for t, _, _ in calls)


def test_imagem_e_refeita_quando_as_dependencias_mudam(agents, monkeypatch):
    builds = []
    monkeypatch.setattr(docker_ops, "build", lambda repo, tag, target=None: builds.append(target) or (True, ""))
    run(make_ctx())
    assert builds == [None]
    agents.answers["coder"] = lambda prompt: {
        **coder_answer(prompt), "files": [{"path": "requirements.txt", "content": "fastapi\nredis\n"}]}
    builds.clear()
    run(make_ctx())
    assert builds == [None, None]


def test_falha_ao_refazer_a_imagem_vai_para_o_reviewer(agents, monkeypatch):
    results = [(True, ""), (False, "ERROR: No matching distribution found for redis9"), (True, "")]
    monkeypatch.setattr(docker_ops, "build", lambda repo, tag, target=None: results.pop(0))
    agents.sequence("coder", {**coder_answer(""), "files": [{"path": "requirements.txt", "content": "redis9\n"}]},
                    {**coder_answer(""), "files": [{"path": "requirements.txt", "content": "redis\n"}]})
    agents.sequence("reviewer", {"complete": True}, {"complete": True})
    ctx = run(make_ctx())
    assert ctx.run.status.value == "done"
    assert any("No matching distribution" in g for g in ctx.delta["gaps"])


# ── contagens ──
@pytest.mark.parametrize("output, expected", [
    ("61 passed in 5.0s", (61, 0)),
    ("==== 3 failed, 61 passed, 2 warnings in 18.62s ====", (64, 3)),
    ("=== 1 passed, 1 skipped, 2 errors in 0.5s ===", (3, 2)),
    ("Tests:       2 failed, 8 passed, 10 total", (10, 2)),
    (" Test Files  1 failed | 1 passed (2)\n      Tests  2 failed | 8 passed (10)", (10, 2)),
    ("      Tests  3 passed (3)", (3, 0)),
    ("--- PASS: TestA (0.00s)\n--- FAIL: TestB (0.00s)\nFAIL", (2, 1)),
    ("test result: ok. 10 passed; 2 failed; 0 ignored", (12, 2)),
    ("test result: ok. 10 passed; 0 failed\n\ntest result: FAILED. 3 passed; 2 failed", (15, 2)),
    ("OK (10 tests, 25 assertions)", (10, 0)),
    ("Tests: 10, Assertions: 25, Errors: 1, Failures: 2, Skipped: 1.", (10, 3)),
    ("nada reconhecido", (0, 0)),
])
def test_contagem(output, expected):
    assert s07._parse_test_counts(output) == expected


_MAVEN_SPRING_FAIL = """\
[INFO] Running med.voll.api.ApiApplicationTests
[ERROR] Tests run: 1, Failures: 0, Errors: 1, Skipped: 0, Time elapsed: 3 s <<< FAILURE!
java.lang.IllegalStateException: Failed to load ApplicationContext
Caused by: org.postgresql.util.PSQLException: Connection to localhost:5432 refused.
[ERROR] Tests run: 1, Failures: 0, Errors: 1, Skipped: 0
[ERROR] BUILD FAILURE
"""


def test_maven_conta_o_total_uma_vez():
    assert s07._parse_test_counts(_MAVEN_SPRING_FAIL) == (1, 1)
    assert s07._parse_test_counts("Tests run: 4, Failures: 1, Errors: 0, Time elapsed: 1 s") == (4, 1)


@pytest.mark.parametrize("output, expected", [
    ("tests/test_a.py ....        [100%]\n4 passed in 1s", None),
    ("TOTAL      120     12    90%\n", 90.0),
    ("All files |   87.5 |   70 |", 87.5),
    ("ok  pkg 0.1s coverage: 63.2% of statements", 63.2),
    ("coverage: 10% of statements\ncoverage: 90% of statements", None),
])
def test_cobertura_so_quando_o_runner_informa(output, expected):
    assert toolchain.parse_coverage(output) == expected


# ── motivo real da falha ──
def test_extrai_linhas_de_erro_reais():
    joined = "\n".join(s07._extract_error_lines(_MAVEN_SPRING_FAIL))
    assert "Failed to load ApplicationContext" in joined
    assert "Connection to localhost:5432 refused" in joined
    assert "[INFO] Running" not in joined


def test_extract_fallback_usa_final_do_output():
    assert s07._extract_error_lines("linha a\nlinha b\nlinha c\n")[-1] == "linha c"


class _FakeCtx:
    def __init__(self):
        self.logs = []

    def log(self, step, level, msg):
        self.logs.append(msg)


@pytest.mark.parametrize("fields, expected", [
    ({"tests_run": 0, "tests_failed": 0, "errors": ["Failed to load"]}, "Nenhum teste concluiu"),
    ({"tests_run": 12, "tests_failed": 2, "errors": ["x"]}, "2 de 12 teste(s) falharam"),
])
def test_log_failure(fields, expected):
    ctx = _FakeCtx()
    s07._log_failure(ctx, _TestResult(task_id="t", status="fail", **fields))
    assert expected in ctx.logs[0] and fields["errors"][0] in ctx.logs[1]


# ── detecção da toolchain ──
@pytest.mark.parametrize("files, name, test", [
    (["Cargo.toml", "web/package.json"], "cargo", ["cargo", "test"]),
    (["web/package.json"], "node", ["npm", "test", "--prefix", "web"]),
    (["build.gradle"], "gradle", ["gradle", "test"]),
    (["build.gradle", "gradlew"], "gradle", ["sh", "./gradlew", "test"]),
])
def test_deteccao_da_toolchain(tmp_path, files, name, test):
    repo = tmp_path / "projeto"
    for file in files:
        (repo / file).parent.mkdir(parents=True, exist_ok=True)
        (repo / file).touch()
    found = toolchain.detect(repo)
    assert (found["name"], found["test"]) == (name, test)


@pytest.mark.parametrize("file, content, test", [
    ("requirements.txt", "pytest\n", ["pytest", "-q"]),
    ("requirements.txt", "pytest\npytest-cov\n", ["pytest", "-q", "--cov"]),
    ("pyproject.toml", 'dev = ["pytest_cov"]\n', ["pytest", "-q", "--cov"]),
])
def test_cobertura_so_com_o_plugin_no_projeto(tmp_path, file, content, test):
    (tmp_path / "pytest.ini").touch()
    (tmp_path / file).write_text(content)
    assert toolchain.detect(tmp_path)["test"] == test


def test_comando_em_texto_respeita_aspas():
    chosen = toolchain.choose(None, {"test": 'pytest -k "a or b"', "lint": "echo 'aberta"})
    assert chosen["test"] == ["pytest", "-k", "a or b"]
    assert chosen["lint"] == ["echo", "'aberta"]
