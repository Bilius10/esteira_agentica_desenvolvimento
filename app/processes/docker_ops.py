"""Operações Docker determinísticas via subprocess.

Cada run tem uma imagem, com as ferramentas de build e teste do projeto. Os comandos
escolhidos pelo Coder rodam sempre dentro dela, nunca direto na máquina do usuário.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
from pathlib import Path
from typing import Optional

from app.processes.runner import run_cmd

# Códigos do ``docker run`` quando o comando nem chegou a executar.
NOT_EXECUTED = (125, 126, 127)

# Arquivos que definem o conteúdo da imagem. Maven e Gradle baixam dependências na execução.
_IMAGE_SOURCES = (
    "Dockerfile", "dockerfile", ".dockerignore",
    "requirements*.txt", "pyproject.toml", "poetry.lock", "uv.lock", "Pipfile", "Pipfile.lock",
    "setup.py", "setup.cfg", "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "go.mod", "go.sum", "Cargo.toml", "Cargo.lock",
)


def docker_available() -> bool:
    return shutil.which("docker") is not None


def _dockerfile(repo: Path) -> Optional[Path]:
    return next((repo / n for n in ("Dockerfile", "dockerfile") if (repo / n).is_file()), None)


def has_dockerfile(repo: Path) -> bool:
    return _dockerfile(repo) is not None


def has_build_stage(repo: Path) -> bool:
    """O Dockerfile tem um stage chamado ``build`` (com as ferramentas de compilação)?"""
    path = _dockerfile(repo)
    text = path.read_text(encoding="utf-8", errors="replace") if path else ""
    return re.search(r"^\s*FROM\s+.+\s+AS\s+build\s*$", text, re.IGNORECASE | re.MULTILINE) is not None


def image_tag(task_id: str) -> str:
    return f"esteira-{task_id[:12]}"


def sources_hash(repo: Path) -> str:
    """Muda quando muda algo que exige reconstruir a imagem."""
    digest = hashlib.sha256()
    for pattern in _IMAGE_SOURCES:
        for path in sorted([*repo.glob(pattern), *repo.glob(f"*/{pattern}")]):
            if path.is_file() and "node_modules" not in path.parts:
                digest.update(str(path.relative_to(repo)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def _image_id(tag: str) -> str:
    code, out = run_cmd(["docker", "image", "inspect", "--format", "{{.Id}}", tag], timeout=30)
    return out.strip() if code == 0 else ""


def image_exists(tag: str) -> bool:
    return bool(_image_id(tag))


def build(repo: Path, tag: str, target: Optional[str] = None) -> tuple[bool, str]:
    previous = _image_id(tag)
    args = ["docker", "build", "-t", tag]
    if target:
        args += ["--target", target]
    code, out = run_cmd([*args, "."], cwd=repo, timeout=600)
    if code == 0 and previous and previous != _image_id(tag):
        run_cmd(["docker", "rmi", previous], timeout=30)
    return code == 0, out


def run_in_container(tag: str, cmd: list[str], mount: Path, timeout: int = 900) -> tuple[int, str]:
    """Roda ``cmd`` com o repositório em ``/workspace``."""
    # --init repassa o sinal de parada: interromper a run encerra também o container.
    # --entrypoint evita que o comando vire argumento do servidor definido na imagem.
    result = run_cmd([
        "docker", "run", "--rm", "--init", "-w", "/workspace", "-v", f"{mount}:/workspace",
        "--entrypoint", cmd[0], tag, *cmd[1:],
    ], timeout=timeout)
    reclaim(tag, mount)
    return result


def reclaim(tag: str, mount: Path) -> None:
    """Devolve ao usuário os arquivos que o container criou como root."""
    if os.getuid() == 0:
        return
    run_cmd(["docker", "run", "--rm", "-v", f"{mount}:/workspace", "--entrypoint", "chown",
             tag, "-R", f"{os.getuid()}:{os.getgid()}", "/workspace"], timeout=120)


def remove_images(task_id: str) -> None:
    tag = image_tag(task_id)
    for name in (tag, f"{tag}-build"):  # "-build": imagens de versões anteriores da esteira
        run_cmd(["docker", "rmi", "-f", name], timeout=30)
