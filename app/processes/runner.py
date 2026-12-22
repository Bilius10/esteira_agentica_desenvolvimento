"""Execução de comandos externos sem travar o servidor.

``run_cmd`` é bloqueante. Dentro da esteira ele é chamado por ``offload``, que o leva
para uma thread: a API e os eventos ao vivo seguem respondendo durante um clone, um
build ou os testes. Se a run é interrompida, os comandos em andamento são encerrados
antes de a interrupção seguir, para não continuarem mexendo no workspace.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar

T = TypeVar("T")

# Tempo para um comando encerrar sozinho (ex.: git apagar um clone parcial).
STOP_GRACE_S = 5.0
INTERRUPTED = 130


class _Commands:
    """Comandos de uma chamada de ``offload``; permite encerrá-los de fora da thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._interrupted = False

    def start(self, args: list[str], cwd: Optional[Path]) -> Optional[subprocess.Popen]:
        """Inicia o comando em seu próprio grupo; None se já houve interrupção."""
        with self._lock:
            if self._interrupted:
                return None
            self._proc = subprocess.Popen(
                args, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, errors="replace", start_new_session=True,
            )
            return self._proc

    def finish(self) -> bool:
        """Marca o fim do comando atual. Retorna se houve interrupção."""
        with self._lock:
            self._proc = None
            return self._interrupted

    def signal(self, sig: signal.Signals) -> None:
        """Sinaliza o comando atual e seus filhos."""
        with self._lock:
            if self._proc is not None:
                try:
                    os.killpg(self._proc.pid, sig)
                except ProcessLookupError:
                    pass

    def interrupt(self) -> None:
        with self._lock:
            self._interrupted = True
        self.signal(signal.SIGTERM)


_current: contextvars.ContextVar[Optional[_Commands]] = contextvars.ContextVar(
    "esteira_commands", default=None)


def run_cmd(args: list[str], cwd: Optional[Path] = None, timeout: int = 300) -> tuple[int, str]:
    """Executa um comando e retorna (returncode, stdout+stderr)."""
    commands = _current.get() or _Commands()
    try:
        proc = commands.start(args, cwd)
    except FileNotFoundError:
        return 127, f"comando não encontrado: {args[0]}"
    if proc is None:
        return INTERRUPTED, "interrompido pelo usuário"

    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        commands.signal(signal.SIGTERM)
        try:
            out, err = proc.communicate(timeout=STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            commands.signal(signal.SIGKILL)
            out, err = proc.communicate()
    interrupted = commands.finish()
    if timed_out:
        return 124, f"timeout após {timeout}s: {' '.join(args)}"
    if interrupted:
        return INTERRUPTED, "interrompido pelo usuário"
    return proc.returncode, (out or "") + (err or "")


async def offload(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Executa ``fn`` em uma thread. ``fn`` não deve emitir logs nem eventos da run."""
    commands = _Commands()

    def call() -> T:
        _current.set(commands)
        return fn(*args, **kwargs)

    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, contextvars.copy_context().run, call)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        commands.interrupt()
        await _wait_stopped(future, commands)
        raise


async def _wait_stopped(future: asyncio.Future, commands: _Commands) -> None:
    """Espera a thread terminar, forçando o encerramento após ``STOP_GRACE_S``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STOP_GRACE_S
    while not future.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            commands.signal(signal.SIGKILL)
        try:
            await asyncio.wait([future], timeout=max(remaining, 0.2))
        except asyncio.CancelledError:
            continue  # um segundo "Parar" não abandona o comando
    if not future.cancelled():
        future.exception()  # já interrompido: o erro da thread não interessa mais
