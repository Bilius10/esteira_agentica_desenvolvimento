"""Operações GitHub via gh CLI / API (push + PR + checks de CI)."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import Callable, Optional

from app.processes.git_ops import branch_exists_on_remote, run_cmd
from app.processes.runner import offload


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


def owner_repo(repo_url: str) -> tuple[str, str]:
    """Extrai (owner, repo) de uma URL do GitHub."""
    m = re.search(r"github\.com[/:]([^/]+)/([^/.]+)", repo_url)
    if m:
        return m.group(1), m.group(2)
    parts = repo_url.rstrip("/").split("/")
    return (parts[-2] if len(parts) >= 2 else "owner"), (parts[-1].replace(".git", "") if parts else "repo")


def create_pr(repo: Path, title: str, body: str, base: str, head: str) -> tuple[bool, str]:
    """Cria o PR via gh. Retorna (ok, url_ou_erro)."""
    code, out = run_cmd(
        [_gh_path(), "pr", "create", "--title", title, "--body", body,
         "--base", base, "--head", head],
        cwd=repo,
    )
    if code == 0:
        m = re.search(r"https://github\.com/\S+/pull/\d+", out)
        return True, (m.group(0) if m else out.strip())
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


def pr_number_from_url(url: str) -> int:
    m = re.search(r"/pull/(\d+)", url)
    return int(m.group(1)) if m else 0


def checks_status(repo: Path, pr_number: int) -> Optional[list[dict]]:
    """Lê os checks de CI do PR via gh (JSON)."""
    code, out = run_cmd(
        [_gh_path(), "pr", "checks", str(pr_number), "--json",
         "name,state,bucket,link,completedAt,startedAt"],
        cwd=repo,
    )
    if code != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def review_decision(repo: Path, pr_number: int) -> Optional[dict]:
    """Lê a decisão de review do PR via gh.

    Retorna ``{"decision": "APPROVED"|"CHANGES_REQUESTED"|"REVIEW_REQUIRED"|"",
    "state": ..., "reviews": [...], "comments": [...]}`` ou None em erro.
    """
    code, out = run_cmd(
        [_gh_path(), "pr", "view", str(pr_number), "--json",
         "reviewDecision,state,reviews,comments"],
        cwd=repo,
    )
    if code != 0:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    reviews = [
        {
            "author": (r.get("author") or {}).get("login", ""),
            "state": r.get("state", ""),
            "body": r.get("body", ""),
        }
        for r in (data.get("reviews") or [])
    ]
    comments = [
        {
            "author": (c.get("author") or {}).get("login", ""),
            "body": c.get("body", ""),
        }
        for c in (data.get("comments") or [])
    ]
    return {
        "decision": data.get("reviewDecision") or "",
        "state": data.get("state") or "",
        "reviews": reviews,
        "comments": comments,
    }


def latest_change_request(reviews: list[dict], comments: Optional[list[dict]] = None) -> str:
    """Texto do pedido de ajustes mais recente (review ou comentário com corpo)."""
    for r in reversed(reviews or []):
        if r.get("state") in ("CHANGES_REQUESTED", "COMMENTED") and r.get("body", "").strip():
            return r["body"].strip()
    for c in reversed(comments or []):
        if c.get("body", "").strip():
            return c["body"].strip()
    for r in reversed(reviews or []):
        if r.get("body", "").strip():
            return r["body"].strip()
    return ""


def merge_pr(repo: Path, pr_number: int) -> tuple[bool, str]:
    """Mescla o PR via gh (merge commit). Retorna (ok, saída/erro)."""
    code, out = run_cmd(
        [_gh_path(), "pr", "merge", str(pr_number), "--merge"],
        cwd=repo,
    )
    return code == 0, out.strip()
