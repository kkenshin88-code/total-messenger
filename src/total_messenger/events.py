"""SSE 이벤트 버스: 최근 이벤트를 링 버퍼에 두고 Last-Event-ID 이후를 다시 보낸다."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Event:
    id: int
    type: str
    data: dict[str, Any]

    def encode(self) -> str:
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        return f"id: {self.id}\nevent: {self.type}\ndata: {payload}\n\n"


class EventBus:
    def __init__(self, maxlen: int = 2000) -> None:
        self._events: deque[Event] = deque(maxlen=maxlen)
        self._next_id = 1
        self._cond = asyncio.Condition()

    @property
    def last_id(self) -> int:
        return self._next_id - 1

    async def publish(self, type_: str, data: dict[str, Any]) -> Event:
        async with self._cond:
            ev = Event(self._next_id, type_, data)
            self._next_id += 1
            self._events.append(ev)
            self._cond.notify_all()
            return ev

    def since(self, last_id: int) -> list[Event] | None:
        """last_id 이후 이벤트. 버퍼에서 이미 밀려나 이어 줄 수 없으면 None."""
        if last_id >= self.last_id:
            return []
        if self._events and last_id < self._events[0].id - 1:
            return None
        return [e for e in self._events if e.id > last_id]

    async def wait(self, last_id: int, timeout: float) -> None:
        async with self._cond:
            try:
                await asyncio.wait_for(self._cond.wait_for(lambda: self.last_id > last_id), timeout)
            except TimeoutError:
                pass


async def sse_stream(
    bus: EventBus,
    last_id: int,
    is_disconnected: Callable[[], Awaitable[bool]],
    ping_interval: float = 15.0,
) -> AsyncIterator[str]:
    yield "retry: 3000\n\n"
    while True:
        events = bus.since(last_id)
        if events is None:
            # 클라이언트가 너무 오래 끊겨 있었다: 전체를 다시 불러오게 한다.
            last_id = bus.last_id
            yield f"id: {last_id}\nevent: reset\ndata: {{}}\n\n"
        else:
            for ev in events:
                yield ev.encode()
                last_id = ev.id
        if await is_disconnected():
            return
        before = last_id
        await bus.wait(last_id, ping_interval)
        if bus.last_id == before:
            yield ": ping\n\n"
