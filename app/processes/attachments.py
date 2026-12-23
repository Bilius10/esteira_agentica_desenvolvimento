"""Anexos de contexto enviados com a tarefa (sem LLM e sem estado próprio).

Os arquivos ficam em ``data/runs/<task_id>/attachments/`` e os nomes em
``TaskInput.attachments``. A cada prompt eles são copiados para a pasta de serviço
``.esteira/attachments/`` do workspace, registrada no ``.git/info/exclude``: os agentes
os leem com ``Read`` e eles nunca entram no commit, no PR nem na imagem Docker.

``config.RUNS_DIR`` e ``config.settings`` são lidos na hora da chamada, porque os
testes trocam esses valores.
"""
from __future__ import annotations

import shutil
import unicodedata
from pathlib import Path
from typing import Optional

from app import config

SERVICE_DIR = ".esteira"
WORKSPACE_DIR = ".esteira/attachments"
TEXT_EXTENSIONS = {".md", ".txt", ".html", ".htm", ".json", ".csv", ".xml", ".yaml", ".yml"}

_EXCLUDE_LINE = "/.esteira/"
_MAX_NAME_CHARS = 120
_MAX_EXTENSION_CHARS = 16
_BINARY_PROBE_BYTES = 8000


class AttachmentError(ValueError):
    """Anexo recusado. ``status_code`` é o código HTTP da resposta (400 ou 413)."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


# ──────────────────────────── caminhos ────────────────────────────
def run_dir(task_id: str) -> Path:
    """Pasta persistente dos anexos da run."""
    return config.RUNS_DIR / task_id / "attachments"


def _stored(task_id: str, name: str) -> Optional[Path]:
    """Caminho do anexo dentro de ``run_dir``; None se o nome apontar para fora dela."""
    folder = run_dir(task_id).resolve()
    target = (folder / str(name)).resolve()
    return target if target.parent == folder else None


def size_of(task_id: str, name: str) -> int:
    """Tamanho em bytes do anexo gravado; 0 se ele não existe."""
    path = _stored(task_id, name)
    try:
        return path.stat().st_size if path is not None else 0
    except OSError:
        return 0


def _human_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):g} MB"
    if n >= 1024:
        return f"{n / 1024:g} KB"
    return f"{n} bytes"


# ──────────────────────────── nome do arquivo ────────────────────────────
def _strip_control(text: str) -> str:
    """Remove caracteres de controle e de formatação invisíveis (ex.: inversão de texto)."""
    return "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf"))


def _split(name: str) -> tuple[str, str]:
    """(nome, extensão com o ponto). Extensão longa demais conta como parte do nome."""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or len(ext) > _MAX_EXTENSION_CHARS:
        return name, ""
    return stem, "." + ext


def _limit(name: str) -> str:
    """Corta o nome em ``_MAX_NAME_CHARS`` caracteres, preservando a extensão."""
    if len(name) <= _MAX_NAME_CHARS:
        return name
    stem, ext = _split(name)
    return stem[: _MAX_NAME_CHARS - len(ext)].rstrip() + ext


def _unique(name: str, taken: list[str]) -> str:
    """Gera 'nome (2).ext', 'nome (3).ext'... quando o nome já está em uso."""
    used = {t.casefold() for t in taken}
    if name.casefold() not in used:
        return name
    stem, ext = _split(name)
    counter = 2
    while True:
        suffix = f" ({counter})"
        candidate = stem[: _MAX_NAME_CHARS - len(ext) - len(suffix)].rstrip() + suffix + ext
        if candidate.casefold() not in used:
            return candidate
        counter += 1


def sanitize_name(raw: str, taken: list[str]) -> str:
    """Nome seguro para gravar: só o basename, sem controle, sem oculto e sem duplicata."""
    name = str(raw or "").replace("\\", "/").split("/")[-1]
    name = _strip_control(name).strip()
    if name in ("", ".", ".."):
        raise AttachmentError(f"nome de arquivo inválido: {raw!r}", 400)
    name = name.lstrip(".").strip()
    if not name:
        raise AttachmentError(f"nome de arquivo inválido: {raw!r}", 400)
    return _unique(_limit(name), taken)


# ──────────────────────────── gravação ────────────────────────────
def validate(current: list[str], task_id: str, files: list[tuple[str, bytes]]) -> None:
    """Recusa o envio inteiro se algum limite for ultrapassado."""
    s = config.settings
    if not files:
        raise AttachmentError("nenhum arquivo foi enviado", 400)
    if len(current) + len(files) > s.attachments_max_files:
        raise AttachmentError(
            f"limite de {s.attachments_max_files} anexo(s) por tarefa excedido "
            f"(já há {len(current)} e foram enviados {len(files)})", 400)
    for name, data in files:
        if len(data) > s.attachments_max_file_bytes:
            raise AttachmentError(
                f"o arquivo {name!r} passa do limite de {_human_size(s.attachments_max_file_bytes)} "
                "por anexo", 413)
    existing = sum(size_of(task_id, name) for name in current)
    total = existing + sum(len(data) for _, data in files)
    if total > s.attachments_max_total_bytes:
        raise AttachmentError(
            f"os anexos da tarefa passam do limite total de {_human_size(s.attachments_max_total_bytes)}",
            413)


def save(task_id: str, current: list[str], files: list[tuple[str, bytes]]) -> list[str]:
    """Grava os arquivos com nomes limpos e devolve os nomes novos, na ordem do envio.

    Nada é gravado antes de todos os arquivos (limites e nomes) serem validados.
    """
    validate(current, task_id, files)
    taken = list(current)
    planned: list[tuple[str, bytes]] = []
    for raw, data in files:
        name = sanitize_name(raw, taken)
        taken.append(name)
        planned.append((name, data))
    folder = run_dir(task_id)
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in planned:
        (folder / name).write_bytes(data)
    return [name for name, _ in planned]


def remove(task_id: str, name: str) -> None:
    """Apaga o anexo, se existir. Recusa nomes que apontem para fora de ``run_dir``."""
    path = _stored(task_id, name)
    if path is None:
        raise AttachmentError(f"nome de anexo inválido: {name!r}", 400)
    if path.is_file():
        path.unlink()


# ──────────────────────────── workspace ────────────────────────────
def exclude_service_dir(workspace: Path) -> None:
    """Garante '/.esteira/' no ``.git/info/exclude`` do workspace, sem duplicar a linha."""
    git_dir = Path(workspace) / ".git"
    if not git_dir.is_dir():
        return
    info = git_dir / "info"
    info.mkdir(parents=True, exist_ok=True)
    exclude = info / "exclude"
    text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    if _EXCLUDE_LINE in (line.strip() for line in text.splitlines()):
        return
    if text and not text.endswith("\n"):
        text += "\n"
    exclude.write_text(text + _EXCLUDE_LINE + "\n", encoding="utf-8")


def sync_to_workspace(task_id: str, workspace: Path, names: list[str]) -> list[str]:
    """Recria ``.esteira/attachments`` com os anexos e devolve os caminhos relativos copiados.

    Os nomes que não existem mais em disco são ignorados.
    """
    workspace = Path(workspace)
    exclude_service_dir(workspace)
    target = workspace / WORKSPACE_DIR
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for name in names:
        source = _stored(task_id, name)
        if source is None or not source.is_file():
            continue
        shutil.copy2(source, target / source.name)
        copied.append(f"{WORKSPACE_DIR}/{source.name}")
    return copied


def remove_from_workspace(workspace: Optional[Path]) -> None:
    """Apaga a pasta de serviço do workspace (ex.: antes de um ``docker build``)."""
    if workspace:
        shutil.rmtree(Path(workspace) / SERVICE_DIR, ignore_errors=True)


# ──────────────────────────── leitura para os prompts ────────────────────────────
def read_text(task_id: str, name: str, max_chars: int) -> Optional[str]:
    """Conteúdo de um anexo de texto, cortado em ``max_chars``; None para binários."""
    path = _stored(task_id, name)
    if path is None or path.suffix.lower() not in TEXT_EXTENSIONS:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:_BINARY_PROBE_BYTES]:
        return None
    text = data.decode("utf-8", errors="replace")
    if len(text) > max_chars:
        text = text[:max(0, max_chars)] + "\n... (truncado)"
    return text
