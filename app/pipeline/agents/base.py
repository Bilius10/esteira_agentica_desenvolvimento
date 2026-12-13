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


def resolve_system_prompt(agent: str, overrides: Optional[dict] = None) -> str:
    """System prompt do agente: usa a skill customizada do usuário se houver,
    senão cai no default (``agents/<agent>/CLAUDE.md``). Isso evita chumbar o
    prompt em código — o usuário escolhe pela UI."""
    if overrides:
        custom = (overrides.get(agent) or "").strip()
        if custom:
            return custom
    return load_cognitive_base(agent)


def default_skills() -> dict:
    """Mapa {agente: system_prompt_default} para os agentes que existem nesta
    branch (um diretório agents/<nome>/CLAUDE.md por agente). Serve a UI para
    pré-preencher os campos de skill editáveis."""
    result: dict[str, str] = {}
    if AGENTS_DIR.exists():
        for d in sorted(AGENTS_DIR.iterdir()):
            md = d / "CLAUDE.md"
            if d.is_dir() and md.exists():
                result[d.name] = md.read_text(encoding="utf-8")
    return result


def run_agent(
    model: str,
    system_prompt: str,
    user_message: str,
    max_tokens: int = 4096,
    api_key: str = "",
) -> AgentResult:
    """Invoca o modelo da Anthropic em uma sessão isolada.

    Lança RuntimeError se não houver chave de API (o chamador deve usar o modo
    simulado nesse caso).
    """
    effective_key = api_key or settings.anthropic_api_key
    if not effective_key:
        raise RuntimeError("Sem ANTHROPIC_API_KEY — use o modo simulado.")

    from anthropic import Anthropic  # import tardio: só quando há chave

    client = Anthropic(api_key=effective_key)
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


def is_simulated(api_key: str = "") -> bool:
    """True se não houver chave de API disponível (global ou por-run)."""
    return not (api_key or settings.anthropic_api_key)


def estimate_tokens(*texts: str) -> int:
    """Estimativa grosseira (~4 chars/token) para o contador em modo simulado."""
    chars = sum(len(t) for t in texts)
    return max(1, chars // 4)
