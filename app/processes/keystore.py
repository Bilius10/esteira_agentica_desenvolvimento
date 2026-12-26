"""Guarda das chaves das conexões de LLM, fora do banco e do repositório.

Cada conexão tem no máximo um arquivo, ``<uuid>``, na pasta de chaves (``settings.keys_dir``,
variável ``ESTEIRA_KEYS_DIR``; padrão ``~/.config/esteira/chaves``). Regras:

* a pasta só é criada quando a primeira chave é gravada, com permissão 0700 (corrigida também
  quando já existia). O arquivo nasce 0600, antes de receber qualquer conteúdo. No Windows não
  há ``chmod``: vale a proteção da pasta do usuário;
* a gravação é atômica: um temporário de nome único na mesma pasta, ``fsync`` e ``os.replace``
  sobre o arquivo final. Uma falha no meio apaga o temporário;
* o identificador precisa ser um uuid na forma canônica. Qualquer outro valor é recusado antes
  de montar o caminho, o que impede path traversal;
* a pasta pode ser compartilhada com outras instalações: o código só toca o arquivo do próprio
  uuid e nunca lista a pasta (nada de listdir, scandir, glob, iterdir ou rmtree);
* a chave nunca vai para log nem para as mensagens de erro.

O sufixo mostrado na tela (os 4 últimos caracteres) não fica no banco: ele é lido do arquivo na
hora de montar a resposta (``suffix``).
"""
from __future__ import annotations

import contextlib
import os
import uuid
from pathlib import Path
from typing import Optional

from app import config

_IS_WINDOWS = os.name == "nt"

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_SUFFIX_CHARS = 4
_INVALID_ID = "identificador de conexão inválido"


class KeyStoreError(Exception):
    """Falha ao ler, gravar ou apagar uma chave. A mensagem nunca traz a chave."""


def keys_dir() -> Path:
    """Pasta das chaves, lida da configuração a cada chamada."""
    return Path(config.settings.keys_dir).expanduser()


def _key_path(connection_id: str) -> Path:
    """Caminho do arquivo da chave; ``KeyStoreError`` se o id não é um uuid canônico."""
    if not isinstance(connection_id, str):
        raise KeyStoreError(_INVALID_ID)
    try:
        parsed = uuid.UUID(connection_id)
    except (ValueError, TypeError, AttributeError):
        raise KeyStoreError(_INVALID_ID) from None
    if str(parsed) != connection_id.lower():
        raise KeyStoreError(_INVALID_ID)
    return keys_dir() / str(parsed)


def _ensure_dir(directory: Path) -> None:
    """Cria a pasta com 0700 e, fora do Windows, corrige a permissão de uma pasta antiga."""
    directory.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
    if not _IS_WINDOWS:
        os.chmod(directory, _DIR_MODE)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def save(connection_id: str, key: str) -> None:
    """Grava (ou substitui) a chave da conexão de forma atômica."""
    final = _key_path(connection_id)
    directory = final.parent
    tmp = directory / f".{final.name}.{uuid.uuid4().hex}.tmp"
    try:
        _ensure_dir(directory)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(tmp, flags, _FILE_MODE)  # nasce 0600, antes de qualquer conteúdo
        try:
            _write_all(fd, key.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, final)
        if not _IS_WINDOWS:
            os.chmod(final, _FILE_MODE)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise KeyStoreError("não foi possível gravar a chave da conexão") from None


def load(connection_id: str) -> Optional[str]:
    """Chave da conexão sem as quebras de linha das pontas, ou ``None`` sem arquivo."""
    path = _key_path(connection_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        raise KeyStoreError("não foi possível ler a chave da conexão") from None
    return text.strip("\r\n")


def has_key(connection_id: str) -> bool:
    """A conexão tem uma chave gravada (e não vazia)?"""
    return bool(load(connection_id))


def suffix(connection_id: str) -> str:
    """Os 4 últimos caracteres da chave, lidos do arquivo; vazio quando não há chave."""
    key = load(connection_id)
    return key[-_SUFFIX_CHARS:] if key else ""


def delete(connection_id: str) -> None:
    """Apaga só o arquivo da chave desta conexão; não falha se ele não existir."""
    path = _key_path(connection_id)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        raise KeyStoreError("não foi possível apagar a chave da conexão") from None
