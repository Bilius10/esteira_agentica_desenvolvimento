"""Configuração compartilhada dos testes.

Mocka dependências externas (LLM, git, docker, GitHub) para que os testes
exercitem o código real dos steps. Nenhum dado simulado — os mocks retornam
respostas determinísticas no formato que cada agente/processo retornaria.
"""
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import app.config as app_config
import app.database as database_mod
import app.pipeline.engine as engine_mod
import app.pipeline.agents.base as agent_base
import app.pipeline.steps.step02_analyst as step02_mod
import app.pipeline.steps.step03_planner as step03_mod
import app.pipeline.steps.step05_branch as step05_mod
import app.pipeline.steps.step06_coder as step06_mod
import app.pipeline.steps.step08_reviewer as step08_mod
import app.processes.git_ops as git_ops_mod
import app.processes.docker_ops as docker_ops_mod
import app.processes.github as github_mod


# ── Respostas de LLM por agente ──────────────────────────────────────

def _mock_analyst_response(model, system, user, effort="medium", max_tokens=4096):
    data = {
        "task_id": "mock",
        "scope": "Implementação de autenticação JWT",
        "impacted_files": ["app/auth.py", "app/routes/users.py"],
        "dependencies": ["jsonwebtoken", "pyjwt"],
        "constraints": ["Token expira em 24h", "Usar RS256", "Deve ter testes unitários"],
        "complexity": "média",
    }
    return agent_base.AgentResult(
        text=json.dumps(data), input_tokens=100, output_tokens=200,
    )


def _mock_planner_response(model, system, user, effort="medium", max_tokens=4096):
    steps = [
        {"order": 1, "action": "Implementar middleware de autenticação", "file": "app/auth.py"},
        {"order": 2, "action": "Criar testes", "file": "tests/test_auth.py"},
    ]
    if "feedback" in user.lower() or "replanej" in user.lower():
        steps.append({"order": 3, "action": "Atender feedback do usuário", "file": "app/auth.py"})
    data = {
        "task_id": "mock",
        "branch_name": "feat/mock-change",
        "steps": steps,
        "pr_description": "## Autenticação JWT\n\nImplementação do middleware JWT com RS256.",
    }
    return agent_base.AgentResult(
        text=json.dumps(data), input_tokens=100, output_tokens=300,
    )


def _mock_coder_response(model, system, user, effort="medium", max_tokens=4096):
    data = {
        "files": [
            {"path": "app/auth.py", "content": "# JWT auth\ndef verify_token(token): pass\n"},
            {"path": "tests/test_auth.py", "content": "def test_verify_token():\n    assert True\n",
             "is_test": True},
        ],
        "pr_description": "## Autenticação JWT\n\nImplementação completa.",
        "toolchain": {"name": "python", "test": ["pytest", "-q"], "build": None,
                      "format": ["black"], "lint": ["ruff", "check", "--fix"]},
    }
    return agent_base.AgentResult(
        text=json.dumps(data), input_tokens=200, output_tokens=500,
    )


def _mock_reviewer_response(model, system, user, effort="medium", max_tokens=4096):
    ff = app_config.settings.force_fail
    if ff > 0:
        app_config.settings.force_fail = ff - 1
        data = {"complete": False, "gaps": ["Testes falharam (forçado por force_fail)"]}
    else:
        data = {"complete": True, "gaps": []}
    return agent_base.AgentResult(
        text=json.dumps(data), input_tokens=100, output_tokens=100,
    )


_AGENT_DISPATCH = [
    ("você é o **analyst**", _mock_analyst_response),
    ("você é o **planner**", _mock_planner_response),
    ("você é o **coder**", _mock_coder_response),
    ("você é o **reviewer**", _mock_reviewer_response),
]


def _mock_run_agent(model, system, user, effort="medium", max_tokens=4096):
    system_lower = system.lower()
    for marker, fn in _AGENT_DISPATCH:
        if marker in system_lower:
            return fn(model, system, user, effort, max_tokens)
    return agent_base.AgentResult(
        text=json.dumps({"ok": True}), input_tokens=50, output_tokens=50,
    )


async def _mock_run_agent_async(model, system, user, effort="medium", max_tokens=4096, ctx=None):
    return _mock_run_agent(model, system, user, effort, max_tokens)


# ── Mocks de processos (git, docker, GitHub) ─────────────────────────

def _mock_run_cmd(cmd, cwd=None, timeout=120):
    cmd_str = " ".join(str(c) for c in cmd)
    if "pytest" in cmd_str or "npm test" in cmd_str:
        return (0, "tests/test_auth.py ..\nTests run: 2, Failures: 0, Errors: 0\n2 passed\n\nTotal coverage: 85%\n")
    if "branch --show-current" in cmd_str:
        return (0, "feat/mock-change\n")
    if "status --short" in cmd_str:
        return (0, "M app/auth.py\nA tests/test_auth.py\n")
    if "log --oneline" in cmd_str:
        return (0, "abc123f feat: mock commit\n")
    if "add" in cmd_str:
        return (0, "")
    if "commit" in cmd_str:
        return (0, "")
    if "compileall" in cmd_str:
        return (0, "")
    return (0, "")


def _mock_clone(repo_url, dest, branch=None):
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "requirements.txt").write_text("fastapi\npyjwt\n")
    (dest / "app").mkdir(exist_ok=True)
    (dest / "app" / "__init__.py").touch()
    (dest / "tests").mkdir(exist_ok=True)
    subprocess.run(["git", "init", str(dest)], capture_output=True)
    subprocess.run(["git", "-C", str(dest), "config", "user.email", "test@test.com"], capture_output=True)
    subprocess.run(["git", "-C", str(dest), "config", "user.name", "Test"], capture_output=True)
    subprocess.run(["git", "-C", str(dest), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(dest), "commit", "-m", "init", "--allow-empty"], capture_output=True)
    return True, f"Cloned into {dest}"


def _mock_checkout_new_branch(workspace, branch):
    subprocess.run(["git", "-C", str(workspace), "checkout", "-b", branch], capture_output=True)
    return "created", ""


def _mock_add_commit(workspace, files, message):
    return True, "committed"


def _mock_push(workspace, branch):
    return True, "pushed"


def _mock_head_sha(workspace):
    return "abc123def456789"


def _mock_diff(workspace, staged=False):
    return "diff --git a/app/auth.py b/app/auth.py\n--- /dev/null\n+++ b/app/auth.py\n@@ -0,0 +1,2 @@\n+# JWT auth\n+def verify_token(token): pass\n"


async def _mock_create_pr(workspace, title, body, base, branch, max_attempts=4,
                           wait_s=5.0, on_retry=None):
    return True, "https://github.com/acme/api/pull/42"


def _mock_checks_status(workspace, pr_number):
    if app_config.settings.force_ci_fail:
        return [
            {"name": "build", "bucket": "pass"},
            {"name": "test", "bucket": "fail"},
            {"name": "lint", "bucket": "pass"},
        ]
    return [
        {"name": "build", "bucket": "pass"},
        {"name": "test", "bucket": "pass"},
        {"name": "lint", "bucket": "pass"},
    ]


def _mock_review_decision(workspace, pr_number):
    return {"state": "OPEN", "decision": "APPROVED", "reviews": [], "comments": []}


# ── Fixture principal ─────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _mock_external_deps(monkeypatch, tmp_path):
    # LLM — patchar run_agent (sync, mantido para compat) e run_agent_async
    monkeypatch.setattr(agent_base, "run_agent", _mock_run_agent)
    monkeypatch.setattr(agent_base, "run_agent_async", _mock_run_agent_async)
    monkeypatch.setattr(agent_base, "claude_cli_path", lambda: "/usr/bin/claude-mock")
    monkeypatch.setattr(step02_mod, "run_agent_async", _mock_run_agent_async)
    monkeypatch.setattr(step03_mod, "run_agent_async", _mock_run_agent_async)
    monkeypatch.setattr(step06_mod, "run_agent_async", _mock_run_agent_async)
    monkeypatch.setattr(step08_mod, "run_agent_async", _mock_run_agent_async)

    # Execução real habilitada (mocks substituem as operações externas)
    monkeypatch.setattr(app_config.settings, "execute", True)
    monkeypatch.setattr(app_config.settings, "ci_poll_interval", 0.01)

    # Git ops
    monkeypatch.setattr(git_ops_mod, "clone", _mock_clone)
    monkeypatch.setattr(git_ops_mod, "checkout_new_branch", _mock_checkout_new_branch)
    monkeypatch.setattr(git_ops_mod, "run_cmd", _mock_run_cmd)
    monkeypatch.setattr(git_ops_mod, "add_commit", _mock_add_commit)
    monkeypatch.setattr(git_ops_mod, "push", _mock_push)
    monkeypatch.setattr(git_ops_mod, "head_sha", _mock_head_sha)
    monkeypatch.setattr(git_ops_mod, "diff", _mock_diff)

    # GitHub
    monkeypatch.setattr(github_mod, "create_pr_with_retry", _mock_create_pr)
    monkeypatch.setattr(github_mod, "checks_status", _mock_checks_status)
    monkeypatch.setattr(github_mod, "review_decision", _mock_review_decision)

    # Docker
    monkeypatch.setattr(docker_ops_mod, "docker_available", lambda: True)
    monkeypatch.setattr(docker_ops_mod, "has_dockerfile", lambda ws: True)
    monkeypatch.setattr(docker_ops_mod, "build", lambda ws, tag, target=None: (True, "built"))
    monkeypatch.setattr(docker_ops_mod, "run_in_container",
                        lambda tag, cmd, cwd="/workspace", mount=None, timeout=600: (
                            0, "tests/test_auth.py ..\nTests run: 2, Failures: 0, Errors: 0\n2 passed\n\nTotal coverage: 85%\n"))

    # Banco e diretórios temporários: os testes nunca tocam o data/ do servidor.
    monkeypatch.setattr(app_config, "WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(step05_mod, "WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(engine_mod, "RUNS_DIR", tmp_path / "runs")
    (tmp_path / "workspaces").mkdir(exist_ok=True)
    monkeypatch.setattr(app_config.settings, "db_path", str(tmp_path / "test.db"))
    database_mod.init_db()
