"""Barramento de eventos por execução (pub/sub) para streaming em tempo real.

A engine publica eventos; cada cliente SSE assina uma fila e recebe o fluxo.
Tipos de evento consumidos pela UI de acompanhamento:

* ``run``        — mudança de status/estatísticas da execução
* ``step``       — mudança de estado de uma etapa (status, attempt, extra)
* ``log``        — nova linha de log em uma etapa
* ``context``    — artefato .md gravado por um agente
* ``diff``       — diff unificado dos arquivos alterados (task-06)
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any

# O histórico só cobre a janela entre ler o estado e assinar os eventos. Quem perde a
# conexão por mais tempo recarrega o estado inteiro.
_HISTORY_SIZE = 1000


def now_ts() -> str:
    """Timestamp HH:MM:SS para as linhas de log."""
    return time.strftime("%H:%M:%S")


class EventBus:
    """Pub/sub assíncrono simples.

    Cada evento recebe um ``id`` monotônico. O cliente lê o estado atual (que traz o
    ``last_event_id``) e assina a partir dele, recebendo só o que veio depois.
    """

    def __init__(self) -> None:
        self._subscribers: list[asyncio.Queue] = []
        self._history: deque[tuple[int, dict[str, Any]]] = deque(maxlen=_HISTORY_SIZE)
        self.last_id = 0

    def subscribe(self, last_id: int = 0) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        # Só reenvia o que o cliente ainda não viu (id > last_id).
        for eid, ev in self._history:
            if eid > last_id:
                q.put_nowait((eid, ev))
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subscribers:
            self._subscribers.remove(q)

    def publish(self, event: dict[str, Any]) -> None:
        self.last_id += 1
        item = (self.last_id, event)
        self._history.append(item)
        for q in list(self._subscribers):
            q.put_nowait(item)


global_bus = EventBus()
