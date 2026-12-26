"""Modelos de dados da esteira.

Inclui o contrato de entrada (``task_input.json``, produzido pela task-01), os
modelos dos repositórios cadastrados, os corpos das conexões de LLM e os modelos de
estado de execução/etapa usados pela UI de acompanhamento.

Os contratos de handoff entre as etapas (analyst_output, plan_output, ...) também
ficam aqui.
"""
from __future__ import annotations

import uuid
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, SecretStr, model_validator


# ──────────────────────────── enums ────────────────────────────
class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"   # aguardando decisão do usuário (checkpoint)
    DONE = "done"
    ERROR = "error"
    SKIPPED = "skipped"


class RunStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING = "waiting"   # pausado em um checkpoint, aguardando o usuário
    DONE = "done"
    ERROR = "error"


class LogLevel(str, Enum):
    INFO = "INFO"
    OK = "OK"
    WARN = "WARN"
    ERR = "ERR"


# ──────────────────────── entrada (task-01) ────────────────────────
class TaskSettings(BaseModel):
    checkpoint_enabled: bool = True
    lint_enabled: bool = True
    retry_max: int = Field(default=3, ge=0, le=10)


class IssueInfo(BaseModel):
    """Issue do GitHub de onde a tarefa veio (importada no cadastro ou pela busca de issues)."""

    number: int = Field(..., ge=1)
    url: str = ""
    labels: list[str] = Field(default_factory=list)
    author: str = ""
    author_association: str = ""
    trusted: bool = False   # autor é dono, membro ou colaborador do repositório
    # A issue mudou (título ou corpo) no GitHub depois que o usuário salvou a tarefa.
    changed: bool = False
    # A issue foi fechada no GitHub com a tarefa ainda no backlog.
    closed: bool = False


class TaskInputRequest(BaseModel):
    """Corpo recebido da UI ao clicar em 'Iniciar execução'."""

    title: str = Field(..., min_length=1)
    # Obrigatória. Vazia só vale para a tarefa importada de uma issue que ainda não foi
    # completada (ver ``TaskInput._description_optional``).
    description: str = Field(...)
    attachments: list[str] = Field(default_factory=list)
    repo_url: str = Field(..., min_length=1)
    # Repositório cadastrado ao qual a tarefa pertence. Opcional: registros antigos e o
    # fluxo só por ``repo_url`` continuam valendo.
    repo_id: Optional[int] = None
    base_branch: str = "main"
    model: str = "default"
    effort: str = "medium"
    cognitive_base_url: str = ""
    agent_prompts: dict[str, str] = Field(default_factory=dict)  # skill custom por agente
    settings: TaskSettings = Field(default_factory=TaskSettings)
    # Conexão de LLM da tarefa. Opcional: tarefas antigas continuam abrindo, mas só iniciam
    # depois de escolher uma conexão.
    connection_id: Optional[str] = None

    @model_validator(mode="after")
    def check_description(self) -> "TaskInputRequest":
        if not self.description and not self._description_optional():
            raise ValueError("a descrição é obrigatória")
        return self

    def _description_optional(self) -> bool:
        """Corpos da API (POST/PUT) sempre exigem a descrição."""
        return False


class TaskInput(TaskInputRequest):
    """``task_input.json`` — contrato de saída da task-01.

    ``issue``, ``needs_completion``, ``user_edited``, ``connection_name`` e ``connection_kind``
    existem só aqui, e não em ``TaskInputRequest``: um POST/PUT não consegue forjar a issue de
    origem, a marca de tarefa incompleta, a marca de tarefa já salva pelo usuário nem a cópia
    do nome e do tipo da conexão, que o servidor preenche a partir de ``connection_id``.
    """

    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    issue: Optional[IssueInfo] = None
    # Tarefa importada de uma issue cuja descrição ainda não foi revisada: não pode iniciar.
    needs_completion: bool = False
    # Marca que o usuário já salvou a tarefa pelo PUT: a partir daí a busca de issues nunca
    # sobrescreve o texto dela (só avisa que a issue mudou no GitHub).
    user_edited: bool = False
    # Cópia do nome e do tipo da conexão: o histórico continua legível depois que a conexão
    # é editada ou removida, e o tipo escolhe o provedor dos agentes.
    connection_name: str = ""
    connection_kind: str = ""

    def _description_optional(self) -> bool:
        return self.issue is not None and self.needs_completion


# ─── repositórios cadastrados ───
class RepoDefaults(BaseModel):
    """Padrões aplicados às tarefas novas de um repositório (cada tarefa guarda uma cópia)."""

    base_branch: str = ""   # vazio = usar a branch padrão do GitHub no cadastro
    model: str = "default"
    effort: str = "medium"
    checkpoint_enabled: bool = True
    lint_enabled: bool = True
    retry_max: int = Field(3, ge=1, le=10)
    cognitive_base_url: str = ""
    # Conexão padrão das tarefas novas. No cadastro, None ou '' = sem conexão padrão. Na
    # edição, None (campo ausente) mantém a atual e '' remove o padrão.
    connection_id: Optional[str] = None


class RepoVerifyRequest(BaseModel):
    """Corpo de ``POST /api/repos/verify``."""

    url: str = Field(..., min_length=1)


class RepoCreateRequest(RepoDefaults):
    """Corpo de ``POST /api/repos``."""

    url: str = Field(..., min_length=1)
    # Números das issues abertas que viram tarefas no backlog.
    import_issues: list[int] = Field(default_factory=list)
    # Números das issues mostradas ao usuário na verificação. Só as mostradas e não
    # marcadas ficam registradas como ignoradas; uma issue aberta depois da verificação
    # (que o usuário não viu) não é registrada e continua aparecendo nas próximas buscas.
    offered_issues: list[int] = Field(default_factory=list)
    # Opção "Continuar trazendo issues novas": liga a busca automática de issues.
    sync_issues: bool = False


class RepoUpdateRequest(RepoDefaults):
    """Corpo de ``PUT /api/repos/{id}``.

    Sem ``url``: ela fica só leitura depois do cadastro, para não desvincular tarefas.
    """

    # Opção "Continuar trazendo issues novas". None (campo ausente) mantém o valor atual:
    # um cliente antigo que não manda o campo não desliga a opção.
    sync_issues: Optional[bool] = None


# ─── conexões de LLM ───
class ConnectionCreateRequest(BaseModel):
    """Corpo de ``POST /api/connections``.

    A chave (``api_key``) só entra: ela vai para o keystore, fora do banco, e nunca é
    devolvida (as respostas trazem só ``has_key`` e os 4 últimos caracteres).
    """

    kind: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    base_url: str = ""
    api_key: Optional[SecretStr] = None


class ConnectionUpdateRequest(BaseModel):
    """Corpo de ``PUT /api/connections/{id}``. Campo ausente (None) mantém o valor atual.

    O tipo não muda. A chave só entra e nunca é devolvida: ausente ou em branco mantém a
    atual.
    """

    name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[SecretStr] = None


# ──────────────────── contratos de handoff (agentes) ────────────────────
class AnalystOutput(BaseModel):
    """``analyst_output.json`` — saída da task-02 (Agent 1 → Agent 2)."""

    task_id: str
    scope: str
    impacted_files: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    complexity: str = "média"
    cognitive_base: str = "agents/analyst/CLAUDE.md"
    task_ref: str = ""


class PlanStep(BaseModel):
    order: int
    action: str
    file: str = ""
    why: str = ""


class PlanOutput(BaseModel):
    """``plan_output.json`` — saída da task-03 (Agent 2 → checkpoint/Coder)."""

    task_id: str
    branch_name: str
    steps: list[PlanStep] = Field(default_factory=list)
    pr_description: str = ""
    approved_by: str = ""
    cognitive_base: str = "agents/planner/CLAUDE.md"
    task_ref: str = ""


class CoderOutput(BaseModel):
    """``coder_output.json`` — saída da task-06 (Agent 3 → testes/Reviewer)."""

    task_id: str
    files_changed: list[str] = Field(default_factory=list)
    tests_written: list[str] = Field(default_factory=list)
    pr_description: str = ""
    attempt: int = 1
    test_result: str = "pending"
    # Toolchain DECIDIDA pelo Coder: {name, build, test, format, lint} (argv).
    # Consumida por s8 (testes) e s10 (lint) via toolchain.resolve().
    toolchain: dict = Field(default_factory=dict)
    cognitive_base: str = "agents/coder/CLAUDE.md"
    task_ref: str = ""


class TestResult(BaseModel):
    """``test_result.json`` — saída da task-07 (→ Reviewer)."""

    task_id: str
    status: str = "pass"           # pass | fail | build_error
    build_ok: bool = True
    tests_run: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    coverage: Optional[float] = None   # None = o runner não mediu
    env_error: bool = False        # o comando de teste não pôde ser executado
    errors: list[str] = Field(default_factory=list)
    raw_output: str = ""
    toolchain: str = ""


class ReviewOutput(BaseModel):
    """``review_output.json`` — saída da task-08 quando completo."""

    task_id: str
    complete: bool = True
    attempt: int = 1
    gaps: list[str] = Field(default_factory=list)
    pr_description: str = ""
    verified_files: list[str] = Field(default_factory=list)
    cognitive_base: str = "agents/reviewer/CLAUDE.md"
    task_ref: str = ""


class DeltaTask(BaseModel):
    """``delta_task.json`` — saída da task-08 no retry (Agent 4 → Agent 3)."""

    task_id: str
    attempt: int
    gaps: list[str] = Field(default_factory=list)
    files_to_revisit: list[str] = Field(default_factory=list)
    original_plan_ref: str = "plan_output.json"
    task_ref: str = ""


class LintResult(BaseModel):
    """``lint_result.json`` — saída da task-09 (best-effort)."""

    task_id: str
    toolchain: Optional[str] = None
    skipped: bool = False
    files_formatted: list[str] = Field(default_factory=list)
    unavailable: list[str] = Field(default_factory=list)  # ferramentas ausentes na imagem
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class PrResult(BaseModel):
    """``pr_result.json`` — saída da task-10 (→ CI monitor)."""

    task_id: str
    pr_url: str
    pr_number: int
    branch_name: str
    commit_sha: str


class CiJob(BaseModel):
    name: str
    status: str = "wait"       # wait | in_progress | success | failure | skipped
    duration_s: int = 0
    log_url: str = ""


class CiResult(BaseModel):
    """``ci_result.json`` — estado final (task-11)."""

    task_id: str
    pr_number: int
    status: str = "pending"    # success | failure | pending
    jobs: list[CiJob] = Field(default_factory=list)
    run_url: str = ""


# ──────────────────────── estado de execução ────────────────────────
class LogLine(BaseModel):
    ts: str
    level: LogLevel
    msg: str


class StepState(BaseModel):
    id: str                      # um dos ids de STEP_DEFS (engine.py)
    phase: str = ""              # inicio | ambiente | agente | pull_request | validacao | concluida
    title: str
    desc: str
    type: str                    # agent | process | ui
    status: StepStatus = StepStatus.PENDING
    logs: list[LogLine] = Field(default_factory=list)
    started_at: Optional[float] = None
    ended_at: Optional[float] = None
    attempt: int = 1             # usado nos retries do Coder/Reviewer
    extra: dict[str, Any] = Field(default_factory=dict)  # checkpoint card, gaps, etc.


class RunState(BaseModel):
    task_id: str
    title: str
    status: RunStatus = RunStatus.IDLE
    steps: list[StepState] = Field(default_factory=list)
    tokens: int = 0
    started_at: Optional[float] = None   # None = ainda no backlog
    ended_at: Optional[float] = None
    model: str = "default"
    repo_url: str = ""
    repo_id: Optional[int] = None        # repositório cadastrado vinculado
    base_branch: str = "main"
    phase: str = "backlog"
    outputs: dict[str, Any] = Field(default_factory=dict)  # artefatos JSON de handoff

    def step(self, step_id: str) -> Optional[StepState]:
        for s in self.steps:
            if s.id == step_id:
                return s
        return None
