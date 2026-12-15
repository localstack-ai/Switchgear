"""In-memory event bus + ring buffer for SSE and /api/logs."""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any, Callable, Optional


class EventBus:
    def __init__(self, ring_size: int = 2000):
        self.ring_size = ring_size
        self._ring: deque = deque(maxlen=ring_size)
        self._subscribers: list[asyncio.Queue] = []

    def publish(self, event_type: str, data: Optional[dict] = None) -> dict:
        entry = {
            "type": event_type,
            "data": data or {},
            "ts": time.time(),
            "prefix": "[switchgear]",
        }
        self._ring.append(entry)
        for q in list(self._subscribers):
            try:
                q.put_nowait(entry)
            except Exception:
                pass
        return entry

    def recent(self, limit: int = 100) -> list:
        items = list(self._ring)
        return items[-limit:] if limit else items

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass

    def clear(self):
        self._ring.clear()

    def __len__(self) -> int:
        return len(self._ring)

    def __bool__(self) -> bool:
        # an empty bus is still a valid bus (avoid `events or EventBus()` discarding it)
        return True
