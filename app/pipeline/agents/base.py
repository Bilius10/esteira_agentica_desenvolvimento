"""Base cognitiva dos agentes, leitura do JSON da resposta e fachada de compatibilidade.

* ``load_cognitive_base``/``resolve_system_prompt``: o *system prompt* de cada agente (a base
  cognitiva ``agents/<agente>/CLAUDE.md`` ou o prompt enviado com a tarefa);
* ``extract_json``: o objeto JSON da resposta do modelo;
* ``run_agent_async``: fachada fina sobre o registro de provedores
  (``app/pipeline/llm/registry.py``), mantida para quem já chamava este nome.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from app.config import AGENTS_DIR
from app.pipeline.llm import registry
from app.pipeline.llm.base import Activity, ActivityCallback, AgentRequest, AgentResult  # noqa: F401


# ──────────────────────────── base cognitiva ────────────────────────────
def load_cognitive_base(agent: str) -> str:
    """Lê a base cognitiva isolada do agente (agents/<agent>/CLAUDE.md)."""
    path = AGENTS_DIR / agent / "CLAUDE.md"
    if not path.is_file():
        # Sem a base o agente não teria regras nem formato de saída: melhor parar a etapa.
        raise RuntimeError(f"base cognitiva não encontrada: {cognitive_base_path(agent)}")
    return path.read_text(encoding="utf-8")


def cognitive_base_path(agent: str) -> str:
    return f"agents/{agent}/CLAUDE.md"


def resolve_system_prompt(agent: str, overrides: Optional[dict] = None) -> str:
    """Prompt enviado com a tarefa (``agent_prompts``), senão a base cognitiva do agente."""
    custom = ((overrides or {}).get(agent) or "").strip()
    return custom or load_cognitive_base(agent)


# ──────────────────────────── chamada ao provedor ────────────────────────────
async def run_agent_async(
    model: str,
    system_prompt: str,
    user_message: str,
    effort: str = "medium",
    workspace: Optional[Path] = None,
    on_activity: Optional[ActivityCallback] = None,
    *,
    connection: str = registry.DEFAULT_CONNECTION,
) -> AgentResult:
    """Roda o agente no provedor do tipo ``connection`` e devolve o ``AgentResult``."""
    provider = registry.get_provider(connection)
    request = AgentRequest(model=model, system_prompt=system_prompt, user_message=user_message,
                           effort=effort, workspace=workspace)
    return await provider.run(request, on_activity=on_activity)


# ──────────────────────────── resposta do modelo ────────────────────────────
def _drop_none(value: Any) -> Any:
    """Remove chaves nulas: o modelo usa ``null`` para "não se aplica" e valem os padrões."""
    if isinstance(value, dict):
        return {k: _drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_none(v) for v in value if v is not None]
    return value


def extract_json(text: str) -> Optional[dict]:
    """Extrai o objeto JSON de uma resposta do modelo, com ou sem bloco cercado."""
    starts = [m.start(1) for m in re.finditer(r"```(?:json)?\s*(\{)", text)]
    first = re.search(r'\{\s*"', text)  # ignora chaves do texto, como {id}
    if first:
        starts.append(first.start())
    decoder = json.JSONDecoder(strict=False)  # aceita quebras de linha dentro das strings
    for start in sorted(starts):
        try:
            data, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if data:
            return _drop_none(data)
    return None
