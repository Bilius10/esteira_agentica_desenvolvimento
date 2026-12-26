"""Provedores de LLM da esteira.

* ``base``: contrato comum (pedido, resultado, ``Activity`` e a interface ``Provider``);
* ``errors``: erros tipados, que o retry usa para decidir se repete a chamada;
* ``claude_cli``: provedor que roda o CLI do Claude;
* ``registry``: devolve o provedor pelo tipo da conexão.

Este ``__init__`` reexporta só o contrato e os erros. Quem precisa do registro ou de um
provedor importa ``app.pipeline.llm.registry`` ou ``app.pipeline.llm.claude_cli``
explicitamente: assim importar o contrato não carrega nenhum provedor.
"""
from app.pipeline.llm.base import Activity, ActivityCallback, AgentRequest, AgentResult, Provider
from app.pipeline.llm.errors import (
    AuthError,
    NoCreditError,
    PermanentError,
    ProviderError,
    RateLimitError,
    TransientError,
)

__all__ = [
    "Activity",
    "ActivityCallback",
    "AgentRequest",
    "AgentResult",
    "AuthError",
    "NoCreditError",
    "PermanentError",
    "Provider",
    "ProviderError",
    "RateLimitError",
    "TransientError",
]
