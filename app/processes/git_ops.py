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


def clone(repo_url: str, dest: Path, branch: Optional[str] = None) -> tuple[bool, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return True, f"workspace já existe em {dest}"
    cmd = ["git", "clone", "--depth", "50"]
    if branch:
        cmd += ["--branch", branch]
    cmd += [normalize_repo_url(repo_url), str(dest)]
    code, out = run_cmd(cmd)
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


def branch_exists_on_remote(repo: Path, branch: str) -> bool:
    code, out = run_cmd(["git", "-C", str(repo), "ls-remote", "--heads", "origin", branch])
    return code == 0 and branch in out


def push(repo: Path, branch: str) -> tuple[bool, str]:
    if branch_exists_on_remote(repo, branch):
        run_cmd(["git", "-C", str(repo), "fetch", "origin", branch])
        _, remote_sha = run_cmd(["git", "-C", str(repo), "rev-parse", "FETCH_HEAD"])
        remote_sha = remote_sha.strip()[:40]
        code, out = run_cmd([
            "git", "-C", str(repo), "push",
            f"--force-with-lease={branch}:{remote_sha}",
            "-u", "origin", branch,
        ])
    else:
        code, out = run_cmd(["git", "-C", str(repo), "push", "-u", "origin", branch])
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


def changed_files(repo: Path, base: str) -> list[str]:
    """Todos os arquivos que a branch alterou em relação à base remota."""
    code, out = run_cmd(["git", "-C", str(repo), "-c", "core.quotepath=false",
                         "diff", "--name-only", f"origin/{base}"])
    return [line for line in out.splitlines() if line.strip()] if code == 0 else []


def workspace_tree(repo: Path, max_depth: int = 4, max_entries: int = 300) -> str:
    """Árvore de diretórios do workspace, excluindo ruído (.git, node_modules, etc.)."""
    _EXCLUDE = {
        ".git", "node_modules", "__pycache__", ".mvn", "target", "build",
        "dist", ".gradle", ".idea", ".vscode", ".settings", "venv", ".venv",
        ".pytest_cache", ".mypy_cache", ".tox", "coverage", ".nyc_output",
    }
    lines: list[str] = []

    def _walk(path: Path, prefix: str, depth: int) -> None:
        if depth > max_depth or len(lines) >= max_entries:
            return
        try:
            entries = sorted(path.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        except (PermissionError, OSError):
            return
        for entry in entries:
            if len(lines) >= max_entries:
                lines.append(f"{prefix}... (truncado)")
                return
            if entry.is_dir():
                if entry.name in _EXCLUDE:
                    continue
                lines.append(f"{prefix}{entry.name}/")
                _walk(entry, prefix + "  ", depth + 1)
            else:
                lines.append(f"{prefix}{entry.name}")

    _walk(repo, "", 0)
    return "\n".join(lines) if lines else "(repositório vazio ou inacessível)"

def read_key_files(repo: Path, max_total_chars: int = 15000) -> str:
    """Lê conteúdo de arquivos-chave do repo (README, configs, entry points).
    Retorna blocos formatados com path + conteúdo, limitado por tamanho total."""
    _PRIORITY = [
        "README.md", "readme.md", "README.rst",
        "package.json", "pyproject.toml", "setup.py", "setup.cfg",
        "requirements.txt", "Cargo.toml", "go.mod", "pom.xml", "build.gradle",
        "Makefile", "Dockerfile", "docker-compose.yml",
        ".env.example", "tsconfig.json", "vite.config.ts", "webpack.config.js",
    ]
    _ENTRY_PATTERNS = [
        "main.py", "app.py", "server.py", "index.ts", "index.js",
        "main.go", "main.rs", "Main.java", "Program.cs",
        "urls.py", "routes.py", "router.py",
    ]
    _TEXT_EXT = {
        ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".cs",
        ".rb", ".php", ".swift", ".kt", ".scala", ".ex", ".exs",
        ".json", ".toml", ".yaml", ".yml", ".xml", ".cfg", ".ini",
        ".md", ".rst", ".txt", ".html", ".css", ".scss",
        ".sh", ".bash", ".zsh", ".fish", ".ps1",
        ".sql", ".graphql", ".proto",
        ".env", ".gitignore", ".dockerignore",
    }

    files_to_read: list[Path] = []

    # Priority files first
    for name in _PRIORITY:
        p = repo / name
        if p.exists() and p.is_file():
            files_to_read.append(p)

    # Entry point patterns (search top-level and src/)
    for pattern in _ENTRY_PATTERNS:
        for search_dir in [repo, repo / "src", repo / "app", repo / "lib"]:
            p = search_dir / pattern
            if p.exists() and p.is_file() and p not in files_to_read:
                files_to_read.append(p)

    total = 0
    blocks: list[str] = []
    for fp in files_to_read:
        if total >= max_total_chars:
            break
        if fp.suffix not in _TEXT_EXT and fp.name not in {n for n in _PRIORITY}:
            continue
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
            if len(content) > 3000:
                content = content[:3000] + "\n... (truncado)"
            rel = str(fp.relative_to(repo))
            block = f"### {rel}\n```\n{content}\n```"
            total += len(block)
            blocks.append(block)
        except (PermissionError, OSError, UnicodeDecodeError):
            continue

    return "\n\n".join(blocks) if blocks else ""


def read_changed_files(repo: Path, changed_files: list[str], max_total_chars: int = 20000) -> str:
    """Lê conteúdo dos arquivos alterados pelo Coder, retorna blocos formatados."""
    _TEXT_EXT = {
        ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".cs",
        ".rb", ".php", ".swift", ".kt", ".scala", ".ex", ".exs",
        ".json", ".toml", ".yaml", ".yml", ".xml", ".cfg", ".ini",
        ".md", ".rst", ".txt", ".html", ".css", ".scss",
        ".sh", ".bash", ".sql", ".graphql", ".proto",
    }
    total = 0
    blocks: list[str] = []
    for rel_path in changed_files:
        if total >= max_total_chars:
            blocks.append(f"... ({len(changed_files) - len(blocks)} arquivos restantes truncados)")
            break
        fp = repo / rel_path
        if not fp.exists() or not fp.is_file():
            continue
        if fp.suffix not in _TEXT_EXT:
            continue
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
            if len(content) > 5000:
                content = content[:5000] + "\n... (truncado)"
            block = f"### {rel_path}\n```\n{content}\n```"
            total += len(block)
            blocks.append(block)
        except (PermissionError, OSError, UnicodeDecodeError):
            continue

    return "\n\n".join(blocks) if blocks else ""



def read_workspace_files(repo: Path, paths: list[str], max_total_chars: int = 50000) -> str:
    """Lê o conteúdo dos arquivos listados no workspace."""
    sections: list[str] = []
    total = 0
    for p in paths:
        fp = repo / p
        if not fp.exists() or not fp.is_file():
            continue
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
        except (PermissionError, OSError):
            continue
        if total + len(content) > max_total_chars:
            sections.append(f"### {p}\n(truncado — limite de caracteres atingido)")
            break
        sections.append(f"### {p}\n```\n{content}\n```")
        total += len(content)
    return "\n\n".join(sections) if sections else ""
