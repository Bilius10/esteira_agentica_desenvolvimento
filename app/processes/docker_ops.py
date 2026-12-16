"""Operações Docker determinísticas via subprocess."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Optional


def run_cmd(args: list[str], cwd: Optional[Path] = None, timeout: int = 600) -> tuple[int, str]:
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


def docker_available() -> bool:
    return shutil.which("docker") is not None


def has_dockerfile(repo: Path) -> bool:
    return (repo / "Dockerfile").exists() or (repo / "dockerfile").exists()


def build(repo: Path, tag: str, target: Optional[str] = None) -> tuple[bool, str]:
    args = ["docker", "build", "-t", tag]
    if target:
        args += ["--target", target]
    args.append(".")
    code, out = run_cmd(args, cwd=repo, timeout=600)
    return code == 0, out


def run_in_container(tag: str, cmd: list[str], cwd: str = "/app",
                     mount: Optional[Path] = None,
                     timeout: int = 900) -> tuple[int, str]:
    args = ["docker", "run", "--rm", "-w", cwd]
    if mount:
        args += ["-v", f"{mount}:/workspace"]
    args.append(tag)
    args += cmd
    return run_cmd(args, timeout=timeout)


def cleanup(task_id: str) -> None:
    tag = f"esteira-{task_id[:12]}"
    run_cmd(["docker", "rmi", "-f", tag], timeout=30)
    run_cmd(["docker", "rmi", "-f", f"{tag}-build"], timeout=30)
