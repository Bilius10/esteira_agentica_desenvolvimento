"""Detecção comum de "gerando a resposta" e dos caminhos de arquivo na resposta.

O ``StreamParser`` do Claude por CLI (``claude_cli.py``) e o loop do harness (``loop.py``)
usam esta mesma peça, sem cópia de código. ``AnswerTracker`` recebe o texto do agente (em
trechos ou inteiro) e devolve as ``Activity`` de mensagem curta (``text``), de início da
resposta final (``generating``) e de caminho de arquivo citado na resposta (``file``).

A peça não conhece provedor e não emite ``read`` nem ``search``: quem executa as
ferramentas é que informa as leituras e as buscas.
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.pipeline.llm.base import Activity

# Caminho de arquivo na resposta do agente: só casa com as aspas fechadas.
_PATH_RE = re.compile(r'"path"\s*:\s*"((?:[^"\\]|\\.)*)"')
# Quanto do texto já varrido entra de novo na busca seguinte (caminho partido entre deltas).
SCAN_OVERLAP = 512
# Tamanho máximo da mensagem curta mostrada nos logs.
TEXT_MAX = 160
# Texto maior que isso é tratado como a resposta final.
ANSWER_MIN_CHARS = 400


def looks_like_answer(text: str) -> bool:
    """O texto parece a resposta final (o JSON com os arquivos), não um comentário curto."""
    return '"files"' in text or "```json" in text or len(text) > ANSWER_MIN_CHARS


def short(text: str) -> str:
    """Texto com os espaços colapsados e truncado em ``TEXT_MAX`` caracteres."""
    text = " ".join(text.split())
    return text if len(text) <= TEXT_MAX else text[:TEXT_MAX] + "…"


def decode_path(raw: str) -> str:
    """Desfaz os escapes JSON do caminho (aspas, barras invertidas e caracteres unicode)."""
    try:
        value = json.loads(f'"{raw}"')
    except ValueError:
        return raw
    return value if isinstance(value, str) else raw


class AnswerTracker:
    """Acompanha o texto do agente e diz quando ele passou a escrever a resposta final.

    O texto só fica em memória até parecer resposta; depois disso só os caminhos de arquivo
    citados saem como ``Activity``, cada um uma vez. Nenhum trecho da resposta vai para os
    logs.
    """

    def __init__(self) -> None:
        self._buffer = ""          # texto do bloco atual, até parecer resposta (só em memória)
        self._tail = ""            # fim do texto já varrido, para caminhos partidos entre deltas
        self._generating = False
        self._paths: set[str] = set()

    @property
    def generating(self) -> bool:
        """Se o agente já está escrevendo a resposta final."""
        return self._generating

    def start_block(self) -> None:
        """Começo de um bloco de texto novo: zera o texto acumulado e o fim já varrido."""
        self._buffer = ""
        self._tail = ""

    def delta(self, text: str) -> list[Activity]:
        """Trecho novo do texto. Varre só o trecho novo (mais uma sobreposição): o custo
        total fica linear."""
        activities: list[Activity] = []
        if not self._generating:
            self._buffer += text
            if not looks_like_answer(self._buffer):
                return activities
            activities += self.mark_generating()
            window = self._buffer
            self._buffer = ""
        else:
            window = self._tail + text
        activities += self.new_paths(window)
        self._tail = window[-SCAN_OVERLAP:]
        return activities

    def whole(self, text: Any) -> list[Activity]:
        """Texto inteiro de uma vez: mensagem curta vira ``text``; resposta vira
        ``generating`` mais os caminhos citados."""
        if not isinstance(text, str) or not text.strip():
            return []
        if looks_like_answer(text):
            # Sem mensagens parciais, a resposta inteira chega de uma vez.
            return self.mark_generating() + self.new_paths(text)
        return [Activity("text", short(text))]

    def mark_generating(self) -> list[Activity]:
        """Marca o início da resposta final (``generating`` sai uma vez só)."""
        if self._generating:
            return []
        self._generating = True
        return [Activity("generating")]

    def new_paths(self, text: str) -> list[Activity]:
        """Caminhos de arquivo ainda não vistos que aparecem em ``text``."""
        found: list[Activity] = []
        for match in _PATH_RE.finditer(text):
            path = decode_path(match.group(1)).strip()
            if path and path not in self._paths:
                self._paths.add(path)
                found.append(Activity("file", path))
        return found

    def continuation(self, text: str) -> list[Activity]:
        """Continuação de uma resposta cortada: é resposta, mesmo curta, e não vai para os
        logs."""
        return self.mark_generating() + self.new_paths(text)
