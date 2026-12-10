"""EventBus: in-process pub/sub for review events."""

from __future__ import annotations

import asyncio
import threading

import pytest

from triage_hitl.hitl.events import EventBus, ReviewEvent, get_bus
from triage_hitl.models import HitlTrigger, Severity, TriggerHit


def event(review_id: str = "R-1", kind: str = "review.created") -> ReviewEvent:
    return ReviewEvent(
        type=kind,  # type: ignore[arg-type]
        review_id=review_id,
        ticket_id="T-1",
        severity=Severity.SEV2,
        triggers=[TriggerHit(trigger=HitlTrigger.LOW_CONFIDENCE, reason="low")],
    )


async def test_subscriber_receives_published_event() -> None:
    bus = EventBus()
    async with bus.subscribe() as events:
        bus.publish(event("R-1"))
        got = await asyncio.wait_for(anext(events), timeout=2)
    assert got.review_id == "R-1"
    assert got.type == "review.created"
    assert got.at.tzinfo is not None


async def test_every_subscriber_gets_its_own_copy() -> None:
    bus = EventBus()
    async with bus.subscribe() as a, bus.subscribe() as b:
        bus.publish(event("R-7"))
        got_a = await asyncio.wait_for(anext(a), timeout=2)
        got_b = await asyncio.wait_for(anext(b), timeout=2)
    assert got_a.review_id == got_b.review_id == "R-7"


async def test_publish_without_subscribers_is_a_no_op() -> None:
    EventBus().publish(event())  # must not raise


async def test_overflow_drops_oldest() -> None:
    bus = EventBus(maxsize=2)
    async with bus.subscribe() as events:
        for i in range(1, 4):
            bus.publish(event(f"R-{i}"))
        first = await asyncio.wait_for(anext(events), timeout=2)
        second = await asyncio.wait_for(anext(events), timeout=2)
    assert [first.review_id, second.review_id] == ["R-2", "R-3"]
    assert bus.dropped == 1


async def test_closed_subscriber_is_removed() -> None:
    bus = EventBus()
    sub = bus.subscribe()
    assert bus.subscriber_count == 1
    await sub.aclose()
    assert bus.subscriber_count == 0
    bus.publish(event())  # nothing to deliver to; no error


async def test_context_manager_exit_unsubscribes_even_on_error() -> None:
    bus = EventBus()
    with pytest.raises(RuntimeError):
        async with bus.subscribe():
            assert bus.subscriber_count == 1
            raise RuntimeError("boom")
    assert bus.subscriber_count == 0


async def test_iteration_ends_after_close() -> None:
    bus = EventBus()
    sub = bus.subscribe()
    await sub.aclose()
    with pytest.raises(StopAsyncIteration):
        await anext(sub)


async def test_publish_from_another_thread_is_delivered() -> None:
    bus = EventBus()
    async with bus.subscribe() as events:
        worker = threading.Thread(target=bus.publish, args=(event("R-thread"),))
        worker.start()
        got = await asyncio.wait_for(anext(events), timeout=2)
        worker.join()
    assert got.review_id == "R-thread"


def test_publish_to_a_dead_loop_never_raises() -> None:
    bus = EventBus()
    loop = asyncio.new_event_loop()

    async def make_sub() -> None:
        bus.subscribe()  # never closed

    loop.run_until_complete(make_sub())
    loop.close()
    assert bus.subscriber_count == 1
    bus.publish(event())  # loop is closed: subscriber is dropped, no exception
    assert bus.subscriber_count == 0


def test_default_bus_is_shared() -> None:
    assert get_bus() is get_bus()
