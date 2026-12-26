"""Repositórios cadastrados: normalização da URL, verificação no GitHub, issues abertas,
cadastro (com importação das issues), edição dos padrões, remoção, vínculo das tarefas
e migração das runs antigas.

A consulta ao GitHub passa por ``github.repo_api`` e ``github.list_open_issues``
(chamados na hora da execução, para os testes poderem dublá-los). ``verify``,
``verify_url``, ``register_records`` e ``register`` são bloqueantes: a API os chama via
``offload``. ``publish_imported`` põe no ar as tarefas importadas e deve rodar no laço de
eventos (emite os eventos do quadro). A migração nunca fala com o GitHub.

``issue_task_input`` monta a tarefa do backlog a partir de uma issue com os padrões
gravados no repositório, inclusive a conexão padrão de LLM; ela também é usada pela busca
de issues novas (``app/processes/issue_sync.py``), para o cadastro e a busca criarem a
tarefa do mesmo jeito. O repositório só aceita uma conexão que existe, e ``bind_task``
passa a conexão padrão dele para as tarefas que não escolheram uma.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from app import database
from app.models import (
    IssueInfo,
    RepoCreateRequest,
    RepoDefaults,
    RepoUpdateRequest,
    TaskInput,
    TaskInputRequest,
    TaskSettings,
)
from app.pipeline.engine import RunContext, publish_run
from app.processes import connections, github

logger = logging.getLogger("esteira")

_INVALID_URL = (
    "URL inválida: informe um repositório do GitHub no formato "
    "https://github.com/dono/repositorio."
)
_SSH_PREFIX = re.compile(r"^(?:ssh://git@github\.com/|git@github\.com:)", re.IGNORECASE)
_SCHEME = re.compile(r"^https?://", re.IGNORECASE)
_QUERY_OR_FRAGMENT = re.compile(r"[?#]")
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")

_AUTH_MARKERS = ("auth login", "not logged", "authentication")
_NETWORK_MARKERS = ("could not resolve", "connect", "timeout", "network")
_WRITE_PERMISSIONS = ("push", "maintain", "admin")


class RepoError(Exception):
    """Falha de uma operação com repositório, com o status HTTP correspondente."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class RepoRef:
    """Dono e nome de um repositório do GitHub, como informados."""

    owner: str
    name: str

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}".lower()

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def url(self) -> str:
        return "https://github.com/" + self.full_name


# ──────────────────────────── normalização ────────────────────────────
def _invalid() -> RepoError:
    return RepoError(422, _INVALID_URL)


def parse_repo_url(raw: str) -> RepoRef:
    """Extrai dono e nome de uma URL do GitHub (https, http, sem esquema, SSH, ``.git``)."""
    text = (raw or "").strip()
    ssh = _SSH_PREFIX.match(text)
    if ssh:
        path = text[ssh.end():]
    else:
        rest = _SCHEME.sub("", text, count=1)
        host, _, path = rest.partition("/")
        host = host.lower()
        if host.startswith("www."):
            host = host[len("www."):]
        if host != "github.com":
            raise _invalid()
    path = _QUERY_OR_FRAGMENT.split(path, maxsplit=1)[0].rstrip("/")
    if path.lower().endswith(".git"):
        path = path[: -len(".git")]
    parts = path.split("/")
    if len(parts) != 2:
        raise _invalid()
    owner, name = parts
    if not _OWNER.fullmatch(owner) or not _NAME.fullmatch(name) or name in (".", ".."):
        raise _invalid()
    return RepoRef(owner=owner, name=name)


# ──────────────────────────── verificação no GitHub ────────────────────────────
def _classify_failure(ref: RepoRef, code: int, out: str) -> RepoError:
    """Traduz uma resposta de erro do gh numa mensagem clara."""
    low = out.lower()
    if code == 127:
        return RepoError(503, "GitHub CLI (gh) não encontrado. Instale o gh e rode gh auth login.")
    if any(marker in low for marker in _AUTH_MARKERS) or "HTTP 401" in out:
        return RepoError(
            503, "O gh não está autenticado. Rode gh auth login (ou defina GITHUB_TOKEN) e tente de novo.")
    if "HTTP 404" in out or "Not Found" in out:
        return RepoError(
            404,
            f"Repositório {ref.full_name} não encontrado no GitHub, "
            "ou sua conta do gh não tem acesso a ele.",
        )
    if code == 124 or any(marker in low for marker in _NETWORK_MARKERS):
        return RepoError(
            502, "Não foi possível falar com o GitHub (rede ou tempo esgotado). Tente de novo em instantes.")
    lines = out.strip().splitlines()
    first_line = lines[0][:200] if lines else f"código {code}"
    return RepoError(502, f"O GitHub recusou a consulta: {first_line}")


def _fetch_repo(ref: RepoRef) -> tuple[dict, dict]:
    """Consulta o repositório no GitHub. Devolve ``(info, resposta_crua)``.

    ``info`` é o que ``verify`` devolve; a resposta crua serve para saber, por exemplo,
    se o repositório tem as issues ativadas. Lança ``RepoError`` em cada falha.
    """
    code, out = github.repo_api(ref.owner, ref.name)
    out = out or ""
    if code != 0:
        raise _classify_failure(ref, code, out)
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not data.get("full_name"):
        raise RepoError(502, f"Resposta inesperada do GitHub ao consultar {ref.full_name}.")
    full_name = str(data["full_name"])
    permissions = data.get("permissions")
    if not isinstance(permissions, dict) or not any(permissions.get(k) for k in _WRITE_PERMISSIONS):
        raise RepoError(
            403,
            f"Sua conta do GitHub não tem permissão de escrita em {full_name}. "
            "A esteira precisa enviar branches e abrir PRs.",
        )
    info = {
        "full_name": full_name,
        "slug": full_name.lower(),
        "url": "https://github.com/" + full_name,
        "default_branch": data.get("default_branch") or "main",
    }
    return info, data


def verify(ref: RepoRef) -> dict:
    """Confere no GitHub se o repositório existe e se a conta do gh pode escrever nele.

    Bloqueante. Devolve ``full_name``, ``slug``, ``url`` e ``default_branch``, sempre com
    o nome devolvido pelo GitHub. Lança ``RepoError`` com o motivo em cada falha.
    """
    info, _ = _fetch_repo(ref)
    return info


def fetch_open_issues(full_name: str, repo_data: dict) -> list[dict]:
    """Issues abertas do repositório (sem PRs, todas as páginas). Bloqueante.

    Issues desativadas (``has_issues`` falso ou HTTP 410) devolvem lista vazia sem erro.
    Qualquer outra falha do GitHub lança ``RepoError`` com uma mensagem clara.
    """
    if repo_data.get("has_issues") is False:
        return []
    owner, _, name = full_name.partition("/")
    code, out = github.list_open_issues(owner, name)
    out = out or ""
    if code != 0:
        if "HTTP 410" in out:
            return []
        raise _classify_failure(RepoRef(owner, name), code, out)
    try:
        return github.parse_issues(out)
    except ValueError:
        raise RepoError(
            502, f"Resposta inesperada do GitHub ao listar as issues de {full_name}.") from None


def _ensure_new(slug: str) -> None:
    """Recusa (409) um repositório que já está cadastrado."""
    existing = database.get_repo_by_slug(slug)
    if existing is not None:
        raise RepoError(409, f"O repositório {existing['full_name']} já está cadastrado.")


def verify_url(url: str) -> dict:
    """Normaliza a URL, recusa duplicados, verifica no GitHub e lista as issues abertas.

    Bloqueante. Devolve o mesmo que ``verify`` mais ``issues``.
    """
    ref = parse_repo_url(url)
    _ensure_new(ref.slug)
    info, data = _fetch_repo(ref)
    _ensure_new(info["slug"])  # o GitHub pode devolver outro nome (repositório renomeado)
    return {**info, "issues": fetch_open_issues(info["full_name"], data)}


# ──────────────────────────── cadastro e edição ────────────────────────────
def _normalize_connection_id(value: Optional[str]) -> Optional[str]:
    """Id de conexão sem espaços; vazio vira ``None``."""
    return (value or "").strip() or None


def issue_task_input(issue: dict, repo: dict, repo_id: int,
                     connection: Optional[dict] = None) -> TaskInput:
    """Tarefa do backlog criada a partir de uma issue, com os padrões do repositório.

    ``repo`` tem o formato da linha de ``database.get_repo``: ``url``, ``base_branch``,
    ``model``, ``effort``, ``checkpoint_enabled``, ``lint_enabled``, ``retry_max``,
    ``cognitive_base_url`` e ``connection_id``. A tarefa nasce incompleta
    (``needs_completion``), com a ``IssueInfo`` completa, e nunca inicia sozinha.

    A conexão padrão do repositório vai para a tarefa, com a cópia do nome e do tipo.
    ``connection`` é essa cópia já lida (``connections.snapshot``); sem ela, a cópia é lida
    aqui. O cadastro passa a cópia pronta porque monta as tarefas dentro da transação do
    banco, onde não pode consultá-lo.
    """
    connection_id = _normalize_connection_id(repo.get("connection_id"))
    if connection is None:
        connection = connections.snapshot(connection_id, strict=False)
    return TaskInput(
        title=issue["title"],
        description=issue["body"],
        repo_url=repo["url"],
        repo_id=repo_id,
        base_branch=repo["base_branch"],
        model=repo["model"],
        effort=repo["effort"],
        cognitive_base_url=repo["cognitive_base_url"],
        settings=TaskSettings(
            checkpoint_enabled=bool(repo["checkpoint_enabled"]),
            lint_enabled=bool(repo["lint_enabled"]),
            retry_max=int(repo["retry_max"]),
        ),
        issue=IssueInfo(
            number=issue["number"],
            url=issue["url"],
            labels=issue["labels"],
            author=issue["author"],
            author_association=issue["author_association"],
            trusted=issue["trusted"],
        ),
        needs_completion=True,
        connection_id=connection_id,
        connection_name=connection.get("connection_name", ""),
        connection_kind=connection.get("connection_kind", ""),
    )


def _split_issues(
    issues: list[dict], req: RepoCreateRequest
) -> tuple[list[dict], list[dict]]:
    """Separa as issues abertas em ``(importadas, ignoradas)``.

    Importadas: as marcadas em ``req.import_issues`` que continuam abertas. Ignoradas:
    só as que foram mostradas ao usuário (``req.offered_issues``) e ficaram desmarcadas.
    Uma issue aberta depois da verificação, que o usuário nunca viu, não entra em
    nenhuma das duas: fica fora de ``repo_issues`` e aparece de novo nas próximas buscas.
    """
    wanted = set(req.import_issues)
    offered = set(req.offered_issues)
    selected = [issue for issue in issues if issue["number"] in wanted]
    ignored = [issue for issue in issues
               if issue["number"] in offered and issue["number"] not in wanted]
    return selected, ignored


def register_records(req: RepoCreateRequest) -> tuple[dict, list[RunContext]]:
    """Verifica e grava o cadastro com as issues importadas, sem publicar nada. Bloqueante.

    Devolve ``(repositório + imported_issues, contextos das runs importadas)``. As issues
    marcadas em ``req.import_issues`` viram tarefas no backlog (sem iniciar, marcadas como
    incompletas). Só as issues mostradas ao usuário (``req.offered_issues``) e desmarcadas
    ficam registradas como ignoradas; uma issue aberta depois da verificação não é
    registrada. Números que não estão abertos são ignorados. Uma falha do GitHub lança
    ``RepoError`` antes de qualquer gravação, e a gravação é uma transação só: nada fica
    pela metade. Os contextos devolvidos ainda não estão na memória nem no quadro: quem
    chama os publica com ``publish_imported`` (no laço de eventos, por causa do SSE).

    A conexão padrão (``req.connection_id``; vazio = sem padrão) precisa existir: senão
    responde 422 antes de consultar o GitHub. As tarefas importadas herdam essa conexão.
    """
    connection_id = _normalize_connection_id(req.connection_id)
    if connection_id is not None:
        connections.validate_id(connection_id)
    info = verify_url(req.url)
    issues = info.pop("issues")
    selected, ignored = _split_issues(issues, req)
    repo_data = {
        "slug": info["slug"],
        "full_name": info["full_name"],
        "url": info["url"],
        "base_branch": req.base_branch.strip() or info["default_branch"],
        "model": req.model,
        "effort": req.effort,
        "checkpoint_enabled": req.checkpoint_enabled,
        "lint_enabled": req.lint_enabled,
        "retry_max": req.retry_max,
        "cognitive_base_url": req.cognitive_base_url.strip(),
        "sync_issues": req.sync_issues,
        "connection_id": connection_id,
    }
    # Lida antes da transação: build_runs roda com o lock do banco e não pode consultá-lo.
    connection = connections.snapshot(connection_id, strict=False)
    ctxs: list[RunContext] = []

    def build_runs(repo_id: int) -> list[tuple[Any, TaskInput]]:
        ctxs.clear()
        for issue in selected:
            ctxs.append(RunContext(issue_task_input(issue, {**repo_data}, repo_id, connection)))
        return [(ctx.run, ctx.task_input) for ctx in ctxs]

    try:
        repo = database.create_repo_with_issues(repo_data, build_runs, ignored)
    except sqlite3.IntegrityError:
        raise RepoError(409, f"O repositório {info['full_name']} já está cadastrado.") from None
    return {**repo, "imported_issues": len(ctxs)}, list(ctxs)


def publish_imported(ctxs: list[RunContext]) -> None:
    """Põe no ar (memória, ``task_input.json`` e quadro) as runs já gravadas no banco.

    Uma falha ao publicar uma run não desfaz o cadastro, que já foi commitado: ela fica
    no log e a run volta na próxima subida do servidor (``restore_runs``).
    """
    for ctx in ctxs:
        try:
            publish_run(ctx)
        except Exception:
            logger.exception("não foi possível publicar a tarefa %s trazida da issue",
                             ctx.run.task_id)


def register(req: RepoCreateRequest) -> dict:
    """Verifica e cadastra o repositório com os padrões informados. Bloqueante.

    Igual a ``register_records`` seguido de ``publish_imported``: as runs importadas só
    entram na memória e no quadro depois do commit. Devolve o repositório gravado mais
    ``imported_issues``. A API usa as duas partes separadas, para publicar os eventos do
    quadro no laço de eventos e não na thread do ``offload``.
    """
    repo, ctxs = register_records(req)
    publish_imported(ctxs)
    return repo


def update_defaults(repo_id: int, req: RepoUpdateRequest) -> dict:
    """Altera os padrões das tarefas novas do repositório (as já criadas não mudam).

    Sem ``sync_issues`` no corpo (None), a opção "Continuar trazendo issues novas"
    mantém o valor atual. Sem ``connection_id`` (None), a conexão padrão também se mantém;
    ``''`` remove o padrão e qualquer outro valor precisa ser uma conexão existente (422).
    """
    if database.get_repo(repo_id) is None:
        raise RepoError(404, "Repositório não encontrado.")
    base_branch = req.base_branch.strip()
    if not base_branch:
        raise RepoError(422, "Informe a branch base.")
    data = req.model_dump()
    if data.get("sync_issues") is None:
        data.pop("sync_issues", None)
    if data.get("connection_id") is None:
        data.pop("connection_id", None)
    else:
        connection_id = _normalize_connection_id(data["connection_id"])
        if connection_id is not None:
            connections.validate_id(connection_id)
        data["connection_id"] = connection_id
    data["base_branch"] = base_branch
    data["cognitive_base_url"] = req.cognitive_base_url.strip()
    updated = database.update_repo_defaults(repo_id, data)
    if updated is None:
        raise RepoError(404, "Repositório não encontrado.")
    return updated


def remove(repo_id: int) -> None:
    """Remove o cadastro; recusa (409) enquanto houver tarefas vinculadas.

    Os registros das issues do repositório saem junto, em ``database.delete_repo``.
    """
    repo = database.get_repo(repo_id)
    if repo is None:
        raise RepoError(404, "Repositório não encontrado.")
    count = database.count_repo_runs(repo_id)
    if count > 0:
        raise RepoError(
            409,
            f"O repositório {repo['full_name']} possui {count} tarefa(s) vinculada(s); "
            "exclua-as antes de removê-lo.",
        )
    database.delete_repo(repo_id)


# ──────────────────────────── vínculo das tarefas ────────────────────────────
def bind_task(req: TaskInputRequest,
              current_connection_id: Optional[str] = None) -> TaskInputRequest:
    """Liga a tarefa a um repositório cadastrado e resolve a conexão de LLM dela.

    Com ``repo_id``, o repositório precisa existir e a URL passa a ser a canônica dele.
    Sem ``repo_id``, vincula pela URL quando ela é de um repositório cadastrado; caso
    contrário a tarefa segue sem vínculo (compatibilidade com o fluxo só por URL).

    Conexão: sem ``connection_id`` no corpo (None ou vazio), vale ``current_connection_id``
    (a conexão atual da tarefa, num PUT) e, na falta dela, a conexão padrão do repositório
    vinculado. O id final precisa ser de uma conexão existente (422).
    """
    repo: Optional[dict] = None
    if req.repo_id is not None:
        repo = database.get_repo(req.repo_id)
        if repo is None:
            raise RepoError(422, "Repositório não cadastrado: escolha um repositório da lista.")
        req = req.model_copy(update={"repo_url": repo["url"]})
    else:
        try:
            ref: Optional[RepoRef] = parse_repo_url(req.repo_url)
        except RepoError:
            ref = None
        if ref is not None:
            repo = database.get_repo_by_slug(ref.slug)
            if repo:
                req = req.model_copy(update={"repo_id": repo["id"]})

    connection_id = _normalize_connection_id(req.connection_id)
    if connection_id is None:
        connection_id = _normalize_connection_id(current_connection_id) or (
            _normalize_connection_id(repo.get("connection_id")) if repo else None)
    if connection_id is not None:
        connections.validate_id(connection_id)
    return req.model_copy(update={"connection_id": connection_id})


# ──────────────────────────── migração das runs antigas ────────────────────────────
def _defaults_from_task_input(task_input: Optional[dict]) -> dict[str, Any]:
    """Padrões de um repositório criado pela migração, tirados da tarefa mais recente."""
    fallback = RepoDefaults()
    if not isinstance(task_input, dict):
        task_input = {}
    task_settings = task_input.get("settings")
    if not isinstance(task_settings, dict):
        task_settings = {}
    try:
        retry_max = int(task_settings.get("retry_max", fallback.retry_max))
    except (TypeError, ValueError):
        retry_max = fallback.retry_max
    return {
        "base_branch": str(task_input.get("base_branch") or "").strip() or "main",
        "model": task_input.get("model") or fallback.model,
        "effort": task_input.get("effort") or fallback.effort,
        "checkpoint_enabled": bool(task_settings.get("checkpoint_enabled", fallback.checkpoint_enabled)),
        "lint_enabled": bool(task_settings.get("lint_enabled", fallback.lint_enabled)),
        "retry_max": min(10, max(1, retry_max)),
        "cognitive_base_url": task_input.get("cognitive_base_url") or fallback.cognitive_base_url,
    }


def migrate_runs() -> int:
    """Vincula as runs sem repositório ao repositório da sua URL. Devolve quantas vinculou.

    Não consulta o GitHub: um repositório ainda não cadastrado é criado com os padrões
    da tarefa mais recente dele. URL inválida mantém a run sem vínculo. Só toca runs
    sem ``repo_id``, então rodar de novo não repete nada.
    """
    linked = 0
    for row in database.runs_without_repo():
        run_id = row["id"]
        try:
            task_input = row.get("task_input")
            raw_url = row.get("repo_url") or (task_input or {}).get("repo_url") or ""
            try:
                ref = parse_repo_url(raw_url)
            except RepoError:
                logger.warning("run %s sem URL de repositório válida (%r); fica sem vínculo",
                               run_id, raw_url)
                continue
            repo = database.get_repo_by_slug(ref.slug)
            if repo is None:
                repo = database.create_repo({
                    "slug": ref.slug,
                    "full_name": ref.full_name,
                    "url": ref.url,
                    **_defaults_from_task_input(task_input),
                })
            if database.link_run_repo(run_id, repo["id"]):
                linked += 1
        except Exception:
            logger.exception("não foi possível vincular a run %s a um repositório", run_id)
    return linked
