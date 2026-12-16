"""In-process async pub/sub for review events (feeds the SSE review stream)."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from types import TracebackType
from typing import Final, Literal, Self

from pydantic import BaseModel, Field

from triage_hitl.models import Severity, TriggerHit, utcnow
from triage_hitl.observability import get_logger

__all__ = [
    "DEFAULT_MAXSIZE",
    "EventBus",
    "EventType",
    "ReviewEvent",
    "Subscription",
    "get_bus",
]

log = get_logger(__name__)

DEFAULT_MAXSIZE: Final = 100

EventType = Literal["review.created", "review.resolved"]


class ReviewEvent(BaseModel):
    """A change in the review queue."""

    type: EventType
    review_id: str
    ticket_id: str
    severity: Severity
    triggers: list[TriggerHit] = []
    at: datetime = Field(default_factory=utcnow)


class Subscription:
    """One subscriber: an async iterator of events."""

    def __init__(self, bus: EventBus, maxsize: int) -> None:
        self._bus = bus
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue[ReviewEvent | None] = asyncio.Queue(maxsize=maxsize)
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def _offer(self, event: ReviewEvent) -> None:
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._put(event)
        else:
            self._loop.call_soon_threadsafe(self._put, event)

    def _put(self, event: ReviewEvent | None) -> None:
        if self._closed and event is not None:
            return
        if self._queue.full():
            self._queue.get_nowait()
            self._bus._note_dropped()
        self._queue.put_nowait(event)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> ReviewEvent:
        if self._closed and self._queue.empty():
            raise StopAsyncIteration
        event = await self._queue.get()
        if event is None:
            raise StopAsyncIteration
        return event

    async def aclose(self) -> None:
        """Unsubscribe."""
        if self._closed:
            return
        self._closed = True
        self._bus._remove(self)
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(None)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()


class EventBus:
    """Fan-out of `ReviewEvent`s to every live subscriber."""

    def __init__(self, maxsize: int = DEFAULT_MAXSIZE) -> None:
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        self._maxsize = maxsize
        self._subs: set[Subscription] = set()
        self._lock = threading.Lock()
        self._dropped = 0

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    @property
    def dropped(self) -> int:
        """Events discarded because a subscriber's buffer was full."""
        return self._dropped

    def subscribe(self) -> Subscription:
        """Register a subscriber on the running loop."""
        sub = Subscription(self, self._maxsize)
        with self._lock:
            self._subs.add(sub)
        return sub

    def publish(self, event: ReviewEvent) -> None:
        """Deliver to every subscriber."""
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            try:
                sub._offer(event)
            except RuntimeError:
                self._remove(sub)
            except Exception:
                log.exception("event delivery failed", extra={"event": event.type})

    def _remove(self, sub: Subscription) -> None:
        with self._lock:
            self._subs.discard(sub)

    def _note_dropped(self) -> None:
        with self._lock:
            self._dropped += 1


_default_bus: EventBus | None = None
_default_lock = threading.Lock()


def get_bus() -> EventBus:
    """The process-wide bus shared by the gate, the queue, and the SSE endpoint."""
    global _default_bus
    with _default_lock:
        if _default_bus is None:
            _default_bus = EventBus()
        return _default_bus
