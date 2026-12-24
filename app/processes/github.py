"""Operações GitHub via gh CLI: consultar repositórios e issues, abrir PR, ler CI, reviews e
comentários e fechar a issue de origem depois do merge."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Optional

from app.processes.git_ops import branch_exists_on_remote
from app.processes.runner import offload, run_cmd

# Quem pode pedir ajuste no PR. Robôs e desconhecidos comentam em repositórios públicos.
_TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def _gh_path() -> str:
    """Resolve o binário do gh CLI (o PATH de alguns shells não inclui ~/.local/bin)."""
    found = shutil.which("gh")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "gh",
        Path("/usr/bin/gh"),
        Path("/usr/local/bin/gh"),
    ):
        if cand.exists():
            return str(cand)
    return "gh"  # fallback: deixa o erro aparecer na saída do run_cmd


def _gh(repo: Path, *args: str) -> tuple[int, str]:
    return run_cmd([_gh_path(), *args], cwd=repo)


# ──────────────────────────── consultar repositório ────────────────────────────
def repo_api(owner: str, name: str) -> tuple[int, str]:
    """Consulta ``repos/<dono>/<repo>`` na API do GitHub. Retorna (código, saída).

    Roda sem clone (``cwd=None``) e com dono e nome explícitos, sem os placeholders
    ``{owner}/{repo}`` do gh, que dependem de um repositório local.
    """
    return run_cmd([_gh_path(), "api", f"repos/{owner}/{name}"], cwd=None, timeout=30)


# ──────────────────────────── issues abertas ────────────────────────────
# Uma issue por linha. O endpoint de issues também devolve PRs: ``pull_request`` marca
# quais são, para descartá-los.
_ISSUES_JQ = (
    '.[] | {number, title, body, html_url, author_association, login: .user.login,'
    ' labels: [.labels[]? | if type == "object" then .name else . end],'
    ' pull_request: has("pull_request")} | tojson'
)
_GITHUB_URL_PREFIX = "https://github.com/"


def list_open_issues(owner: str, name: str) -> tuple[int, str]:
    """Lista as issues abertas de ``<dono>/<repo>``, todas as páginas. Retorna (código, saída).

    Como ``repo_api``: sem clone e com dono e nome explícitos. A saída tem uma issue
    (ou PR) por linha, em JSON; quem interpreta é ``parse_issues``.
    """
    return run_cmd(
        [_gh_path(), "api", "--paginate",
         f"repos/{owner}/{name}/issues?state=open&per_page=100", "--jq", _ISSUES_JQ],
        cwd=None, timeout=60,
    )


def is_trusted_association(value: str) -> bool:
    """O autor é dono, membro ou colaborador do repositório (mesma regra dos comentários de PR)."""
    return value in _TRUSTED_ASSOCIATIONS


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _parse_issue_line(line: str) -> dict:
    """Uma linha da saída do jq. Lança ``ValueError`` se ela não for uma issue válida."""
    try:
        raw = json.loads(line)
    except json.JSONDecodeError:
        raise ValueError("linha que não é JSON na lista de issues") from None
    number = raw.get("number") if isinstance(raw, dict) else None
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("issue sem número válido na lista de issues")
    return raw


def parse_issues(out: str) -> list[dict]:
    """Interpreta a saída de ``list_open_issues``: descarta PRs, ordena e remove repetidas.

    Cada issue traz ``number``, ``title``, ``body``, ``url`` (só se for um link
    ``https://github.com/``), ``labels``, ``author``, ``author_association`` e
    ``trusted``. JSON inválido ou item sem número inteiro lança ``ValueError``.
    """
    issues: dict[int, dict] = {}
    for line in (out or "").splitlines():
        if not line.strip():
            continue
        raw = _parse_issue_line(line)
        number = raw["number"]
        if raw.get("pull_request") or number in issues:
            continue
        url = _text(raw.get("html_url"))
        labels = raw.get("labels")
        association = _text(raw.get("author_association"))
        issues[number] = {
            "number": number,
            "title": _text(raw.get("title")).strip() or f"Issue #{number}",
            "body": _text(raw.get("body")),
            "url": url if url.startswith(_GITHUB_URL_PREFIX) else "",
            "labels": [label for label in labels if isinstance(label, str)]
            if isinstance(labels, list) else [],
            "author": _text(raw.get("login")),
            "author_association": association,
            "trusted": is_trusted_association(association),
        }
    return [issues[number] for number in sorted(issues)]


# ──────────────────────────── abrir e mesclar ────────────────────────────
def create_pr(repo: Path, title: str, body: str, base: str, head: str) -> tuple[bool, str]:
    """Cria o PR. Retorna (ok, url_ou_erro).

    "already exists" é sucesso: o PR foi criado numa tentativa cuja resposta se perdeu.
    """
    code, out = _gh(repo, "pr", "create", "--title", title, "--body", body,
                    "--base", base, "--head", head)
    url = re.search(r"https://github\.com/\S+/pull/\d+", out)
    if url and (code == 0 or "already exists" in out.lower()):
        return True, url.group(0)
    return False, out.strip()


_PR_RACE_PATTERNS = ("head sha can't be blank", "base sha can't be blank",
                     "base ref must be a branch", "no commits between")


def _is_race_condition_error(msg: str) -> bool:
    low = msg.lower()
    return any(p in low for p in _PR_RACE_PATTERNS)


async def create_pr_with_retry(
    repo: Path, title: str, body: str, base: str, head: str,
    *, max_attempts: int = 4, wait_s: float = 5.0,
    on_retry: Optional[Callable[[int, int, float], None]] = None,
) -> tuple[bool, str]:
    """Cria PR com retry para race conditions pós-push do GitHub."""
    if not await offload(branch_exists_on_remote, repo, head):
        return False, f"branch '{head}' não encontrada no remoto após push"
    for attempt in range(1, max_attempts + 1):
        ok, out = await offload(create_pr, repo, title, body, base, head)
        if ok or attempt >= max_attempts or not _is_race_condition_error(out):
            return ok, out
        if on_retry:
            on_retry(attempt, max_attempts, wait_s)
        await asyncio.sleep(wait_s)
    return False, "número de tentativas inválido"


def pr_number_from_url(url: str) -> int:
    m = re.search(r"/pull/(\d+)", url)
    return int(m.group(1)) if m else 0


def merge_pr(repo: Path, pr_number: int) -> tuple[bool, str]:
    """Mescla o PR via gh (merge commit). Retorna (ok, saída/erro)."""
    code, out = _gh(repo, "pr", "merge", str(pr_number), "--merge")
    return code == 0, out.strip()


# ──────────────────────────── issue de origem ────────────────────────────
def default_branch(repo: Path) -> Optional[str]:
    """Nome da branch padrão do repositório no GitHub. None se a consulta falhar."""
    code, out = _gh(repo, "repo", "view", "--json", "defaultBranchRef",
                    "--jq", ".defaultBranchRef.name")
    name = (out or "").strip()
    if code != 0 or not name:
        return None
    return name


def issue_state(repo: Path, number: int) -> Optional[str]:
    """Estado da issue no GitHub (``OPEN`` ou ``CLOSED``). None se a consulta falhar."""
    code, out = _gh(repo, "issue", "view", str(number), "--json", "state")
    if code != 0:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    state = data.get("state") if isinstance(data, dict) else None
    if not isinstance(state, str) or not state.strip():
        return None
    return state.strip().upper()


def close_issue(repo: Path, number: int, comment: str = "") -> tuple[bool, str]:
    """Fecha a issue, com um comentário quando ``comment`` não é vazio. Retorna (ok, saída)."""
    args = ["issue", "close", str(number)]
    if comment:
        args += ["--comment", comment]
    code, out = _gh(repo, *args)
    return code == 0, out.strip()


# ──────────────────────────── acompanhar ────────────────────────────
def checks_status(repo: Path, pr_number: int) -> Optional[list[dict]]:
    """Checks de CI do PR. Lista vazia = o repositório não tem CI; None = consulta falhou."""
    code, out = _gh(repo, "pr", "checks", str(pr_number), "--json", "name,state,bucket,link")
    if code != 0:
        return [] if "no checks reported" in out.lower() else None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _entry(raw: dict[str, Any], pr_author: str) -> dict[str, Any]:
    author = raw.get("author") or {}
    login = author.get("login", "")
    trusted = raw.get("authorAssociation") in _TRUSTED_ASSOCIATIONS or (bool(login) and login == pr_author)
    return {
        "id": str(raw.get("id", "")),
        "state": raw.get("state", ""),
        "body": raw.get("body") or "",
        "trusted": trusted and not author.get("is_bot"),
    }


_INLINE_JQ = (
    ".[] | {id, path, line: (.line // .original_line), body, state: \"\","
    " authorAssociation: .author_association,"
    " author: {login: .user.login, is_bot: (.user.type == \"Bot\")}} | tojson"
)


def _inline_comments(repo: Path, pr_number: int, pr_author: str) -> Optional[list[dict]]:
    """Comentários feitos em linhas do diff; ``gh pr view`` não os devolve."""
    code, out = _gh(repo, "api", "--paginate",
                    f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/comments?per_page=100",
                    "--jq", _INLINE_JQ)
    if code != 0:
        return None
    try:
        rows = [json.loads(line) for line in out.splitlines() if line.strip()]
    except json.JSONDecodeError:
        return None
    return [{**_entry(r, pr_author), "path": r["path"], "line": r.get("line")} for r in rows]


def review_decision(repo: Path, pr_number: int) -> Optional[dict]:
    """Situação do PR: ``state``, ``decision``, ``reviews``, ``comments`` e ``inline``.

    Retorna None se qualquer consulta falhar: uma leitura parcial faria a esteira
    tratar um pedido incompleto como se fosse tudo o que foi dito.
    """
    code, out = _gh(repo, "pr", "view", str(pr_number), "--json",
                    "reviewDecision,state,reviews,comments,author")
    if code != 0:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    pr_author = (data.get("author") or {}).get("login", "")
    inline = _inline_comments(repo, pr_number, pr_author)
    if inline is None:
        return None
    return {
        "decision": data.get("reviewDecision") or "",
        "state": data.get("state") or "",
        "reviews": [_entry(r, pr_author) for r in data.get("reviews") or []],
        "comments": [_entry(c, pr_author) for c in data.get("comments") or []],
        "inline": inline,
    }
