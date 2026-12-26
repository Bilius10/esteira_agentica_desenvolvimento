"""Provedores de LLM da esteira.

* ``base``: contrato comum (pedido, resultado, ``Activity`` e a interface ``Provider``);
* ``errors``: erros tipados, que o retry usa para decidir se repete a chamada;
* ``claude_cli``: provedor que roda o CLI do Claude;
* ``registry``: devolve o provedor pelo tipo da conexão;
* ``tools``: ferramentas de leitura próprias da esteira (Read, Grep e Glob), presas ao workspace e sem provedor;

Este ``__init__`` reexporta só o contrato e os erros. Quem precisa do registro ou de um
provedor importa ``app.pipeline.llm.registry`` ou ``app.pipeline.llm.claude_cli``
explicitamente, e quem precisa das ferramentas importa ``app.pipeline.llm.tools``
explicitamente: assim importar o contrato não carrega nenhum provedor nem as ferramentas.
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
