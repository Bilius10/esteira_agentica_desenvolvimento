"""Erros tipados dos provedores de LLM.

Cada provedor traduz as falhas que conhece para uma destas classes, e o retry
(``app/pipeline/retry.py``) decide pelo tipo do erro, não pelo texto. Todas herdam de
``RuntimeError``: quem já trata ``RuntimeError`` continua funcionando.

O atributo de classe ``retryable`` diz se vale a pena tentar de novo. As mensagens nunca
incluem variáveis de ambiente nem chaves.
"""
from __future__ import annotations

from typing import Optional


class ProviderError(RuntimeError):
    """Base dos erros de provedor. Por padrão não é repetido."""

    retryable: bool = False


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
