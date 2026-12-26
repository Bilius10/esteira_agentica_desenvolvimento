"""Retry para falhas transientes: limite temporário/falha passageira do LLM e rede/git.

- ``retry_agent_call``: reexecuta uma chamada quando o provedor lança um erro tipado
  repetível (limite temporário ou falha passageira). Tem dois usos: ``call_agent``, em volta
  de ``provider.run`` para os provedores sem ``handles_retries`` (ex.: Claude por CLI), e o
  loop do harness (``app/pipeline/llm/loop.py``), que repete só a chamada ao modelo que
  falhou, com o mesmo histórico.
- ``retry_git``: reexecuta uma operação git/gh (em uma thread) após erro de rede.

Nenhum dos dois bloqueia o event loop.
"""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Optional, TypeVar

from app.pipeline.llm.errors import ProviderError
from app.processes.runner import offload

T = TypeVar("T")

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
    """Reexecuta ``coro_factory()`` quando o provedor lança um erro repetível.

    Repete só o limite temporário e a falha passageira (``retryable``). A espera é o
    ``retry_after`` do erro, quando ele informa (e é >= 0), e ``wait_s`` quando não informa.
    ``on_retry`` é avisado de cada nova tentativa com (tentativa, máximo, espera). Usa
    ``asyncio.sleep`` entre tentativas — o event loop não é bloqueado. Lança a última
    exceção se todas as tentativas falharem. Sem saldo, autenticação, erro definitivo e
    erros sem tipo (ex.: JSON inválido) são relançados na hora.

    A mesma política vale nos dois usos: ``call_agent`` (em volta de ``provider.run``, para
    os provedores sem ``handles_retries``) e o loop do harness, que a usa para repetir uma
    única chamada ao modelo. Ao mudar esta função, considere os dois.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return await coro_factory()
        except ProviderError as exc:
            if not exc.retryable or attempt >= max_attempts:
                raise
            retry_after = getattr(exc, "retry_after", None)
            wait = retry_after if retry_after is not None and retry_after >= 0 else wait_s
            if on_retry:
                on_retry(attempt, max_attempts, wait)
            await asyncio.sleep(wait)


async def retry_git(
    fn: Callable[[], tuple[bool, str]],
    *,
    max_attempts: int,
    wait_s: float,
    on_retry: Optional[Callable[[int, int, float], None]] = None,
) -> tuple[bool, str]:
    """Reexecuta ``fn()`` em caso de erro transiente de rede em ops git/gh.

    ``fn`` deve retornar ``(ok, output)`` como as funções de ``git_ops``.
    ``fn`` roda em uma thread; ``on_retry`` roda no event loop e pode emitir logs.
    """
    ok, out = False, ""
    for attempt in range(1, max_attempts + 1):
        ok, out = await offload(fn)
        if ok or attempt >= max_attempts or not is_git_transient_error(out):
            return ok, out
        if on_retry:
            on_retry(attempt, max_attempts, wait_s)
        await asyncio.sleep(wait_s)
    return ok, out
