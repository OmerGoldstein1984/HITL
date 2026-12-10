"""Pure gate logic: `evaluate(raw, final, post, settings)` and the hook wrapper."""

from __future__ import annotations

import asyncio
from pathlib import Path

from triage_hitl.hitl.events import EventBus
from triage_hitl.hitl.gate import GateHook, build_hook, evaluate
from triage_hitl.hitl.queue import ReviewQueue
from triage_hitl.models import (
    Category,
    CustomerTier,
    HitlTrigger,
    ReviewStatus,
    Settings,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)
from triage_hitl.observability import NoopTracer
from triage_hitl.rules import RuleOutcome
from triage_hitl.store import get_engine, init_db

SETTINGS = Settings(_env_file=None)  # type: ignore[call-arg]


def result(
    severity: Severity = Severity.SEV3,
    *,
    confidence: float = 0.95,
    needs_human: bool = False,
    reason: str | None = None,
) -> TriageResult:
    return TriageResult(
        ticket_id="T-1",
        severity=severity,
        category=Category.BUG,
        team="platform",
        summary="s",
        confidence=confidence,
        rationale="r",
        needs_human=needs_human,
        needs_human_reason=reason,
    )


def kinds(hits: list[TriggerHit]) -> list[HitlTrigger]:
    return [h.trigger for h in hits]


# --- evaluate ------------------------------------------------------------------


def test_clean_result_has_no_triggers() -> None:
    raw = result()
    assert evaluate(raw, raw, RuleOutcome(), SETTINGS) == []


def test_ai_flag_uses_model_reason() -> None:
    raw = result(needs_human=True, reason="ambiguous impact")
    hits = evaluate(raw, raw, RuleOutcome(), SETTINGS)
    assert hits == [TriggerHit(trigger=HitlTrigger.AI_FLAGGED, reason="ambiguous impact")]


def test_ai_flag_without_reason_says_unspecified() -> None:
    raw = result(needs_human=True)
    [hit] = evaluate(raw, raw, RuleOutcome(), SETTINGS)
    assert hit.reason == "unspecified"


def test_low_confidence_uses_default_threshold() -> None:
    raw = result(Severity.SEV3, confidence=0.69)
    [hit] = evaluate(raw, raw, RuleOutcome(), SETTINGS)
    assert hit.trigger is HitlTrigger.LOW_CONFIDENCE
    assert "0.69" in hit.reason and "0.70" in hit.reason


def test_confidence_at_threshold_is_not_low() -> None:
    raw = result(Severity.SEV3, confidence=0.7)
    assert evaluate(raw, raw, RuleOutcome(), SETTINGS) == []


def test_sev1_uses_stricter_threshold() -> None:
    raw = result(Severity.SEV1, confidence=0.79)
    [hit] = evaluate(raw, raw, RuleOutcome(), SETTINGS)
    assert hit.trigger is HitlTrigger.LOW_CONFIDENCE
    assert "0.79" in hit.reason and "0.80" in hit.reason and "sev1" in hit.reason


def test_sev1_threshold_follows_final_severity() -> None:
    # The AI said SEV3 at 0.75 (fine for SEV3) but rules raised it to SEV1.
    raw = result(Severity.SEV3, confidence=0.75)
    final = result(Severity.SEV1, confidence=0.75)
    assert kinds(evaluate(raw, final, RuleOutcome(), SETTINGS)) == [HitlTrigger.LOW_CONFIDENCE]


def test_rule_hits_are_passed_through_with_reasons() -> None:
    raw = result()
    post = RuleOutcome(
        require_human=[
            TriggerHit(trigger=HitlTrigger.RULE, reason="Security keyword found"),
            TriggerHit(trigger=HitlTrigger.RULE, reason="Data loss mention"),
        ]
    )
    hits = evaluate(raw, raw, post, SETTINGS)
    assert [h.reason for h in hits] == ["Security keyword found", "Data loss mention"]
    assert set(kinds(hits)) == {HitlTrigger.RULE}


def test_disagreement_when_ai_far_below_floor() -> None:
    raw = result(Severity.SEV3)
    final = result(Severity.SEV1)
    post = RuleOutcome(severity_floor=Severity.SEV1, applied_rules=["outage-keywords"])
    [hit] = evaluate(raw, final, post, SETTINGS)
    assert hit.trigger is HitlTrigger.DISAGREEMENT
    assert "sev3" in hit.reason and "sev1" in hit.reason and "outage-keywords" in hit.reason


def test_gap_of_one_is_not_disagreement() -> None:
    raw = result(Severity.SEV2)
    post = RuleOutcome(severity_floor=Severity.SEV1, applied_rules=["outage-keywords"])
    assert evaluate(raw, result(Severity.SEV1), post, SETTINGS) == []


def test_disagreement_when_ai_far_above_cap() -> None:
    raw = result(Severity.SEV2)
    post = RuleOutcome(severity_cap=Severity.SEV4, applied_rules=["noise-patterns"])
    [hit] = evaluate(raw, result(Severity.SEV4), post, SETTINGS)
    assert hit.trigger is HitlTrigger.DISAGREEMENT
    assert "sev2" in hit.reason and "sev4" in hit.reason and "noise-patterns" in hit.reason


def test_order_is_deterministic_and_deduped() -> None:
    raw = result(Severity.SEV4, confidence=0.1, needs_human=True, reason="unsure")
    dup = TriggerHit(trigger=HitlTrigger.RULE, reason="Security keyword found")
    post = RuleOutcome(
        severity_floor=Severity.SEV1, require_human=[dup, dup], applied_rules=["outage-keywords"]
    )
    hits = evaluate(raw, result(Severity.SEV1, confidence=0.1), post, SETTINGS)
    assert kinds(hits) == [
        HitlTrigger.AI_FLAGGED,
        HitlTrigger.LOW_CONFIDENCE,
        HitlTrigger.RULE,
        HitlTrigger.DISAGREEMENT,
    ]


# --- GateHook --------------------------------------------------------------------


def ticket() -> Ticket:
    return Ticket(
        id="T-1", customer_id="C-1", customer_tier=CustomerTier.PRO, subject="s", body="b"
    )


async def test_hook_enqueues_and_publishes(tmp_path: Path) -> None:
    engine = get_engine(path=tmp_path / "g.db")
    init_db(engine)
    bus = EventBus()
    queue = ReviewQueue(engine, bus)
    hook = GateHook(SETTINGS, queue)
    raw = result(confidence=0.2)

    with NoopTracer().trace("triage") as trace:
        async with bus.subscribe() as events:
            hits = await hook(ticket(), raw, RuleOutcome(), RuleOutcome(), trace, raw=raw)
            event = await asyncio.wait_for(anext(events), timeout=2)

    assert kinds(hits) == [HitlTrigger.LOW_CONFIDENCE]
    [item] = queue.list(ReviewStatus.PENDING)
    assert item.ticket.id == "T-1" and item.triggers == hits
    assert event.type == "review.created" and event.review_id == item.id


async def test_hook_does_not_enqueue_clean_results(tmp_path: Path) -> None:
    engine = get_engine(path=tmp_path / "g.db")
    init_db(engine)
    queue = ReviewQueue(engine, EventBus())
    raw = result()
    with NoopTracer().trace("triage") as trace:
        hits = await GateHook(SETTINGS, queue)(
            ticket(), raw, RuleOutcome(), RuleOutcome(), trace, raw=raw
        )
    assert hits == []
    assert queue.count(None) == 0


async def test_hook_without_store_still_returns_triggers() -> None:
    raw = result(needs_human=True, reason="unsure")
    hook = build_hook(SETTINGS, None)
    with NoopTracer().trace("triage") as trace:
        hits = await hook(ticket(), raw, RuleOutcome(), RuleOutcome(), trace, raw=raw)
    assert kinds(hits) == [HitlTrigger.AI_FLAGGED]
