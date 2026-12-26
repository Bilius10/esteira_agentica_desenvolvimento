"""Provedores de LLM da esteira.

* ``base``: contrato comum (pedido, resultado, ``Activity``, a interface ``Provider``, o
  cliente de modelo ``ModelClient`` com os eventos neutros, as mensagens e o ``History``);
* ``errors``: erros tipados, que o retry usa para decidir se repete a chamada;
* ``claude_cli``: provedor que roda o CLI do Claude;
* ``anthropic_api``: provedor da API da Anthropic (Messages), sobre o loop do harness;
* ``transport``: transporte HTTP comum dos provedores de API (SSE/NDJSON em pedaços, limpeza
  da chave nas mensagens de erro e proxy do sistema);
* ``registry``: devolve o provedor pelo tipo da conexão;
* ``tools``: ferramentas de leitura próprias da esteira (Read, Grep e Glob), presas ao workspace e sem provedor;
* ``activity``: detecção comum de "gerando a resposta" e dos caminhos citados na resposta;
* ``loop``: loop do harness, que conversa com um ``ModelClient`` até a resposta final;

Este ``__init__`` reexporta só o contrato e os erros. Quem precisa do registro ou de um
provedor importa ``app.pipeline.llm.registry``, ``app.pipeline.llm.claude_cli`` ou
``app.pipeline.llm.anthropic_api`` explicitamente; quem precisa do transporte importa
``app.pipeline.llm.transport``; e quem precisa das ferramentas ou do loop importa
``app.pipeline.llm.tools`` ou ``app.pipeline.llm.loop`` explicitamente. Nada disso é
reexportado: assim importar o contrato não carrega o httpx, nenhum provedor nem as
ferramentas.
"""
from app.pipeline.llm.base import (
    Activity,
    ActivityCallback,
    AgentRequest,
    AgentResult,
    AssistantMessage,
    FormatCheck,
    FormatRejected,
    History,
    Message,
    ModelClient,
    ModelEvent,
    Provider,
    StopReason,
    StreamEnd,
    TextDelta,
    ToolCall,
    ToolOutput,
    ToolResultsMessage,
    Usage,
    UserMessage,
)
from app.pipeline.llm.errors import (
    AgentStuckError,
    AuthError,
    ContextFullError,
    FormatNotDeliveredError,
    IncompleteResponseError,
    NoCreditError,
    PermanentError,
    ProviderError,
    RateLimitError,
    RefusalError,
    TransientError,
)

__all__ = [
    "Activity",
    "ActivityCallback",
    "AgentRequest",
    "AgentResult",
    "AgentStuckError",
    "AssistantMessage",
    "AuthError",
    "ContextFullError",
    "FormatCheck",
    "FormatNotDeliveredError",
    "FormatRejected",
    "History",
    "IncompleteResponseError",
    "Message",
    "ModelClient",
    "ModelEvent",
    "NoCreditError",
    "PermanentError",
    "Provider",
    "ProviderError",
    "RateLimitError",
    "RefusalError",
    "StopReason",
    "StreamEnd",
    "TextDelta",
    "ToolCall",
    "ToolOutput",
    "ToolResultsMessage",
    "TransientError",
    "Usage",
    "UserMessage",
]
