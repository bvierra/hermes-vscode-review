"""In-process pub/sub: one publisher, any number of WebSocket readers.

The broker publishes from request handlers, on the event loop; each connected
VS Code window holds a subscription and drains it. A window that stops reading
— a laptop asleep, a stalled socket — must never hold a request handler up, so
publishing never blocks and never raises: an overflowing subscriber loses its
oldest events and is told how many, which is enough for the extension to
re-read the tree and carry on.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

__all__ = ["Event", "EventHub", "Subscription"]

#: Events a single subscriber may fall behind by before the oldest are dropped.
DEFAULT_BACKLOG = 256


@dataclass(frozen=True, slots=True)
class Event:
    type: str
    payload: dict[str, Any] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {"type": self.type, "payload": self.payload}


class Subscription:
    """One reader's view of the stream, from the moment it subscribed."""

    def __init__(self, backlog: int = DEFAULT_BACKLOG) -> None:
        self._queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=backlog)
        #: Events dropped because this reader fell behind, counted from the
        #: moment it subscribed. A running total, not a per-read one: reading
        #: does not reset it, so a reader that reports it to its window can
        #: tell a fresh lapse from one it has already shown by the number
        #: having gone up.
        self.dropped = 0

    def _offer(self, event: Event) -> None:
        while True:
            try:
                self._queue.put_nowait(event)
                return
            except asyncio.QueueFull:
                # Drop the oldest, not the newest: the latest state of the
                # world is the part worth keeping.
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._queue.get_nowait()
                    self.dropped += 1

    async def get(self) -> Event:
        return await self._queue.get()

    def get_nowait(self) -> Event | None:
        try:
            return self._queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> Event:
        return await self.get()


class EventHub:
    """Fan-out of events to every live subscription."""

    def __init__(self, backlog: int = DEFAULT_BACKLOG) -> None:
        self._backlog = backlog
        self._subscriptions: set[Subscription] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscriptions)

    def publish(self, type_: str, payload: dict[str, Any] | None = None) -> Event:
        """Hand one event to every subscriber. Never blocks, never raises."""
        event = Event(type_, payload or {})
        for subscription in tuple(self._subscriptions):
            subscription._offer(event)
        return event

    @contextlib.contextmanager
    def subscribe(self) -> Iterator[Subscription]:
        """A subscription for the duration of the block; dropped on the way out
        so a disconnected window stops costing anything."""
        subscription = Subscription(self._backlog)
        self._subscriptions.add(subscription)
        try:
            yield subscription
        finally:
            self._subscriptions.discard(subscription)
