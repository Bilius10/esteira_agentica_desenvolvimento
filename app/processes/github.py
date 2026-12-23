"""Operações GitHub via gh CLI: consultar repositórios, abrir PR, ler CI, reviews e comentários."""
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
