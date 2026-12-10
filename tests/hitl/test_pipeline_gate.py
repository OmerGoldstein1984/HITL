"""Gate wired into `build_pipeline` with default hooks and the default rules.

Success criterion 3a: each trigger routes a ticket to the queue and the queue item
records which trigger fired and why.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from sqlalchemy import Engine

from triage_hitl.agent import TriageContext
from triage_hitl.hitl.events import get_bus
from triage_hitl.hitl.queue import ReviewQueue
from triage_hitl.models import (
    Category,
    CustomerTier,
    HitlTrigger,
    ReviewItem,
    ReviewStatus,
    Settings,
    Severity,
    Ticket,
    TriageResult,
)
from triage_hitl.observability import NoopTracer, TraceHandle
from triage_hitl.pipeline import PipelineOutcome, build_pipeline
from triage_hitl.store import get_engine


class FakeAgent:
    """Returns a fixed AI answer."""

    def __init__(
        self,
        severity: Severity = Severity.SEV3,
        *,
        confidence: float = 0.95,
        needs_human: bool = False,
        reason: str | None = None,
    ) -> None:
        self.severity = severity
        self.confidence = confidence
        self.needs_human = needs_human
        self.reason = reason

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        return TriageResult(
            ticket_id=ticket.id,
            severity=self.severity,
            category=Category.BUG,
            team="platform",
            summary=ticket.subject,
            confidence=self.confidence,
            rationale="fake",
            needs_human=self.needs_human,
            needs_human_reason=self.reason,
        )


def make_ticket(subject: str, body: str = "Details inside.") -> Ticket:
    return Ticket(
        id="T-42", customer_id="C-1", customer_tier=CustomerTier.PRO, subject=subject, body=body
    )


async def run(tmp_path: Path, agent: FakeAgent, t: Ticket) -> tuple[PipelineOutcome, Engine]:
    settings = Settings(_env_file=None, db_path=tmp_path / "p.db")  # type: ignore[call-arg]
    engine = get_engine(settings)
    pipeline = build_pipeline(settings, agent=agent, tracer=NoopTracer(), engine=engine)
    return await pipeline.process(t), engine


def pending(engine: Engine) -> list[ReviewItem]:
    return ReviewQueue(engine).list(ReviewStatus.PENDING)


async def test_ai_flag_routes_to_queue(tmp_path: Path) -> None:
    agent = FakeAgent(needs_human=True, reason="cannot tell the impact")
    out, engine = await run(tmp_path, agent, make_ticket("Export is slow"))

    [item] = pending(engine)
    assert item.ticket.id == "T-42"
    assert [(h.trigger, h.reason) for h in item.triggers] == [
        (HitlTrigger.AI_FLAGGED, "cannot tell the impact")
    ]
    assert out.triggers == item.triggers and not out.paged


async def test_low_confidence_routes_to_queue(tmp_path: Path) -> None:
    _, engine = await run(tmp_path, FakeAgent(confidence=0.5), make_ticket("Export is slow"))

    [item] = pending(engine)
    [hit] = item.triggers
    assert hit.trigger is HitlTrigger.LOW_CONFIDENCE
    assert "0.50" in hit.reason and "0.70" in hit.reason


async def test_sev1_below_080_routes_to_queue_and_is_not_paged(tmp_path: Path) -> None:
    agent = FakeAgent(Severity.SEV1, confidence=0.79)
    out, engine = await run(tmp_path, agent, make_ticket("Checkout broken for everyone"))

    [item] = pending(engine)
    assert [h.trigger for h in item.triggers] == [HitlTrigger.LOW_CONFIDENCE]
    assert "0.80" in item.triggers[0].reason
    assert out.result.severity is Severity.SEV1 and not out.paged


async def test_rule_routes_to_queue(tmp_path: Path) -> None:
    t = make_ticket("Strange login emails", "We think there was a breach last night.")
    out, engine = await run(tmp_path, FakeAgent(Severity.SEV2), t)

    [item] = pending(engine)
    [hit] = item.triggers
    assert hit.trigger is HitlTrigger.RULE
    assert "Security keyword" in hit.reason
    assert not out.paged


async def test_disagreement_routes_to_queue(tmp_path: Path) -> None:
    # "down" sets a SEV1 floor; the AI said SEV3: gap of 2.
    out, engine = await run(tmp_path, FakeAgent(Severity.SEV3), make_ticket("Dashboard is down"))

    [item] = pending(engine)
    [hit] = item.triggers
    assert hit.trigger is HitlTrigger.DISAGREEMENT
    assert "sev3" in hit.reason and "sev1" in hit.reason and "outage-keywords" in hit.reason
    assert item.result.severity is Severity.SEV1  # final, clamped by the floor
    assert not out.paged


async def test_clean_sev2_is_paged_and_not_queued(tmp_path: Path) -> None:
    out, engine = await run(tmp_path, FakeAgent(Severity.SEV2), make_ticket("Export is slow"))

    assert out.triggers == []
    assert out.paged
    assert pending(engine) == []


async def test_retriage_does_not_duplicate(tmp_path: Path) -> None:
    agent = FakeAgent(confidence=0.5)
    await run(tmp_path, agent, make_ticket("Export is slow"))
    _, engine = await run(tmp_path, agent, make_ticket("Export is slow"))
    assert len(pending(engine)) == 1


async def test_queued_ticket_is_published_within_2s(tmp_path: Path) -> None:
    async with get_bus().subscribe() as events:
        _, engine = await run(tmp_path, FakeAgent(confidence=0.3), make_ticket("Export is slow"))
        event = await asyncio.wait_for(anext(events), timeout=2)
    [item] = pending(engine)
    assert event.type == "review.created"
    assert event.review_id == item.id and event.ticket_id == "T-42"
