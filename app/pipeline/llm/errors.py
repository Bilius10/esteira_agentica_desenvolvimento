"""Erros tipados dos provedores de LLM.

Cada provedor traduz as falhas que conhece para uma destas classes, e o retry
(``app/pipeline/retry.py``) decide pelo tipo do erro, não pelo texto. Todas herdam de
``RuntimeError``: quem já trata ``RuntimeError`` continua funcionando.

O atributo de classe ``retryable`` diz se vale a pena tentar de novo. As mensagens nunca
incluem variáveis de ambiente nem chaves.

Uma chamada pode falhar depois de já ter gastado tokens. ``ProviderError.add_usage`` soma
esses tokens no próprio erro (``input_tokens`` e ``output_tokens``) e devolve o erro, para
quem lança poder escrever ``raise erro.add_usage(entrada, saida)``. Assim ``call_agent``
conta também o que foi gasto numa chamada que falhou no meio, sem mudar o ``__init__`` de
nenhuma classe.
"""
from __future__ import annotations

from typing import Any, Optional


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class ProviderError(RuntimeError):
    """Base dos erros de provedor. Por padrão não é repetido.

    ``input_tokens`` e ``output_tokens`` são os tokens já gastos quando a falha aconteceu
    (zero até alguém chamar ``add_usage``).
    """

    retryable: bool = False
    input_tokens: int = 0
    output_tokens: int = 0

    def add_usage(self, input_tokens: int, output_tokens: int) -> "ProviderError":
        """Soma os tokens gastos neste erro (valores negativos contam como zero) e devolve o
        próprio erro."""
        self.input_tokens = self.input_tokens + _count(input_tokens)
        self.output_tokens = self.output_tokens + _count(output_tokens)
        return self


class RateLimitError(ProviderError):
    """Limite temporário de uso (rate limit, quota, limite da conta): vale esperar e repetir.

    ``retry_after`` é a espera sugerida pelo provedor, em segundos; ``None`` quando ele não
    informa (aí vale a espera padrão do retry).
    """

    retryable = True

    def __init__(self, message: str, *, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class NoCreditError(ProviderError):
    """Conta sem saldo: repetir não adianta."""

    retryable = False


class AuthError(ProviderError):
    """Falha de autenticação ou login ausente: repetir não adianta."""

    retryable = False


class TransientError(ProviderError):
    """Falha passageira de rede ou do servidor (ex.: sobrecarga): vale repetir."""

    retryable = True


class PermanentError(ProviderError):
    """Erro definitivo: a mesma chamada falharia de novo."""

    retryable = False


class ContextFullError(PermanentError):
    """O contexto do modelo encheu: a conversa não cabe mais na janela do modelo."""

    retryable = False


class FormatNotDeliveredError(PermanentError):
    """O modelo não entregou a resposta no formato esperado depois das correções."""

    retryable = False


class AgentStuckError(PermanentError):
    """O agente repetiu as mesmas leituras e não entregou a resposta final."""

    retryable = False


class RefusalError(PermanentError):
    """O modelo recusou a resposta ou o provedor a bloqueou."""

    retryable = False


class IncompleteResponseError(PermanentError):
    """Resposta cortada além do máximo de continuações, ou vazia duas vezes."""

    retryable = False
