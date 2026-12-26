"""Ferramentas de leitura próprias da esteira: Read, Grep e Glob.

As ferramentas não dependem de nenhum provedor de LLM e ficam presas à pasta do workspace
(o repositório clonado). O caminho real é resolvido antes de abrir qualquer arquivo, e são
recusados ``..``, caminho absoluto de fora, symlink para fora (inclusive em pasta
intermediária) e qualquer coisa dentro de ``.git``. Só arquivos comuns são abertos.

Cada ferramenta expõe uma definição neutra (``ToolSpec``: nome, descrição e JSON Schema),
que cada provedor traduz depois para o seu formato, e devolve um ``ToolResult`` com texto e,
para imagens e PDF, os bytes com o media type.

O ponto de entrada é ``run_tool``: roda a ferramenta fora do event loop (``offload``), nunca
lança para o chamador (erros viram texto curto para o modelo) e só propaga o cancelamento.
"""
from __future__ import annotations

import fnmatch
import functools
import itertools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from app.pipeline.llm.base import Activity, ActivityCallback
from app.processes import runner

# ── Limites (constantes do módulo; os testes trocam com monkeypatch) ──
# Caracteres no máximo por resultado devolvido ao modelo.
MAX_RESULT_CHARS = 50_000
# Ocorrências do Grep ou caminhos do Glob no máximo por resultado.
MAX_RESULTS = 250
# Caracteres no máximo por linha (Read e Grep); o resto da linha é cortado.
MAX_LINE_CHARS = 2_000
# Linhas por parte do Read quando o modelo não informa ``limit``.
READ_DEFAULT_LIMIT = 2_000
# Tamanho máximo de imagem ou PDF devolvido como binário.
MAX_BINARY_BYTES = 5 * 1024 * 1024
# Bytes do início do arquivo olhados para detectar binário (byte nulo).
SNIFF_BYTES = 8_192
# Caracteres no máximo do padrão do Grep e do Glob (e do filtro glob do Grep).
MAX_PATTERN_CHARS = 1_000
# Arquivos percorridos no máximo pela alternativa em Python.
MAX_SCANNED_FILES = 50_000
# Arquivos maiores que isso a alternativa em Python pula no Grep.
MAX_GREP_FILE_BYTES = 5 * 1024 * 1024

# Extensões devolvidas como binário, com o media type correspondente.
BINARY_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}

_LINE_CUT = " … [linha cortada]"
_OUTSIDE = "caminho fora do repositório"
_GIT_INTERNAL = "caminho interno do git não é acessível"
_OUTSIDE_DISPLAY = "(caminho fora do repositório)"
# Fim do stderr guardado de cada comando (nunca entra no resultado).
_STDERR_TAIL = 2_048
# Limite de padrões gerados pela expansão de chaves ('{a,b}').
_MAX_BRACE_EXPANSIONS = 256
_TOO_MANY_BRACES = "padrão com alternativas demais"
_GREP_MORE = ("[resultado cortado: mostrando {count} ocorrências; há mais. "
              "Refine o padrão, o path ou o glob.]")
_GREP_INCOMPLETE = ("[busca não concluída: o comando de busca falhou no meio; "
                    "o resultado pode estar incompleto]")
_GLOB_MORE = "[resultado cortado: mostrando {count} caminhos; há mais. Refine o padrão ou o path.]"


@dataclass(frozen=True)
class ToolSpec:
    """Definição neutra de uma ferramenta: nome, descrição e JSON Schema dos parâmetros."""

    name: str
    description: str
    parameters: dict


@dataclass
class ToolResult:
    """Resultado neutro de uma ferramenta.

    ``text`` vai sempre para o modelo. Para imagens e PDF, ``data`` traz os bytes e
    ``media_type`` o tipo. ``is_error`` indica que a ferramenta não pôde atender o pedido.
    """

    text: str
    data: Optional[bytes] = None
    media_type: str = ""
    is_error: bool = False


class _ToolError(Exception):
    """Erro esperado; a mensagem já é o texto curto que vai para o modelo."""


class _Interrupted(Exception):
    """A run foi interrompida enquanto um comando de busca rodava."""


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="Read",
        description=(
            "Lê um arquivo do repositório e devolve as linhas numeradas (formato cat -n). "
            "Arquivos grandes vêm em partes: o aviso no fim diz qual offset e limit pedir para "
            "continuar. Imagens (png, jpg, gif, webp) e PDF voltam como binário."
        ),
        parameters={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": ("Caminho do arquivo, relativo à raiz do repositório ou "
                                    "absoluto dentro dele."),
                },
                "offset": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Linha inicial (a primeira linha é 1).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Quantidade de linhas a ler.",
                },
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        name="Grep",
        description=(
            "Busca uma expressão regular (sintaxe do Python) no conteúdo dos arquivos do "
            "repositório. Devolve as ocorrências no formato 'arquivo:linha: texto'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Expressão regular no padrão do Python.",
                },
                "path": {
                    "type": "string",
                    "description": ("Pasta ou arquivo onde buscar, relativo à raiz do "
                                    "repositório. Vazio busca no repositório inteiro."),
                },
                "glob": {
                    "type": "string",
                    "description": "Filtro de arquivos, como '*.py' ou '**/*.{js,ts}'.",
                },
                "ignore_case": {
                    "type": "boolean",
                    "description": "Ignora maiúsculas e minúsculas.",
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        name="Glob",
        description=(
            "Lista os arquivos do repositório que casam com um padrão de glob, como "
            "'**/*.py' ou 'src/*.{js,ts}'. Devolve caminhos relativos à raiz, em ordem "
            "alfabética."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Padrão de glob relativo ao path.",
                },
                "path": {
                    "type": "string",
                    "description": ("Pasta onde buscar, relativa à raiz do repositório. Vazio "
                                    "busca no repositório inteiro."),
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    ),
)


def get_spec(name: str) -> Optional[ToolSpec]:
    """Devolve a definição da ferramenta pelo nome, ou None se ela não existir."""
    return next((spec for spec in TOOL_SPECS if spec.name == name), None)


# ── Segurança de caminho ─────────────────────────────────────────────
def _has_git(parts: tuple[str, ...]) -> bool:
    return any(part.lower() == ".git" for part in parts)


def _workspace_root(workspace: Optional[Path]) -> Path:
    """Caminho real da pasta do workspace; erro curto se ela não existir."""
    if workspace is None:
        raise _ToolError("workspace indisponível")
    try:
        candidate = Path(workspace)
        is_dir = candidate.is_dir()
    except (TypeError, ValueError, OSError):
        raise _ToolError("workspace indisponível") from None
    if not is_dir:
        raise _ToolError("workspace indisponível")
    return Path(os.path.realpath(candidate))


def _lexical_relative(candidate: Path, root_real: Path, workspace: Any) -> Optional[Path]:
    """Parte de um caminho absoluto relativa ao workspace (sem resolver links)."""
    bases = [root_real]
    try:
        bases.insert(0, Path(workspace).absolute())
    except (TypeError, ValueError, OSError):
        pass
    for base in bases:
        if candidate.is_relative_to(base):
            return candidate.relative_to(base)
    return None


def _resolve(root_real: Path, workspace: Any, raw: str, *, allow_root: bool) -> Path:
    """Resolve ``raw`` dentro do workspace ou levanta ``_ToolError``.

    Recusa ``..``, absoluto de fora, symlink para fora (em qualquer pasta do caminho) e
    ``.git``. A raiz só é aceita com ``allow_root`` (Grep e Glob).
    """
    text = raw.strip()
    if text in ("", "."):
        if allow_root:
            return root_real
        raise _ToolError("informe o caminho do arquivo")
    if "\x00" in text:
        raise _ToolError("caminho inválido")
    candidate = Path(text)
    if ".." in candidate.parts:
        raise _ToolError(_OUTSIDE)
    if candidate.is_absolute():
        lexical = _lexical_relative(candidate, root_real, workspace)
        if lexical is None:
            raise _ToolError(_OUTSIDE)
    else:
        lexical = candidate
    if _has_git(lexical.parts):
        raise _ToolError(_GIT_INTERNAL)
    try:
        resolved = Path(os.path.realpath(root_real / lexical))
    except (OSError, ValueError):
        raise _ToolError("caminho inválido") from None
    if not resolved.is_relative_to(root_real):
        raise _ToolError(_OUTSIDE)
    if _has_git(resolved.relative_to(root_real).parts):
        raise _ToolError(_GIT_INTERNAL)
    if resolved == root_real and not allow_root:
        raise _ToolError("informe o caminho de um arquivo, não a raiz do repositório")
    return resolved


def _inside(root_real: Path, rel: str) -> bool:
    """Se ``rel`` é um arquivo comum dentro do workspace (seguindo links) e fora do .git."""
    try:
        if not rel or "\x00" in rel:
            return False
        candidate = Path(rel)
        if candidate.is_absolute() or ".." in candidate.parts or _has_git(candidate.parts):
            return False
        resolved = Path(os.path.realpath(root_real / candidate))
        if not resolved.is_relative_to(root_real):
            return False
        if _has_git(resolved.relative_to(root_real).parts):
            return False
        return stat.S_ISREG(os.stat(resolved).st_mode)
    except (OSError, ValueError):
        return False


def _display(raw: str, root_real: Path, workspace: Any) -> str:
    """Texto seguro para mensagens: nunca o caminho resolvido nem caminho de fora."""
    text = raw.strip()
    candidate = Path(text)
    if not candidate.is_absolute():
        return text
    lexical = _lexical_relative(candidate, root_real, workspace)
    if lexical is None:
        return _OUTSIDE_DISPLAY
    return lexical.as_posix()


# ── Validação de parâmetros ──────────────────────────────────────────
def _params_dict(params: Any) -> dict:
    if not isinstance(params, dict):
        raise _ToolError("parâmetros inválidos: esperado um objeto")
    return params


def _req_str(params: dict, key: str) -> str:
    value = params.get(key)
    if value is None:
        raise _ToolError(f"parâmetro obrigatório ausente: {key}")
    if not isinstance(value, str):
        raise _ToolError(f"{key} deve ser texto")
    if not value:
        raise _ToolError(f"parâmetro obrigatório ausente: {key}")
    return value


def _opt_str(params: dict, key: str) -> str:
    value = params.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _ToolError(f"{key} deve ser texto")
    return value


def _opt_int(params: dict, key: str, minimum: int, default: int) -> int:
    value = params.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _ToolError(f"{key} deve ser um inteiro >= {minimum}")
    return value


def _opt_bool(params: dict, key: str) -> bool:
    value = params.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise _ToolError(f"{key} deve ser verdadeiro ou falso")
    return value


# ── Read ─────────────────────────────────────────────────────────────
def _open_regular(path: Path, shown: str):
    """Abre sem bloquear (FIFO não trava) e confere de novo que é arquivo comum."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except PermissionError:
        raise _ToolError(f"sem permissão para ler: {shown}") from None
    except FileNotFoundError:
        raise _ToolError(f"arquivo não encontrado: {shown}") from None
    except OSError:
        raise _ToolError(f"não foi possível ler: {shown}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _ToolError(f"não é um arquivo comum: {shown}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _read_binary(handle, size: int, shown: str, media_type: str) -> ToolResult:
    if size > MAX_BINARY_BYTES:
        raise _ToolError(
            f"arquivo grande demais para enviar ({size} bytes; limite {MAX_BINARY_BYTES})")
    data = handle.read(MAX_BINARY_BYTES + 1)
    if len(data) > MAX_BINARY_BYTES:
        raise _ToolError(
            f"arquivo grande demais para enviar ({len(data)} bytes; limite {MAX_BINARY_BYTES})")
    return ToolResult(text=f"{shown} ({media_type}, {len(data)} bytes)", data=data,
                      media_type=media_type)


def _iter_lines(handle):
    """Linhas em bytes, sem carregar linhas enormes: devolve (início da linha, se cortou)."""
    cap = MAX_LINE_CHARS * 4 + 4
    while True:
        chunk = handle.readline(cap)
        if not chunk:
            return
        if chunk.endswith(b"\n") or len(chunk) < cap:
            yield chunk, False
            continue
        while True:
            rest = handle.readline(cap)
            if not rest or rest.endswith(b"\n"):
                break
        yield chunk, True


def _trim_partial_utf8(data: bytes) -> bytes:
    """Tira do fim um caractere UTF-8 incompleto (linha cortada no meio dele)."""
    index = len(data) - 1
    steps = 0
    while index >= 0 and steps < 3 and (data[index] & 0xC0) == 0x80:
        index -= 1
        steps += 1
    if index < 0:
        return data
    lead = data[index]
    if lead & 0xE0 == 0xC0:
        need = 2
    elif lead & 0xF0 == 0xE0:
        need = 3
    elif lead & 0xF8 == 0xF0:
        need = 4
    else:
        need = 1
    if len(data) - index < need:
        return data[:index]
    return data


def _decode_line(chunk: bytes, cut: bool) -> tuple[str, bool]:
    """Texto da linha (cortado em MAX_LINE_CHARS) e se houve troca de bytes inválidos."""
    data = chunk[:-1] if chunk.endswith(b"\n") else chunk
    if data.endswith(b"\r"):
        data = data[:-1]
    if cut:
        data = _trim_partial_utf8(data)
    try:
        text, replaced = data.decode("utf-8"), False
    except UnicodeDecodeError:
        text, replaced = data.decode("utf-8", errors="replace"), True
    if cut or len(text) > MAX_LINE_CHARS:
        text = text[:MAX_LINE_CHARS] + _LINE_CUT
    return text, replaced


def _read_text(handle, shown: str, offset: int, limit: int) -> ToolResult:
    if b"\x00" in handle.read(SNIFF_BYTES):
        raise _ToolError(f"{shown} é um arquivo binário e não dá para ler como texto")
    handle.seek(0)
    lines: list[str] = []
    chars = 0
    number = 0
    replaced = False
    more = False
    for chunk, cut in _iter_lines(handle):
        number += 1
        if number < offset:
            continue
        if len(lines) >= limit:
            more = True
            break
        text, bad = _decode_line(chunk, cut)
        entry = f"{number:>6}\t{text}"
        if lines and chars + len(entry) + 1 > MAX_RESULT_CHARS:
            more = True
            break
        replaced = replaced or bad
        lines.append(entry)
        chars += len(entry) + 1
    if not lines:
        raise _ToolError(f"offset {offset} além do fim do arquivo ({number} linhas)")
    notes = []
    if more:
        last = offset + len(lines) - 1
        notes.append(f"[parte: linhas {offset}–{last}. O arquivo continua: peça "
                     f"offset={last + 1} e limit={limit} para ler o resto.]")
    if replaced:
        notes.append("[encoding inválido: bytes não UTF-8 foram trocados por �]")
    return ToolResult("\n".join([*lines, *notes]))


def _read(root_real: Path, workspace: Any, params: Any) -> ToolResult:
    """Lê um arquivo do workspace: texto numerado em partes, ou binário para imagem/PDF."""
    params = _params_dict(params)
    raw = _req_str(params, "file_path")
    offset = _opt_int(params, "offset", 1, 1)
    limit = _opt_int(params, "limit", 1, READ_DEFAULT_LIMIT)
    path = _resolve(root_real, workspace, raw, allow_root=False)
    shown = _display(raw, root_real, workspace)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        raise _ToolError(f"arquivo não encontrado: {shown}") from None
    except PermissionError:
        raise _ToolError(f"sem permissão para ler: {shown}") from None
    except OSError:
        raise _ToolError(f"não foi possível ler: {shown}") from None
    if stat.S_ISDIR(info.st_mode):
        raise _ToolError(f"{shown} é uma pasta; use Glob para listar os arquivos")
    if not stat.S_ISREG(info.st_mode):
        raise _ToolError(f"não é um arquivo comum: {shown}")
    with _open_regular(path, shown) as handle:
        size = os.fstat(handle.fileno()).st_size
        if size == 0:
            return ToolResult(f"{shown}: arquivo vazio")
        media_type = BINARY_MEDIA_TYPES.get(path.suffix.lower())
        if media_type:
            return _read_binary(handle, size, shown, media_type)
        return _read_text(handle, shown, offset, limit)


# ── Casamento de glob e varredura segura ─────────────────────────────
def _expand_braces(pattern: str) -> list[str]:
    """Expande chaves sem aninhamento: '*.{js,ts}' vira ['*.js', '*.ts'].

    Os grupos são achados de uma vez só, sem recursão. Só conta como grupo de alternativas
    o que tem ','; um '{x}' sem vírgula continua literal. O número de combinações é
    calculado antes de expandir: são devolvidos no máximo ``_MAX_BRACE_EXPANSIONS``
    padrões (a primeira chave varia mais devagar) e, acima disso, levanta ``_ToolError``
    com "padrão com alternativas demais", sem descartar alternativas em silêncio.
    """
    groups = [match for match in re.finditer(r"\{([^{}]*)\}", pattern)
              if "," in match.group(1)]
    if not groups:
        return [pattern]
    alternatives: list[list[str]] = []
    total = 1
    for match in groups:
        options = match.group(1).split(",")
        total *= len(options)
        if total > _MAX_BRACE_EXPANSIONS:
            raise _ToolError(_TOO_MANY_BRACES)
        alternatives.append(options)
    literals: list[str] = []
    position = 0
    for match in groups:
        literals.append(pattern[position:match.start()])
        position = match.end()
    literals.append(pattern[position:])
    expanded: list[str] = []
    for combination in itertools.product(*alternatives):
        pieces = [literals[0]]
        for alternative, literal in zip(combination, literals[1:]):
            pieces.append(alternative)
            pieces.append(literal)
        expanded.append("".join(pieces))
    return expanded


@functools.lru_cache(maxsize=1024)
def _glob_segments(pattern: str) -> tuple[str, ...]:
    """Segmentos de um padrão com '/': sem './' no início, sem vazios e sem '**' seguidos."""
    while pattern.startswith("./"):
        pattern = pattern[2:]
    segments: list[str] = []
    for segment in pattern.split("/"):
        if not segment:
            continue
        if segment == "**" and segments and segments[-1] == "**":
            continue
        segments.append(segment)
    return tuple(segments)


def _segment_match(seg: str, name: str) -> bool:
    """Casa um único nível de pasta: '*', '?' e '[...]' nunca atravessam '/'."""
    return fnmatch.fnmatchcase(name, seg)


def _segments_match(pat: tuple[str, ...], parts: list[str]) -> bool:
    """Se os segmentos do padrão casam com os do caminho; '**' vale zero ou mais pastas.

    Programação dinâmica iterativa, de baixo para cima: ``dp[i][j]`` diz se ``pat[i:]``
    casa com ``parts[j:]``. Só duas linhas ficam na memória e o custo é O(P × N), sem
    recursão nem retrocesso exponencial.
    """
    count = len(parts)
    following = [False] * (count + 1)
    following[count] = True
    for index in range(len(pat) - 1, -1, -1):
        segment = pat[index]
        current = [False] * (count + 1)
        if segment == "**":
            current[count] = following[count]
            for j in range(count - 1, -1, -1):
                current[j] = following[j] or current[j + 1]
        else:
            for j in range(count - 1, -1, -1):
                current[j] = following[j + 1] and _segment_match(segment, parts[j])
        following = current
    return following[0]


def _glob_match(rel_posix: str, patterns: list[str]) -> bool:
    """Se o caminho relativo casa com algum dos padrões.

    Regras:

    * padrão sem '/' (depois de tirar './') casa com o nome do arquivo, em qualquer pasta;
    * padrão com '/' casa por segmentos: '*', '?' e '[...]' ficam dentro de um nível de
      pasta e só '**' atravessa, valendo zero ou mais pastas em qualquer posição
      ('**/*.py' casa 'a.py', 'src/**/*.js' casa 'src/a.js', 'src/**' casa tudo sob src e
      'src/*.js' não casa 'src/x/b.js');
    * padrão sem nenhum segmento não casa.
    """
    parts = rel_posix.split("/")
    name = parts[-1]
    for pattern in patterns:
        while pattern.startswith("./"):
            pattern = pattern[2:]
        if "/" not in pattern:
            if pattern and _segment_match(pattern, name):
                return True
            continue
        segments = _glob_segments(pattern)
        if segments and _segments_match(segments, parts):
            return True
    return False


def _walk_files(root_real: Path, start: Path) -> tuple[list[str], bool]:
    """Arquivos comuns sob ``start``, relativos à raiz e ordenados; e se a varredura parou."""
    files: list[str] = []
    scanned = 0
    truncated = False
    for dirpath, dirnames, filenames in os.walk(start, followlinks=False,
                                                 onerror=lambda _err: None):
        dirnames[:] = sorted(
            name for name in dirnames
            if name.lower() != ".git" and not os.path.islink(os.path.join(dirpath, name)))
        for name in sorted(filenames):
            if scanned >= MAX_SCANNED_FILES:
                truncated = True
                break
            scanned += 1
            try:
                rel = Path(dirpath, name).relative_to(root_real).as_posix()
            except ValueError:
                continue
            if _inside(root_real, rel):
                files.append(rel)
        if truncated:
            break
    return sorted(files), truncated


def _normalize_rel(rel: str) -> str:
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def _relative_to_start(rel: str, rel_start: str, single: bool) -> Optional[str]:
    """Parte de ``rel`` sob ``rel_start`` (nome do arquivo quando a busca é num arquivo só)."""
    if single:
        return rel.rsplit("/", 1)[-1] if rel == rel_start else None
    if not rel_start:
        return rel
    prefix = rel_start + "/"
    return rel[len(prefix):] if rel.startswith(prefix) else None


class _Collector:
    """Acumula as linhas do resultado respeitando MAX_RESULTS e MAX_RESULT_CHARS."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.chars = 0
        self.more = False
        self.char_cut = False

    def add(self, item: str) -> bool:
        """Guarda ``item``; False quando o resultado já está cheio (há mais)."""
        if len(self.items) >= MAX_RESULTS:
            self.more = True
            return False
        extra = len(item) + (1 if self.items else 0)
        if self.chars + extra > MAX_RESULT_CHARS:
            self.char_cut = True
            if not self.items:
                self.items.append(item[:MAX_RESULT_CHARS])
            return False
        self.items.append(item)
        self.chars += extra
        return True

    def render(self, empty_text: str, more_note: str, extra: list[str]) -> str:
        notes = []
        if self.more:
            notes.append(more_note.format(count=len(self.items)))
        if self.char_cut:
            notes.append(f"[resultado cortado em {MAX_RESULT_CHARS} caracteres]")
        notes.extend(extra)
        return "\n".join([*(self.items or [empty_text]), *notes])


# ── Execução de comando interrompível ────────────────────────────────
def _drain_stderr(stream, tail: list[str]) -> None:
    """Esvazia o stderr (para o pipe não encher) guardando só o fim."""
    kept = ""
    try:
        while True:
            chunk = stream.read(1024)
            if not chunk:
                break
            kept = (kept + chunk)[-_STDERR_TAIL:]
    except (OSError, ValueError):
        pass
    tail.append(kept)


def _reap(proc: subprocess.Popen, drainer: threading.Thread, commands: Any,
          stopped: bool) -> None:
    try:
        proc.stdout.close()
    except OSError:
        pass
    if stopped:
        try:
            proc.wait(timeout=runner.STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            commands.signal(signal.SIGKILL)
    proc.wait()
    drainer.join(timeout=1.0)


def _stream_cmd(args: list[str], cwd: Path,
                on_line: Callable[[str], bool]) -> tuple[int, str, bool]:
    """Roda ``args`` (sem shell) entregando cada linha do stdout a ``on_line``.

    Devolve (returncode, fim do stderr, se parou antes do fim). Quando ``on_line`` devolve
    False, o processo é encerrado. Sem timeout: o corte vem só do cancelamento da run.
    """
    # Mesmo mecanismo do ``offload`` (``runner._current``): quando a run é cancelada,
    # ``_Commands.interrupt`` mata o grupo deste processo (killpg) e a leitura termina.
    commands = runner._current.get() or runner._Commands()
    try:
        proc = commands.start(args, cwd)
    except FileNotFoundError:
        return 127, "", False
    if proc is None:
        raise _Interrupted()
    tail: list[str] = []
    drainer = threading.Thread(target=_drain_stderr, args=(proc.stderr, tail), daemon=True)
    drainer.start()
    stopped = False
    try:
        for raw in proc.stdout:
            line = raw[:-1] if raw.endswith("\n") else raw
            if line.endswith("\r"):
                line = line[:-1]
            if not on_line(line):
                stopped = True
                commands.signal(signal.SIGTERM)
                break
    except BaseException:
        commands.signal(signal.SIGKILL)
        _reap(proc, drainer, commands, stopped=False)
        commands.finish()
        raise
    _reap(proc, drainer, commands, stopped)
    if commands.finish():
        raise _Interrupted()
    return proc.returncode, (tail[0] if tail else ""), stopped


# Worker da alternativa em Python: roda num subprocesso que pode ser morto, porque o ``re``
# não libera o GIL e uma regex catastrófica travaria o servidor se rodasse na thread.
_PY_GREP_WORKER = r'''
import json, os, re, stat, sys


def main():
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        job = json.load(fh)
    root = os.path.realpath(job["root"])
    regex = re.compile(job["pattern"], re.IGNORECASE if job["ignore_case"] else 0)
    max_line = int(job["max_line"])
    max_bytes = int(job["max_file_bytes"])
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")
    out = sys.stdout
    for rel in job["files"]:
        real = os.path.realpath(os.path.join(root, rel))
        if not real.startswith(root + os.sep):
            continue
        try:
            info = os.stat(real)
            if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
                continue
            fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    continue
                if b"\x00" in handle.read(8192):
                    continue
                handle.seek(0)
                number = 0
                for raw in handle:
                    number += 1
                    line = raw.rstrip(b"\n").rstrip(b"\r").decode("utf-8", "replace")
                    if regex.search(line):
                        text = line[:max_line + 1].replace("\r", " ")
                        out.write(rel + "\x00" + str(number) + "\x00" + text + "\n")
                        out.flush()
        except OSError:
            continue


main()
'''


def _python_grep(root_real: Path, files: list[str], pattern: str, ignore_case: bool,
                 on_line: Callable[[str], bool]) -> tuple[int, str, bool]:
    """Busca ``pattern`` em ``files`` num subprocesso Python isolado e interrompível."""
    fd, json_path = tempfile.mkstemp(prefix="esteira-grep-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({
                "root": str(root_real),
                "pattern": pattern,
                "ignore_case": ignore_case,
                "max_line": MAX_LINE_CHARS,
                "max_file_bytes": MAX_GREP_FILE_BYTES,
                "files": files,
            }, handle)
        return _stream_cmd([sys.executable, "-I", "-c", _PY_GREP_WORKER, json_path],
                           root_real, on_line)
    finally:
        try:
            os.unlink(json_path)
        except OSError:
            pass


# ── Grep ─────────────────────────────────────────────────────────────
def _find_backend(root_real: Path) -> str:
    """Backend de busca disponível: 'rg', 'git' (repositório git) ou 'python'."""
    if shutil.which("rg"):
        return "rg"
    if shutil.which("git") and (root_real / ".git").exists():
        return "git"
    return "python"


def _search_target(root_real: Path, workspace: Any, raw_path: str) -> tuple[Path, str, int, str]:
    """Resolve o path da busca: (caminho, relativo à raiz, modo do stat, texto seguro)."""
    target = _resolve(root_real, workspace, raw_path, allow_root=True)
    shown = _display(raw_path, root_real, workspace) if raw_path.strip() else "."
    try:
        info = os.stat(target)
    except FileNotFoundError:
        raise _ToolError(f"caminho não encontrado: {shown}") from None
    except OSError:
        raise _ToolError(f"não foi possível acessar: {shown}") from None
    rel_start = "" if target == root_real else target.relative_to(root_real).as_posix()
    return target, rel_start, info.st_mode, shown


def _git_lists_ignored(root_real: Path, rel_start: str) -> bool:
    """Se o git lista algum arquivo não rastreado e ignorado sob ``rel_start``.

    Usado quando o ``check-ignore`` não responde com 0 nem 1: em vez de tratar a falha em
    silêncio como "não ignorado", confere com ``ls-files --others --ignored`` (que aceita
    ``:(literal)``). Para na primeira linha.
    """
    found = False

    def on_line(line: str) -> bool:
        nonlocal found
        if line:
            found = True
            return False
        return True

    _stream_cmd(["git", "-c", "core.quotepath=false", "ls-files", "--others", "--ignored",
                 "--exclude-standard", "--", ":(literal)" + rel_start], root_real, on_line)
    return found


def _git_path_ignored(root_real: Path, rel_start: str) -> bool:
    """Se o path explícito da busca é ignorado pelo git (.gitignore, info/exclude, pastas acima).

    Sem path, devolve False. Roda ``git check-ignore -q -- <path>`` (e ``<path>/`` quando é
    pasta): o ``check-ignore`` não aceita magia de pathspec, por isso vai sem
    ``--literal-pathspecs`` (com ela o git sai com rc 128). rc 0 é ignorado e rc 1 é não
    ignorado. Qualquer outro rc não vira "não ignorado" em silêncio: a resposta é conferida
    com ``ls-files --others --ignored`` (``_git_lists_ignored``). ``rel_start`` já foi
    validado por ``_search_target``; nada passa por shell e o '--' impede que o caminho
    vire opção.
    """
    if not rel_start:
        return False
    candidates = [rel_start]
    if os.path.isdir(root_real / rel_start):
        candidates.append(rel_start + "/")
    unexpected = False
    for candidate in candidates:
        rc, _stderr, _stopped = _stream_cmd(
            ["git", "check-ignore", "-q", "--", candidate], root_real, lambda _line: True)
        if rc == 0:
            return True
        if rc not in (1, 127):
            unexpected = True
    if unexpected:
        return _git_lists_ignored(root_real, rel_start)
    return False


def _parse_rg_line(line: str) -> Optional[tuple[str, str, str]]:
    """Saída do rg: 'path NUL numero:texto'."""
    rel, sep, rest = line.partition("\x00")
    if not sep:
        return None
    number, sep, text = rest.partition(":")
    if not sep or not (number.isascii() and number.isdigit()):
        return None
    return rel, number, text


def _parse_nul_line(line: str) -> Optional[tuple[str, str, str]]:
    """Saída do git grep e do worker Python: 'path NUL numero NUL texto'."""
    parts = line.split("\x00", 2)
    if len(parts) != 3 or not (parts[1].isascii() and parts[1].isdigit()):
        return None
    return parts[0], parts[1], parts[2]


class _GrepSearch:
    """Filtro e coletor comuns a todos os backends do Grep."""

    def __init__(self, root_real: Path, rel_start: str, single: bool,
                 globs: list[str]) -> None:
        self.root_real = root_real
        self.rel_start = rel_start
        self.single = single
        self.globs = globs
        self.collector = _Collector()
        self.raw_lines = 0
        self.incomplete = False
        self._inside_cache: dict[str, bool] = {}

    def wanted(self, rel: str) -> bool:
        """Se o arquivo está no alcance da busca, passa no glob e é seguro."""
        sub = _relative_to_start(rel, self.rel_start, self.single)
        if sub is None:
            return False
        if self.globs and not _glob_match(sub, self.globs):
            return False
        if rel not in self._inside_cache:
            self._inside_cache[rel] = _inside(self.root_real, rel)
        return self._inside_cache[rel]

    def feeder(self, parse: Callable[[str], Optional[tuple[str, str, str]]]
               ) -> Callable[[str], bool]:
        def on_line(line: str) -> bool:
            self.raw_lines += 1
            parsed = parse(line)
            if parsed is None:
                return True
            rel, number, text = parsed
            rel = _normalize_rel(rel)
            if not self.wanted(rel):
                return True
            if len(text) > MAX_LINE_CHARS:
                text = text[:MAX_LINE_CHARS] + _LINE_CUT
            return self.collector.add(f"{rel}:{number}: {text}")
        return on_line


def _rg_grep_args(pattern: str, ignore_case: bool, rel_start: str) -> list[str]:
    return ["rg", "--no-config", "--color", "never", "--no-heading", "--with-filename", "-n",
            "--null", "--hidden", "--sort", "path", "--no-messages", "--glob", "!.git",
            *(["-i"] if ignore_case else []), "--regexp", pattern, "--", rel_start or "."]


def _git_grep_args(pattern: str, ignore_case: bool, rel_start: str,
                   include_ignored: bool = False) -> list[str]:
    return ["git", "-c", "core.quotepath=false", "grep", "-I", "-n", "--null", "--no-color",
            "--untracked", *(["--no-exclude-standard"] if include_ignored else []),
            "-P", *(["-i"] if ignore_case else []), "-e", pattern, "--",
            *([":(literal)" + rel_start] if rel_start else [])]


def _python_grep_backend(search: _GrepSearch, root_real: Path, target: Path, pattern: str,
                         ignore_case: bool) -> bool:
    """Alternativa em Python puro; devolve se a varredura parou em MAX_SCANNED_FILES."""
    if search.single:
        candidates, scan_cut = [search.rel_start], False
    else:
        candidates, scan_cut = _walk_files(root_real, target)
    candidates = [rel for rel in candidates if search.wanted(rel)]
    if candidates:
        _python_grep(root_real, candidates, pattern, ignore_case,
                     search.feeder(_parse_nul_line))
    return scan_cut


def _run_grep(search: _GrepSearch, backend: str, root_real: Path, target: Path,
              pattern: str, ignore_case: bool) -> bool:
    """Roda o backend escolhido, caindo para Python se ele falhar sem saída.

    Se o comando falhar depois de já ter mandado saída (rc 2 no rg, rc fora de 0 e 1 no
    git) e não por termos encerrado o comando ao bater MAX_RESULTS (``stopped``), a busca
    é marcada como incompleta. Não refaz em Python nesse caso: a regex cairia no mesmo
    retrocesso catastrófico e as ocorrências se repetiriam.
    """
    if backend == "rg":
        rc, _stderr, stopped = _stream_cmd(
            _rg_grep_args(pattern, ignore_case, search.rel_start), root_real,
            search.feeder(_parse_rg_line))
        if search.raw_lines:
            if rc == 2 and not stopped:
                search.incomplete = True
            return False
        if rc not in (2, 127):
            return False
    elif backend == "git":
        include_ignored = _git_path_ignored(root_real, search.rel_start)
        rc, _stderr, stopped = _stream_cmd(
            _git_grep_args(pattern, ignore_case, search.rel_start, include_ignored), root_real,
            search.feeder(_parse_nul_line))
        if search.raw_lines:
            if rc not in (0, 1) and not stopped:
                search.incomplete = True
            return False
        if rc in (0, 1):
            return False
    return _python_grep_backend(search, root_real, target, pattern, ignore_case)


def _grep(root_real: Path, workspace: Any, params: Any) -> ToolResult:
    """Busca uma regex (sintaxe do Python) no conteúdo dos arquivos do workspace."""
    params = _params_dict(params)
    pattern = _req_str(params, "pattern")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise _ToolError(f"pattern longo demais (limite de {MAX_PATTERN_CHARS} caracteres)")
    if any(char in pattern for char in "\n\r\x00"):
        raise _ToolError("pattern não pode ter quebra de linha nem byte nulo")
    raw_path = _opt_str(params, "path")
    glob_filter = _opt_str(params, "glob")
    ignore_case = _opt_bool(params, "ignore_case")
    if len(glob_filter) > MAX_PATTERN_CHARS:
        raise _ToolError(f"glob longo demais (limite de {MAX_PATTERN_CHARS} caracteres)")
    try:
        re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise _ToolError(f"regex inválida: {exc.msg}") from None
    target, rel_start, mode, shown = _search_target(root_real, workspace, raw_path)
    if stat.S_ISREG(mode):
        single = True
    elif stat.S_ISDIR(mode):
        single = False
    else:
        raise _ToolError(f"não é um arquivo comum nem uma pasta: {shown}")
    globs = _expand_braces(glob_filter) if glob_filter else []
    search = _GrepSearch(root_real, rel_start, single, globs)
    scan_cut = _run_grep(search, _find_backend(root_real), root_real, target, pattern,
                         ignore_case)
    extra = [f"[varredura parou em {MAX_SCANNED_FILES} arquivos]"] if scan_cut else []
    if search.incomplete:
        extra.append(_GREP_INCOMPLETE)
    return ToolResult(search.collector.render("nenhuma ocorrência encontrada", _GREP_MORE,
                                              extra))


# ── Glob ─────────────────────────────────────────────────────────────
def _check_glob_pattern(pattern: str) -> None:
    if (len(pattern) > MAX_PATTERN_CHARS or "\x00" in pattern
            or pattern.startswith(("/", "\\")) or os.path.isabs(pattern)
            or ".." in re.split(r"[\\/]", pattern)):
        raise _ToolError("padrão de glob inválido")


def _rg_files_args(rel_start: str) -> list[str]:
    return ["rg", "--no-config", "--files", "--hidden", "--sort", "path", "--no-messages",
            "--glob", "!.git", "--", rel_start or "."]


def _git_files_args(rel_start: str, include_ignored: bool = False) -> list[str]:
    if include_ignored:
        return ["git", "-c", "core.quotepath=false", "ls-files", "--cached", "--others",
                "--", ":(literal)" + rel_start]
    return ["git", "-c", "core.quotepath=false", "ls-files", "--cached", "--others",
            "--exclude-standard", "--", *([":(literal)" + rel_start] if rel_start else [])]


def _glob(root_real: Path, workspace: Any, params: Any) -> ToolResult:
    """Lista, relativos à raiz e em ordem alfabética, os arquivos que casam com o padrão."""
    params = _params_dict(params)
    pattern = _req_str(params, "pattern")
    _check_glob_pattern(pattern)
    raw_path = _opt_str(params, "path")
    target, rel_start, mode, _shown = _search_target(root_real, workspace, raw_path)
    if not stat.S_ISDIR(mode):
        raise _ToolError("path precisa ser uma pasta")
    patterns = _expand_braces(pattern)
    found: set[str] = set()
    raw_lines = 0

    def consider(rel: str, checked: bool = False) -> bool:
        rel = _normalize_rel(rel)
        if not rel or rel in found:
            return True
        sub = _relative_to_start(rel, rel_start, False)
        if sub is None or not _glob_match(sub, patterns):
            return True
        if not checked and not _inside(root_real, rel):
            return True
        found.add(rel)
        return len(found) <= MAX_RESULTS

    def on_line(line: str) -> bool:
        nonlocal raw_lines
        raw_lines += 1
        return consider(line)

    backend = _find_backend(root_real)
    use_python = True
    if backend == "rg":
        rc, _stderr, _stopped = _stream_cmd(_rg_files_args(rel_start), root_real, on_line)
        # rc 1 no rg é "nenhum arquivo": cair para Python listaria o que o .gitignore esconde.
        use_python = raw_lines == 0 and rc not in (0, 1)
    elif backend == "git":
        include_ignored = _git_path_ignored(root_real, rel_start)
        rc, _stderr, _stopped = _stream_cmd(_git_files_args(rel_start, include_ignored),
                                            root_real, on_line)
        use_python = (raw_lines == 0 and rc != 0) or rc == 127
    scan_cut = False
    if use_python:
        found.clear()
        files, scan_cut = _walk_files(root_real, target)
        for rel in files:
            if not consider(rel, checked=True):
                break
    collector = _Collector()
    for rel in sorted(found):
        if not collector.add(rel):
            break
    extra = [f"[varredura parou em {MAX_SCANNED_FILES} arquivos]"] if scan_cut else []
    return ToolResult(collector.render("nenhum arquivo encontrado", _GLOB_MORE, extra))


# ── Ponto de entrada ─────────────────────────────────────────────────
_HANDLERS: dict[str, Callable[[Path, Any, Any], ToolResult]] = {
    "Read": _read,
    "Grep": _grep,
    "Glob": _glob,
}


def _emit(on_activity: Optional[ActivityCallback], activity: Activity) -> None:
    """Entrega a Activity; um erro no callback nunca derruba a ferramenta."""
    if on_activity is None:
        return
    try:
        on_activity(activity)
    except Exception:
        pass


def _announce(name: str, params: Any, on_activity: Optional[ActivityCallback]) -> None:
    if not isinstance(params, dict):
        return
    if name == "Read":
        file_path = params.get("file_path")
        if isinstance(file_path, str) and file_path:
            _emit(on_activity, Activity("read", file_path))
        return
    pattern = params.get("pattern")
    if isinstance(pattern, str) and pattern:
        path = params.get("path")
        _emit(on_activity, Activity("search", pattern, tool=name,
                                    path=path if isinstance(path, str) else ""))


def _call_handler(handler: Callable[[Path, Any, Any], ToolResult], name: str,
                  root_real: Path, workspace: Any, params: Any) -> ToolResult:
    """Roda a ferramenta na thread do ``offload`` e converte ali as exceções esperadas.

    Nunca lança ``Exception``: ``_ToolError`` vira o texto curto da mensagem,
    ``_Interrupted`` vira "busca interrompida" e qualquer outra falha vira
    "erro ao executar <ferramenta>", sem detalhe de caminho. O motivo: se uma exceção sair
    do future protegido por ``asyncio.shield`` depois do cancelamento da run, o asyncio
    registra "exception in shielded future" com o traceback no log do servidor, embora a
    interrupção seja esperada.
    """
    try:
        return handler(root_real, workspace, params)
    except _ToolError as exc:
        return ToolResult(str(exc), is_error=True)
    except _Interrupted:
        return ToolResult("busca interrompida", is_error=True)
    except Exception:
        return ToolResult(f"erro ao executar {name}", is_error=True)


async def run_tool(name: str, params: Any, workspace: Optional[Path],
                   on_activity: Optional[ActivityCallback] = None) -> ToolResult:
    """Executa a ferramenta ``name`` (Read, Grep ou Glob) presa ao ``workspace``.

    Contrato:

    * emite a ``Activity`` antes de executar (``read`` com o arquivo, ou ``search`` com o
      padrão, ``tool`` e o ``path`` como recebido); erro no callback é ignorado;
    * o trabalho roda fora do event loop (``runner.offload``), e as exceções esperadas
      viram ``ToolResult`` ainda dentro da thread (``_call_handler``), para que a
      interrupção não deixe traceback no log;
    * nunca lança para o chamador: parâmetro inválido, caminho recusado, workspace ausente,
      interrupção ou falha inesperada viram ``ToolResult`` com ``is_error=True`` e texto curto,
      sem revelar caminho de fora do repositório;
    * só ``asyncio.CancelledError`` se propaga (o ``offload`` já encerra o processo da busca).
    """
    handler = _HANDLERS.get(name) if isinstance(name, str) else None
    if handler is None:
        return ToolResult(f"ferramenta desconhecida: {name}", is_error=True)
    _announce(name, params, on_activity)
    try:
        root_real = _workspace_root(workspace)
        return await runner.offload(_call_handler, handler, name, root_real, workspace, params)
    except _ToolError as exc:
        return ToolResult(str(exc), is_error=True)
    except _Interrupted:
        return ToolResult("busca interrompida", is_error=True)
    except Exception:
        return ToolResult(f"erro ao executar {name}", is_error=True)
