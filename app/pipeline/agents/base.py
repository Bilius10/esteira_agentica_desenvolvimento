"""Runner de agente LLM com sessão isolada.

Cada invocação é uma sessão nova: recebe apenas o *system prompt* (a base
cognitiva ``agents/<agente>/CLAUDE.md``) e o conteúdo de entrada (o JSON da etapa
anterior). Nenhum histórico é compartilhado entre agentes.

Sem ``ANTHROPIC_API_KEY`` o runner não é chamado — cada etapa usa sua função de
simulação determinística. Isso permite rodar/demonstrar a esteira inteira sem
gastar tokens.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.config import AGENTS_DIR, settings


@dataclass
class AgentResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def load_cognitive_base(agent: str) -> str:
    """Lê a base cognitiva isolada do agente (agents/<agent>/CLAUDE.md)."""
    path = AGENTS_DIR / agent / "CLAUDE.md"
    if path.exists():
        return path.read_text(encoding="utf-8")
    return f"Você é o agente {agent}. (base cognitiva não encontrada em {path})"


def cognitive_base_path(agent: str) -> str:
    return f"agents/{agent}/CLAUDE.md"


def run_agent(
    model: str,
    system_prompt: str,
    user_message: str,
    max_tokens: int = 4096,
) -> AgentResult:
    """Invoca o modelo da Anthropic em uma sessão isolada.

    Lança RuntimeError se não houver chave de API (o chamador deve usar o modo
    simulado nesse caso).
    """
    if settings.simulated:
        raise RuntimeError("Sem ANTHROPIC_API_KEY — use o modo simulado.")

    from anthropic import Anthropic  # import tardio: só quando há chave

    client = Anthropic(api_key=settings.anthropic_api_key)
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system_prompt,
        messages=[{"role": "user", "content": user_message}],
    )
    text = "".join(block.text for block in resp.content if getattr(block, "type", "") == "text")
    usage = getattr(resp, "usage", None)
    return AgentResult(
        text=text,
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,
    )


def extract_json(text: str) -> Optional[dict]:
    """Extrai o primeiro objeto JSON de uma resposta do modelo."""
    text = text.strip()
    # bloco cercado ```json ... ```
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fence.group(1) if fence else None
    if candidate is None:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            candidate = text[start:end + 1]
    if candidate is None:
        return None
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


def estimate_tokens(*texts: str) -> int:
    """Estimativa grosseira (~4 chars/token) para o contador em modo simulado."""
    chars = sum(len(t) for t in texts)
    return max(1, chars // 4)
