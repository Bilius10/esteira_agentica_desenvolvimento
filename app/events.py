"""Barramento de eventos por execução (pub/sub) para streaming em tempo real.

A engine publica eventos; cada cliente SSE assina uma fila e recebe o fluxo.
Tipos de evento consumidos pela UI de acompanhamento:

* ``run``        — mudança de status/estatísticas da execução
* ``step``       — mudança de estado de uma etapa (status, attempt, extra)
* ``log``        — nova linha de log em uma etapa
* ``checkpoint`` — plano aguardando aprovação (task-04)
* ``diff``       — diff unificado dos arquivos alterados (task-06)
* ``ci``         — atualização dos jobs de CI (task-11)
"""
from __future__ import annotations

import asyncio
import time
from typing import Any


def now_ts() -> str:
    """Timestamp HH:MM:SS para as linhas de log."""
    return time.strftime("%H:%M:%S")


class EventBus:
    """Pub/sub assíncrono simples, por execução."""

    def __init__(self) -> None:
        self._subscribers: list[asyncio.Queue] = []
        self._history: list[dict[str, Any]] = []
        self._closed = False

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        # Reenvia o histórico para quem chega depois (reconexão/aba nova).
        for ev in self._history:
            q.put_nowait(ev)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subscribers:
            self._subscribers.remove(q)

    def publish(self, event: dict[str, Any]) -> None:
        self._history.append(event)
        for q in list(self._subscribers):
            q.put_nowait(event)

    def close(self) -> None:
        self._closed = True
        self.publish({"type": "end"})

    @property
    def closed(self) -> bool:
        return self._closed
