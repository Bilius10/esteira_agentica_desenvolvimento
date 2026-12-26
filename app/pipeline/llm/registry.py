"""Registro dos provedores de LLM por tipo de conexão.

``CONNECTION_KINDS`` lista os tipos de conexão previstos, com o rótulo e se usam endereço.
Só os que têm provedor em ``_PROVIDERS`` podem ser cadastrados (``available_kinds`` e
``is_available``); os disponíveis são ``claude_cli`` (o padrão) e ``anthropic_api``. Um tipo
desconhecido em ``get_provider`` gera um erro definitivo (não repetido pelo retry) com a lista
dos tipos disponíveis.
"""
from __future__ import annotations

from app.pipeline.llm.anthropic_api import AnthropicApiProvider
from app.pipeline.llm.base import Provider
from app.pipeline.llm.claude_cli import ClaudeCliProvider
from app.pipeline.llm.errors import PermanentError

DEFAULT_CONNECTION = "claude_cli"

# Tipos de conexão previstos. Os que ainda não têm provedor ficam só previstos.
CONNECTION_KINDS: dict[str, dict] = {
    "claude_cli": {"label": "Claude (CLI)", "uses_base_url": False},
    "codex_cli": {"label": "Codex (CLI)", "uses_base_url": False},
    "anthropic_api": {"label": "Anthropic (API)", "uses_base_url": False},
    "openai_api": {"label": "OpenAI (API)", "uses_base_url": False},
    "gemini_api": {"label": "Gemini (API)", "uses_base_url": False},
    "ollama": {"label": "Ollama", "uses_base_url": True},
}

# Tipo de conexão -> provedor. Fica no nível do módulo para os testes trocarem a instância.
_PROVIDERS: dict[str, Provider] = {
    "claude_cli": ClaudeCliProvider(),
    "anthropic_api": AnthropicApiProvider(),
}


def get_provider(kind: str = DEFAULT_CONNECTION) -> Provider:
    """Provedor do tipo de conexão ``kind``; ``PermanentError`` se o tipo não existe."""
    provider = _PROVIDERS.get((kind or "").strip())
    if provider is None:
        available = ", ".join(sorted(_PROVIDERS))
        raise PermanentError(f"tipo de conexão desconhecido: {kind!r}. Disponíveis: {available}")
    return provider


def is_available(kind: str) -> bool:
    """O tipo é previsto e tem provedor nesta versão?"""
    key = (kind or "").strip()
    return key in CONNECTION_KINDS and key in _PROVIDERS


def available_kinds() -> list[dict]:
    """Tipos que podem ser cadastrados: ``{kind, label, uses_base_url}``, na ordem prevista."""
    return [
        {"kind": kind, "label": meta["label"], "uses_base_url": meta["uses_base_url"]}
        for kind, meta in CONNECTION_KINDS.items()
        if kind in _PROVIDERS
    ]
