"""Retry para falhas transientes: quota/rate-limit do LLM e rede/git.

Dois modos:
- ``retry_agent_call``: async, usa ``asyncio.sleep`` entre tentativas — não bloqueia
  o event loop enquanto aguarda a quota refill (pode ser minutos).
- ``retry_git``: síncrono, usa ``time.sleep`` — adequado para erros de rede em ops
  git/gh, onde o tempo de espera é curto (segundos) e as chamadas já bloqueavam.
"""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Optional, TypeVar

T = TypeVar("T")

# Padrões que indicam rate-limit ou quota esgotada no CLI do Claude.
_QUOTA_PATTERNS = (
    "rate_limit_error",
    "overloaded_error",
    "overloaded",
    "529",
    "too many requests",
    "quota",
    "rate limit",
    "usage limit",
    "exceeded",
)

# Padrões que indicam falha transiente de rede em operações git/gh.
_GIT_NET_PATTERNS = (
    "connection refused",
    "could not resolve host",
    "network is unreachable",
    "timeout",
    "ssl error",
    "unable to connect",
    "failed to connect",
    "recv failure",
    "connection reset",
    "timed out",
    "temporary failure",
    "ssh: connect",
    "curl error",
)


def is_quota_error(msg: str) -> bool:
    low = msg.lower()
    return any(p in low for p in _QUOTA_PATTERNS)


def is_git_transient_error(output: str) -> bool:
    low = output.lower()
    return any(p in low for p in _GIT_NET_PATTERNS)


async def retry_agent_call(
    coro_factory: Callable[[], Awaitable[T]],
    *,
    max_attempts: int,
    wait_s: float,
    on_retry: Optional[Callable[[int, int, float], None]] = None,
) -> T:
    """Reexecuta ``coro_factory()`` em caso de erro de quota/rate-limit do LLM.

    Usa ``asyncio.sleep`` entre tentativas — o event loop não é bloqueado.
    Lança a última exceção se todas as tentativas falharem.
    Erros não retryáveis (JSON inválido, parâmetro errado) são relançados imediatamente.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return await coro_factory()
        except RuntimeError as exc:
            msg = str(exc)
            if attempt < max_attempts and is_quota_error(msg):
                if on_retry:
                    on_retry(attempt, max_attempts, wait_s)
                await asyncio.sleep(wait_s)
            else:
                raise


def retry_git(
    fn: Callable[[], tuple[bool, str]],
    *,
    max_attempts: int,
    wait_s: float,
    on_retry: Optional[Callable[[int, int, float], None]] = None,
) -> tuple[bool, str]:
    """Reexecuta ``fn()`` em caso de erro transiente de rede em ops git/gh.

    ``fn`` deve retornar ``(ok, output)`` como as funções de ``git_ops``.
    Usa ``time.sleep`` — adequado pois as chamadas git já são bloqueantes.
    """
    ok, out = False, ""
    for attempt in range(1, max_attempts + 1):
        ok, out = fn()
        if ok or attempt >= max_attempts or not is_git_transient_error(out):
            return ok, out
        if on_retry:
            on_retry(attempt, max_attempts, wait_s)
        time.sleep(wait_s)
    return ok, out
