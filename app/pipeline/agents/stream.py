"""Leitura do ``stream-json`` do CLI do Claude.

Com ``--output-format stream-json --verbose`` o CLI escreve um evento JSON por linha
enquanto o agente trabalha. Este módulo é puro (não conhece a run nem a UI): transforma
cada linha em evento (``parse_line``) e cada evento em ``Activity`` (``StreamParser``):
o que o agente lê, o que busca, o que diz e os caminhos dos arquivos que ele já começou a
gerar. O código gerado nunca sai daqui: só os valores das chaves ``"path"``.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

# Caminho de arquivo na resposta do agente: só casa com as aspas fechadas.
_PATH_RE = re.compile(r'"path"\s*:\s*"((?:[^"\\]|\\.)*)"')
# Quanto do texto já varrido entra de novo na busca seguinte (caminho partido entre deltas).
_SCAN_OVERLAP = 512
_TEXT_MAX = 160
_ANSWER_MIN_CHARS = 400

ACTIVITY_KINDS = ("event", "read", "search", "text", "generating", "file")


@dataclass
class Activity:
    """Algo que o agente fez. ``kind`` é um de ``ACTIVITY_KINDS``.

    * ``event``: qualquer evento válido do CLI (batimento da última atividade);
    * ``read``: ``value`` = arquivo lido;
    * ``search``: ``value`` = termo, ``tool`` = Grep ou Glob, ``path`` = onde buscou
      (vazio quando o agente não informou);
    * ``text``: mensagem curta do agente, com espaços colapsados e truncada;
    * ``generating``: o agente começou a escrever a resposta final;
    * ``file``: ``value`` = caminho de um arquivo que aparece na resposta.
    """

    kind: str
    value: str = ""
    tool: str = ""
    path: str = ""


def parse_line(raw: bytes | str) -> Optional[dict]:
    """Uma linha do stdout como dict; ``None`` para linha vazia, inválida ou que não é objeto."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    line = raw.strip()
    if not line:
        return None
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _looks_like_answer(text: str) -> bool:
    """O texto parece a resposta final (o JSON com os arquivos), não um comentário curto."""
    return '"files"' in text or "```json" in text or len(text) > _ANSWER_MIN_CHARS


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _TEXT_MAX else text[:_TEXT_MAX] + "…"


def _decode_path(raw: str) -> str:
    """Desfaz os escapes JSON do caminho (``\\"``, ``\\\\``, ``\\u00e9``)."""
    try:
        value = json.loads(f'"{raw}"')
    except ValueError:
        return raw
    return value if isinstance(value, str) else raw


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


class StreamParser:
    """Acumula o estado do stream e traduz cada evento em ``Activity``.

    ``result`` guarda o evento final (``type: result``) ou, no formato antigo
    ``--output-format json``, o objeto sem ``type`` que traz ``result``/``subtype``.
    Campos ausentes ou de tipo errado são ignorados: ``feed`` nunca lança.

    Quando a resposta passa do limite de tokens, o CLI pede ao agente que continue e o
    evento final traz só a última parte. ``answer`` devolve a resposta inteira.
    """

    def __init__(self) -> None:
        self.result: Optional[dict] = None
        self._buffer = ""          # texto do bloco atual, até parecer resposta (só em memória)
        self._tail = ""            # fim do texto já varrido, para caminhos partidos entre deltas
        self._generating = False
        self._paths: set[str] = set()
        # Textos desde a última ferramenta, como (id da mensagem, texto).
        self._parts: list[tuple[str, str]] = []

    @property
    def answer(self) -> Optional[str]:
        """Resposta emendada, ou ``None`` se ela veio em uma mensagem só.

        Um texto sem ferramenta encerra o turno do agente. Se outra mensagem vem logo
        depois, é a continuação de uma resposta cortada pelo limite de tokens.
        """
        if len({message_id for message_id, _ in self._parts}) < 2:
            return None
        return "".join(text for _, text in self._parts)

    def feed(self, event: dict) -> list[Activity]:
        if not isinstance(event, dict):
            return []
        activities = [Activity("event")]
        kind = event.get("type")
        if kind == "result":
            self.result = event
        elif kind is None:
            if "result" in event or "subtype" in event:
                self.result = event
        elif kind == "assistant":
            activities += self._assistant(event)
        elif kind == "stream_event":
            activities += self._stream_event(event)
        return activities

    # ---- mensagens completas ----
    def _assistant(self, event: dict) -> list[Activity]:
        message = event.get("message")
        if not isinstance(message, dict):
            return []
        content = message.get("content")
        if not isinstance(content, list):
            return []
        message_id = _str(message.get("id"))
        activities: list[Activity] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "tool_use":
                self._parts.clear()
                activities += self._tool_use(block)
            elif block_type == "text":
                text = _str(block.get("text"))
                if self._parts and self._parts[-1][0] != message_id:
                    # Continuação: é código da resposta, mesmo curta, e não vai para os logs.
                    activities += self._mark_generating() + self._new_paths(text)
                else:
                    activities += self._text(text)
                if text:
                    self._parts.append((message_id, text))
        return activities

    def _tool_use(self, block: dict) -> list[Activity]:
        name = block.get("name")
        params = block.get("input")
        if not isinstance(params, dict):
            return []
        if name == "Read":
            path = _str(params.get("file_path"))
            return [Activity("read", path)] if path else []
        if name in ("Grep", "Glob"):
            pattern = _str(params.get("pattern"))
            if not pattern:
                return []
            return [Activity("search", pattern, tool=name, path=_str(params.get("path")))]
        return []

    def _text(self, text: Any) -> list[Activity]:
        if not isinstance(text, str) or not text.strip():
            return []
        if _looks_like_answer(text):
            # Sem mensagens parciais, a resposta inteira chega de uma vez.
            return self._mark_generating() + self._new_paths(text)
        return [Activity("text", _short(text))]

    # ---- mensagens parciais (--include-partial-messages) ----
    def _stream_event(self, event: dict) -> list[Activity]:
        inner = event.get("event")
        if not isinstance(inner, dict):
            return []
        kind = inner.get("type")
        if kind == "content_block_start":
            block = inner.get("content_block")
            if isinstance(block, dict) and block.get("type") == "text":
                self._buffer = ""
                self._tail = ""
            return []
        if kind == "content_block_delta":
            delta = inner.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    return self._text_delta(text)
        return []

    def _text_delta(self, text: str) -> list[Activity]:
        """Varre só o trecho novo (mais uma sobreposição): o custo total fica linear."""
        activities: list[Activity] = []
        if not self._generating:
            self._buffer += text
            if not _looks_like_answer(self._buffer):
                return activities
            activities += self._mark_generating()
            window = self._buffer
            self._buffer = ""
        else:
            window = self._tail + text
        activities += self._new_paths(window)
        self._tail = window[-_SCAN_OVERLAP:]
        return activities

    # ---- comum ----
    def _mark_generating(self) -> list[Activity]:
        if self._generating:
            return []
        self._generating = True
        return [Activity("generating")]

    def _new_paths(self, text: str) -> list[Activity]:
        found: list[Activity] = []
        for match in _PATH_RE.finditer(text):
            path = _decode_path(match.group(1)).strip()
            if path and path not in self._paths:
                self._paths.add(path)
                found.append(Activity("file", path))
        return found
