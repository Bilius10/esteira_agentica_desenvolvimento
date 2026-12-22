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
    """Pub/sub assíncrono simples, por execução.

    Cada evento recebe um ``id`` monotônico. Na (re)conexão o cliente SSE manda
    o cabeçalho ``Last-Event-ID`` e recebe **apenas os eventos novos** — assim um
    reconnect do EventSource não reprocessa o histórico inteiro (o que reabria o
    modal de checkpoint com um plano velho). Um cliente novo (sem Last-Event-ID,
    ``last_id=0``) recebe todo o histórico para reconstruir o estado atual.
    """

    def __init__(self) -> None:
        self._subscribers: list[asyncio.Queue] = []
        self._history: list[tuple[int, dict[str, Any]]] = []
        self._seq = 0
        self._closed = False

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
        self._seq += 1
        item = (self._seq, event)
        self._history.append(item)
        for q in list(self._subscribers):
            q.put_nowait(item)

    def close(self) -> None:
        self._closed = True
        self.publish({"type": "end"})

    @property
    def closed(self) -> bool:
        return self._closed


global_bus = EventBus()
