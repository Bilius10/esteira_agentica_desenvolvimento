"""Operações GitHub via gh CLI / API (push + PR + checks de CI)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from app.processes.git_ops import run_cmd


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
        ["gh", "pr", "create", "--title", title, "--body", body,
         "--base", base, "--head", head],
        cwd=repo,
    )
    if code == 0:
        m = re.search(r"https://github\.com/\S+/pull/\d+", out)
        return True, (m.group(0) if m else out.strip())
    return False, out.strip()


def pr_number_from_url(url: str) -> int:
    m = re.search(r"/pull/(\d+)", url)
    return int(m.group(1)) if m else 0


def checks_status(repo: Path, pr_number: int) -> Optional[list[dict]]:
    """Lê os checks de CI do PR via gh (JSON)."""
    code, out = run_cmd(
        ["gh", "pr", "checks", str(pr_number), "--json",
         "name,state,bucket,link,completedAt,startedAt"],
        cwd=repo,
    )
    if code != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None
