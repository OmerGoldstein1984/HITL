"""ReviewQueue: SQLite-backed review items, decisions, and bus events."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import Engine

from triage_hitl.hitl.events import EventBus
from triage_hitl.hitl.queue import (
    ReviewAlreadyResolvedError,
    ReviewNotFoundError,
    ReviewQueue,
)
from triage_hitl.models import (
    Category,
    CustomerTier,
    HitlTrigger,
    ReviewDecision,
    ReviewStatus,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)
from triage_hitl.store import get_engine, init_db


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(path=tmp_path / "q.db")
    init_db(eng)
    return eng


def ticket(ticket_id: str = "T-1", subject: str = "Export is slow") -> Ticket:
    return Ticket(
        id=ticket_id,
        customer_id="C-1",
        customer_tier=CustomerTier.PRO,
        subject=subject,
        body="CSV export takes minutes.",
    )


def result(ticket_id: str = "T-1", severity: Severity = Severity.SEV3) -> TriageResult:
    return TriageResult(
        ticket_id=ticket_id,
        severity=severity,
        category=Category.PERFORMANCE,
        team="data",
        summary="slow export",
        confidence=0.5,
        rationale="fake",
    )


LOW = TriggerHit(trigger=HitlTrigger.LOW_CONFIDENCE, reason="confidence 0.50 < 0.70")
FLAG = TriggerHit(trigger=HitlTrigger.AI_FLAGGED, reason="unsure")


def decision(review_id: str, severity: Severity = Severity.SEV2) -> ReviewDecision:
    return ReviewDecision(
        review_id=review_id,
        severity=severity,
        category=Category.PERFORMANCE,
        team="data",
        accepted_ai=False,
        reviewer="alice",
        notes="customer is blocked",
    )


def test_enqueue_persists_a_pending_item(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    item = queue.enqueue(ticket(), result(), [LOW])

    assert item.status is ReviewStatus.PENDING
    stored = queue.get(item.id)
    assert stored == item
    assert stored is not None and stored.triggers == [LOW]
    assert stored.created_at.tzinfo is not None


def test_get_unknown_returns_none(engine: Engine) -> None:
    assert ReviewQueue(engine, EventBus()).get("R-missing") is None


def test_enqueue_is_idempotent_per_ticket(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    first = queue.enqueue(ticket(), result(severity=Severity.SEV3), [LOW])
    second = queue.enqueue(ticket(), result(severity=Severity.SEV2), [FLAG, LOW])

    assert second.id == first.id
    assert queue.count(ReviewStatus.PENDING) == 1
    stored = queue.get(first.id)
    assert stored is not None
    assert stored.result.severity is Severity.SEV2
    assert stored.triggers == [FLAG, LOW]


def test_enqueue_after_resolve_opens_a_new_review(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    first = queue.enqueue(ticket(), result(), [LOW])
    queue.resolve(first.id, decision(first.id))

    again = queue.enqueue(ticket(), result(), [LOW])
    assert again.id != first.id
    assert queue.count(ReviewStatus.PENDING) == 1
    assert queue.count(ReviewStatus.RESOLVED) == 1


def test_list_is_newest_first_filtered_and_limited(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    ids = [queue.enqueue(ticket(f"T-{i}"), result(f"T-{i}"), [LOW]).id for i in range(3)]
    queue.resolve(ids[0], decision(ids[0]))

    assert [i.id for i in queue.list()] == [ids[2], ids[1]]
    assert [i.id for i in queue.list(limit=1)] == [ids[2]]
    assert [i.id for i in queue.list(ReviewStatus.RESOLVED)] == [ids[0]]
    assert [i.id for i in queue.list(None)] == [ids[2], ids[1], ids[0]]
    assert queue.count(None) == 3


def test_resolve_marks_resolved_and_stores_decision(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    item = queue.enqueue(ticket(), result(), [LOW])

    resolved = queue.resolve(item.id, decision(item.id))

    assert resolved.status is ReviewStatus.RESOLVED
    assert queue.count(ReviewStatus.PENDING) == 0
    stored = queue.get(item.id)
    assert stored is not None and stored.status is ReviewStatus.RESOLVED
    [row] = list(queue.decisions())
    assert row.item.id == item.id
    assert row.decision.severity is Severity.SEV2
    assert row.decision.reviewer == "alice"
    assert row.resolved_at.tzinfo is not None


def test_resolve_twice_raises(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    item = queue.enqueue(ticket(), result(), [LOW])
    queue.resolve(item.id, decision(item.id))

    with pytest.raises(ReviewAlreadyResolvedError, match=item.id):
        queue.resolve(item.id, decision(item.id, Severity.SEV1))
    [row] = list(queue.decisions())
    assert row.decision.severity is Severity.SEV2  # first decision kept


def test_resolve_unknown_raises(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    with pytest.raises(ReviewNotFoundError):
        queue.resolve("R-nope", decision("R-nope"))


def test_resolve_rejects_decision_for_another_review(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    item = queue.enqueue(ticket(), result(), [LOW])
    with pytest.raises(ValueError, match="review_id"):
        queue.resolve(item.id, decision("R-other"))


def test_decision_exports_as_labeled_record(engine: Engine) -> None:
    queue = ReviewQueue(engine, EventBus())
    item = queue.enqueue(ticket(), result(), [LOW])
    queue.resolve(item.id, decision(item.id))

    [row] = list(queue.decisions())
    record = row.to_eval_record()
    assert record.id == "T-1"
    assert record.subject == "Export is slow"
    assert record.expected_severity is Severity.SEV2
    assert record.expected_team == "data"
    assert record.source == "human_review"
    assert record.notes == "customer is blocked"


async def test_enqueue_publishes_review_created_within_2s(engine: Engine) -> None:
    bus = EventBus()
    queue = ReviewQueue(engine, bus)
    async with bus.subscribe() as events:
        item = queue.enqueue(ticket(), result(severity=Severity.SEV2), [LOW])
        got = await asyncio.wait_for(anext(events), timeout=2)

    assert got.type == "review.created"
    assert got.review_id == item.id
    assert got.ticket_id == "T-1"
    assert got.severity is Severity.SEV2
    assert got.triggers == [LOW]


async def test_resolve_publishes_review_resolved(engine: Engine) -> None:
    bus = EventBus()
    queue = ReviewQueue(engine, bus)
    item = queue.enqueue(ticket(), result(), [LOW])
    async with bus.subscribe() as events:
        queue.resolve(item.id, decision(item.id))
        got = await asyncio.wait_for(anext(events), timeout=2)

    assert got.type == "review.resolved"
    assert got.review_id == item.id
    assert got.severity is Severity.SEV2  # the human's severity
