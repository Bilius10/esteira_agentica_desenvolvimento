"""Configuração compartilhada dos testes.

O git é de verdade: cada teste clona, comita e faz push em um repositório remoto local.
Só o que sai da máquina é dublado (Claude, GitHub e Docker), com respostas fixas no
formato que cada um devolve. Banco e pastas (inclusive a pasta de chaves) são temporários.
"""
import json
import os
import subprocess
import uuid
from types import SimpleNamespace

import pytest

import app.config as app_config
import app.database as database_mod
import app.pipeline.agents.base as agent_base
import app.pipeline.engine as engine_mod
import app.pipeline.llm.registry as llm_registry
import app.processes.docker_ops as docker_ops_mod
import app.processes.git_ops as git_ops_mod
import app.processes.github as github_mod
from app.models import IssueInfo, TaskInput, TaskSettings
from app.pipeline import steps  # noqa: F401  (registra os handlers)
from app.pipeline.agents.stream import Activity
from app.pipeline.llm.base import AgentResult, ConnectionTestResult, Provider

PR_URL = "https://github.com/acme/api/pull/42"
TEST_OUTPUT = (
    "tests/test_auth.py ..                                    [100%]\n"
    "TOTAL                      20      3    85%\n"
    "===== 2 passed in 0.12s =====\n"
)
DEFAULT_CONNECTION_NAME = "Claude (CLI)"


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def default_connection():
    """Conexão claude_cli 'Claude (CLI)' do banco do teste, criada na primeira chamada."""
    for row in database_mod.list_connections():
        if row["kind"] == "claude_cli" and row["name"] == DEFAULT_CONNECTION_NAME:
            return row
    return database_mod.create_connection({
        "id": str(uuid.uuid4()), "kind": "claude_cli", "name": DEFAULT_CONNECTION_NAME,
        "base_url": "",
    })


def connection_fields(connection=None):
    """Campos de conexão de um ``TaskInput`` (a conexão padrão, quando nenhuma é passada)."""
    connection = connection or default_connection()
    return {"connection_id": connection["id"], "connection_name": connection["name"],
            "connection_kind": connection["kind"]}


def make_ctx(title="Adicionar auth JWT", checkpoint=False, issue=None, base_branch="main",
             connection=True, **settings):
    """Run pronta para executar, com o checkpoint desligado por padrão.

    ``issue`` (``IssueInfo`` ou dict) simula uma tarefa trazida de uma issue do GitHub.
    A run usa a conexão claude_cli padrão (dublada); ``connection=False`` cria uma tarefa
    sem conexão.
    """
    if isinstance(issue, dict):
        issue = IssueInfo(**issue)
    return engine_mod.create_run(TaskInput(
        title=title, description="Token RS256, expira em 24h. Criar testes.",
        repo_url="https://github.com/acme/api",
        base_branch=base_branch,
        issue=issue,
        settings=TaskSettings(checkpoint_enabled=checkpoint, **settings),
        **(connection_fields() if connection else {}),
    ))


# ── Respostas dos agentes ────────────────────────────────────────────
def analyst_answer(prompt):
    return {
        "scope": "Implementação de autenticação JWT",
        "impacted_files": ["app/auth.py"],
        "dependencies": ["pyjwt"],
        "constraints": ["Token expira em 24h", "Usar RS256"],
        "complexity": "média",
    }


def planner_answer(prompt):
    steps = [
        {"order": 1, "action": "Implementar autenticação", "file": "app/auth.py", "why": None},
        {"order": 2, "action": "Criar testes", "file": "tests/test_auth.py"},
    ]
    if "Plano rejeitado" in prompt:
        steps.append({"order": 3, "action": "Atender feedback do usuário", "file": "app/auth.py"})
    return {"steps": steps, "pr_description": "## Autenticação JWT"}


def coder_answer(prompt):
    # Conteúdo diferente a cada chamada, como em uma correção de verdade.
    coder_answer.calls += 1
    return {
        "files": [
            {"path": "app/auth.py", "content": f"# versão {coder_answer.calls}\ndef verify_token(token): pass\n"},
            {"path": "tests/test_auth.py", "content": "def test_verify_token():\n    assert True\n",
             "is_test": True},
        ],
        "pr_description": "## Autenticação JWT\n\nImplementação completa.",
        "toolchain": {"name": "python", "test": ["pytest", "-q"], "build": None,
                      "format": ["black"], "lint": ["ruff", "check", "--fix"]},
    }


def reviewer_answer(prompt):
    return {"complete": True, "gaps": []}


class Agents:
    """Dublê do provedor de LLM (CLI do Claude). ``answers[agente]`` recebe o prompt e
    devolve dict ou texto.

    ``activity[agente]`` (lista de ``Activity`` ou função que recebe o workspace e devolve a
    lista) simula o stream: cada item vai para ``on_activity`` antes da resposta, quando a
    etapa passa o callback. ``activity_calls`` lista os agentes que receberam o callback.
    """

    def __init__(self):
        self.answers = {"analyst": analyst_answer, "planner": planner_answer,
                        "coder": coder_answer, "reviewer": reviewer_answer}
        self.calls = []          # (agente, prompt)
        self.activity = {}       # agente -> [Activity] ou callable(workspace) -> [Activity]
        self.activity_calls = []  # agentes que receberam on_activity

    def names(self):
        return [name for name, _ in self.calls]

    def prompts(self, agent):
        return [prompt for name, prompt in self.calls if name == agent]

    def sequence(self, agent, *answers):
        """Uma resposta por chamada; a última se repete. Exceções são lançadas."""
        queue = list(answers)

        def answer(prompt):
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return item(prompt) if callable(item) else item
        self.answers[agent] = answer

    def _activity_for(self, agent, workspace):
        events = self.activity.get(agent) or []
        if callable(events):
            events = events(workspace)
        events = list(events)
        for event in events:
            assert isinstance(event, Activity), event
        return events

    async def run(self, model, system, user, effort="medium", workspace=None, on_activity=None):
        assert workspace is not None and workspace.is_dir()
        name = next(n for n in self.answers if f"você é o **{n}**" in system.lower())
        self.calls.append((name, user))
        if on_activity is not None:
            self.activity_calls.append(name)
            for event in self._activity_for(name, workspace):
                on_activity(event)
        answer = self.answers[name](user)
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        return AgentResult(text=text, input_tokens=100, output_tokens=200)


class ViaRunAgent(Provider):
    """Provedor dublado no registro que delega para ``agent_base.run_agent_async``.

    O atributo é lido na hora da chamada: assim os testes que fazem monkeypatch em
    ``base.run_agent_async`` (com a assinatura posicional de sempre) continuam
    interceptando os agentes, e sem monkeypatch quem responde é ``Agents.run``.

    ``test_result`` (atributo de classe) simula o teste rápido da conexão: ``None`` = conexão
    válida. Os testes trocam com ``monkeypatch.setattr(ViaRunAgent, "test_result", ...)``.
    """

    kind = "claude_cli"
    test_result = None

    async def run(self, request, on_activity=None):
        return await agent_base.run_agent_async(
            request.model, request.system_prompt, request.user_message,
            effort=request.effort, workspace=request.workspace,
            **({"on_activity": on_activity} if on_activity is not None else {}),
        )

    async def test_connection(self, config):
        return self.test_result or ConnectionTestResult(ok=True)


def pr_info(decision="", state="OPEN", reviews=(), comments=(), inline=()):
    """Situação do PR no formato de ``github.review_decision``."""
    def entry(raw):
        return {"state": "", "body": "", "trusted": True, **raw}
    return {"decision": decision, "state": state, "reviews": [entry(r) for r in reviews],
            "comments": [entry(c) for c in comments], "inline": [entry(i) for i in inline]}


class GitHub:
    """Dublê do gh: CI verde e PR aprovado, a menos que o teste diga outra coisa.

    Também dubla a branch padrão (``default_branch``; None simula falha na consulta), o
    estado da issue (``issue_states``, um por chamada, o último se repete), o fechamento da
    issue (``close_result``) e o merge do PR. ``bodies``, ``state_calls``, ``closed`` e
    ``merges`` registram as chamadas para os testes conferirem.
    """

    def __init__(self):
        self.checks = [{"name": "build", "bucket": "pass"}, {"name": "test", "bucket": "pass"}]
        self.views = [pr_info("APPROVED")]
        self.created = []
        self.bodies = []
        self.default_branch = "main"
        self.default_branch_calls = 0
        self.issue_states = ["OPEN"]
        self.state_calls = []
        self.close_result = (True, "")
        self.closed = []
        self.merges = []

    def view(self, repo, number):
        view = self.views.pop(0) if len(self.views) > 1 else self.views[0]
        return view() if callable(view) else view

    def create(self, repo, title, body, base, head):
        self.created.append(head)
        self.bodies.append(body)
        return True, PR_URL

    def branch(self, repo):
        self.default_branch_calls += 1
        return self.default_branch

    def state(self, repo, number):
        self.state_calls.append(number)
        return self.issue_states.pop(0) if len(self.issue_states) > 1 else self.issue_states[0]

    def close(self, repo, number, comment=""):
        self.closed.append((number, comment))
        return self.close_result

    def merge(self, repo, number):
        self.merges.append(number)
        return True, "merged"


# ── Fixtures ─────────────────────────────────────────────────────────
@pytest.fixture
def agents():
    return Agents()


@pytest.fixture
def github():
    return GitHub()


@pytest.fixture
def origin(tmp_path):
    """Repositório remoto (bare) com um projeto Python pequeno na branch main."""
    bare, seed = tmp_path / "origin.git", tmp_path / "seed"
    (seed / "app").mkdir(parents=True)
    (seed / "app" / "__init__.py").touch()
    (seed / "requirements.txt").write_text("fastapi\npyjwt\n")
    (seed / "Dockerfile").write_text("FROM python:3.12\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "init")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True)
    return bare


@pytest.fixture(autouse=True)
def external_world(monkeypatch, tmp_path, agents, github, origin):
    coder_answer.calls = 0
    monkeypatch.setattr(agent_base, "run_agent_async", agents.run)
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli", ViaRunAgent())
    monkeypatch.setattr(git_ops_mod, "normalize_repo_url", lambda url: f"file://{origin}")
    monkeypatch.setattr(github_mod, "create_pr", github.create)
    monkeypatch.setattr(github_mod, "checks_status", lambda repo, number: github.checks)
    monkeypatch.setattr(github_mod, "review_decision", github.view)
    monkeypatch.setattr(github_mod, "default_branch", github.branch)
    monkeypatch.setattr(github_mod, "issue_state", github.state)
    monkeypatch.setattr(github_mod, "close_issue", github.close)
    monkeypatch.setattr(github_mod, "merge_pr", github.merge)

    monkeypatch.setattr(docker_ops_mod, "docker_available", lambda: True)
    monkeypatch.setattr(docker_ops_mod, "image_exists", lambda tag: True)
    monkeypatch.setattr(docker_ops_mod, "build", lambda repo, tag, target=None: (True, "built"))
    monkeypatch.setattr(docker_ops_mod, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (0, TEST_OUTPUT))
    monkeypatch.setattr(docker_ops_mod, "reclaim", lambda tag, mount: None)
    monkeypatch.setattr(docker_ops_mod, "remove_images", lambda task_id: None)

    monkeypatch.setattr(app_config, "WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(app_config, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(app_config.settings, "db_path", str(tmp_path / "test.db"))
    # As chaves das conexões nunca vão para o ~/.config real.
    monkeypatch.setattr(app_config.settings, "keys_dir", str(tmp_path / "chaves"))
    monkeypatch.setattr(app_config.settings, "ci_poll_interval", 0.01)
    monkeypatch.setattr(app_config.settings, "retry_git_wait_s", 0.01)
    monkeypatch.setattr(app_config.settings, "max_concurrent_runs", 3)
    engine_mod.RUNS.clear()
    engine_mod.init_semaphore()
    database_mod.init_db()
    yield SimpleNamespace(agents=agents, github=github, origin=origin)


@pytest.fixture(autouse=True, scope="session")
def _git_identity():
    """Os testes não dependem (nem mexem) na configuração de git de quem os roda."""
    os.environ.update({
        "GIT_AUTHOR_NAME": "Teste", "GIT_AUTHOR_EMAIL": "teste@example.com",
        "GIT_COMMITTER_NAME": "Teste", "GIT_COMMITTER_EMAIL": "teste@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
    })
