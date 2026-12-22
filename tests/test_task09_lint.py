"""Task-09 (Lint + format na imagem do projeto)."""
import asyncio

import app.processes.docker_ops as docker_ops
from app.models import StepStatus
from app.pipeline.engine import PipelineEngine
from app.processes.toolchain import file_command
from tests.conftest import TEST_OUTPUT, make_ctx


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def tools(monkeypatch, code, output=""):
    calls = []

    def fake(tag, cmd, mount, timeout=0):
        if cmd[0] in ("pytest", "python"):          # testes e build
            return 0, TEST_OUTPUT
        calls.append(cmd)
        return code, output
    monkeypatch.setattr(docker_ops, "run_in_container", fake)
    return calls


def test_um_comando_para_todos_os_arquivos(monkeypatch):
    calls = tools(monkeypatch, 0)
    ctx = run(make_ctx())
    files = ["app/auth.py", "tests/test_auth.py"]
    assert calls == [["black", *files], ["ruff", "check", "--fix", *files]]
    assert ctx.run.step("s10").status == StepStatus.DONE
    assert ctx.run.outputs["lint_result.json"]["files_formatted"] == files


def test_ferramenta_ausente_nao_diz_que_formatou(monkeypatch):
    tools(monkeypatch, 127, "executable file not found")
    ctx = run(make_ctx())
    result = ctx.run.outputs["lint_result.json"]
    assert ctx.run.step("s10").status == StepStatus.SKIPPED
    assert result["files_formatted"] == [] and result["unavailable"] == ["black", "ruff check"]


def test_problemas_do_linter_viram_aviso(monkeypatch):
    tools(monkeypatch, 1, "F401 unused import")
    ctx = run(make_ctx())
    assert ctx.run.step("s10").status == StepStatus.DONE
    assert "F401" in ctx.run.outputs["lint_result.json"]["warnings"][0]


def test_lint_disabled_is_skipped(monkeypatch):
    calls = tools(monkeypatch, 0)
    ctx = run(make_ctx(lint_enabled=False))
    assert ctx.run.step("s10").status == StepStatus.SKIPPED and calls == []


def test_file_command():
    files = ["a.py", "b.ts", "README.md"]
    assert file_command(["python", "-m", "black"], files) == ["python", "-m", "black", "a.py"]
    assert file_command(["npx", "eslint", "--fix"], files) == ["npx", "--no-install", "eslint", "--fix", "b.ts"]
    assert file_command(["go", "vet", "./..."], files) == ["go", "vet", "./..."]
    assert file_command(["cargo", "fmt"], files) == ["cargo", "fmt"]
    assert file_command(["gofmt", "-w"], files) is None
    assert file_command(["sh", "./mvnw", "spotless:apply"], files) == ["sh", "./mvnw", "spotless:apply"]
