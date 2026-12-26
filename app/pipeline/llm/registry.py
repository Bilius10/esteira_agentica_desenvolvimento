"""Registro dos provedores de LLM por tipo de conexão.

Por ora o único tipo é ``claude_cli``, que também é o padrão. Um tipo desconhecido gera um
erro definitivo (não repetido pelo retry) com a lista dos tipos disponíveis.
"""
from __future__ import annotations

from app.pipeline.llm.base import Provider
from app.pipeline.llm.claude_cli import ClaudeCliProvider
from app.pipeline.llm.errors import PermanentError

DEFAULT_CONNECTION = "claude_cli"

# Tipo de conexão -> provedor. Fica no nível do módulo para os testes trocarem a instância.
_PROVIDERS: dict[str, Provider] = {"claude_cli": ClaudeCliProvider()}


def get_provider(kind: str = DEFAULT_CONNECTION) -> Provider:
    """Provedor do tipo de conexão ``kind``; ``PermanentError`` se o tipo não existe."""
    provider = _PROVIDERS.get((kind or "").strip())
    if provider is None:
        available = ", ".join(sorted(_PROVIDERS))
        raise PermanentError(f"tipo de conexão desconhecido: {kind!r}. Disponíveis: {available}")
    return provider
