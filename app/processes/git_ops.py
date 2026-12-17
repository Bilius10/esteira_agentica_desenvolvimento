"""Operações git determinísticas via subprocess.

Usadas pelos passos de processo (criar branch, commit, push). Todas retornam
``(ok, output)`` e nunca lançam para o chamador decidir o fluxo.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional


def run_cmd(args: list[str], cwd: Optional[Path] = None, timeout: int = 300) -> tuple[int, str]:
    """Executa um comando e retorna (returncode, stdout+stderr)."""
    try:
        proc = subprocess.run(
            args, cwd=str(cwd) if cwd else None,
            capture_output=True, text=True, timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except FileNotFoundError:
        return 127, f"comando não encontrado: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"timeout após {timeout}s: {' '.join(args)}"


def normalize_repo_url(url: str) -> str:
    """Normaliza 'github.com/owner/repo' para uma URL https clonável."""
    url = url.strip()
    if url.startswith("http://") or url.startswith("https://") or url.startswith("git@"):
        return url
    return "https://" + url.lstrip("/")


def clone(repo_url: str, dest: Path) -> tuple[bool, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return True, f"workspace já existe em {dest}"
    code, out = run_cmd(["git", "clone", "--depth", "50", normalize_repo_url(repo_url), str(dest)])
    return code == 0, out


def checkout_new_branch(repo: Path, branch: str) -> tuple[str, str]:
    """Cria a branch. Retorna (status, output): created | already_exists | error."""
    code, out = run_cmd(["git", "-C", str(repo), "rev-parse", "--verify", branch])
    if code == 0:
        return "already_exists", f"branch {branch} já existe"
    code, out = run_cmd(["git", "-C", str(repo), "checkout", "-b", branch])
    return ("created" if code == 0 else "error"), out


def current_branch(repo: Path) -> str:
    _, out = run_cmd(["git", "-C", str(repo), "branch", "--show-current"])
    return out.strip()


def add_commit(repo: Path, files: list[str], message: str) -> tuple[bool, str]:
    if files:
        run_cmd(["git", "-C", str(repo), "add", *files])
    else:
        run_cmd(["git", "-C", str(repo), "add", "-A"])
    code, out = run_cmd(["git", "-C", str(repo), "commit", "-m", message])
    return code == 0, out


def push(repo: Path, branch: str) -> tuple[bool, str]:
    # --force-with-lease: sobrescreve o remoto somente se ninguém mais pusou depois
    # do último fetch; seguro para branches exclusivas da esteira que podem já existir
    # de execuções anteriores da pipeline.
    code, out = run_cmd(["git", "-C", str(repo), "push", "--force-with-lease", "-u", "origin", branch])
    return code == 0, out


def head_sha(repo: Path) -> str:
    _, out = run_cmd(["git", "-C", str(repo), "rev-parse", "HEAD"])
    return out.strip()[:40]


def diff(repo: Path, staged: bool = False) -> str:
    args = ["git", "-C", str(repo), "diff"]
    if staged:
        args.append("--cached")
    _, out = run_cmd(args)
    return out
