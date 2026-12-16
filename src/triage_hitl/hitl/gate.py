"""HITL gate: decides which triage results a human must review."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from triage_hitl.hitl.queue import ReviewQueue
from triage_hitl.models import (
    HitlTrigger,
    Settings,
    Ticket,
    TriageResult,
    TriggerHit,
)
from triage_hitl.observability import get_logger

if TYPE_CHECKING:
    from sqlalchemy import Engine

    from triage_hitl.observability import TraceHandle
    from triage_hitl.rules import RuleOutcome

__all__ = ["DISAGREEMENT_GAP", "GateHook", "build_hook", "evaluate"]

log = get_logger(__name__)

DISAGREEMENT_GAP: Final = 2

_ORDER: Final = (
    HitlTrigger.AI_FLAGGED,
    HitlTrigger.LOW_CONFIDENCE,
    HitlTrigger.RULE,
    HitlTrigger.DISAGREEMENT,
)


def _rule_ids(post: RuleOutcome) -> str:
    return ", ".join(post.applied_rules) or "unknown"


def evaluate(
    raw: TriageResult, final: TriageResult, post: RuleOutcome, settings: Settings
) -> list[TriggerHit]:
    """Decide the HITL triggers for one ticket (AI flag, low confidence, rule, disagreement)."""
    hits: list[TriggerHit] = []

    if raw.needs_human:
        reason = (raw.needs_human_reason or "").strip() or "unspecified"
        hits.append(TriggerHit(trigger=HitlTrigger.AI_FLAGGED, reason=reason))

    threshold = settings.threshold_for(final.severity)
    if raw.confidence < threshold:
        hits.append(
            TriggerHit(
                trigger=HitlTrigger.LOW_CONFIDENCE,
                reason=(
                    f"confidence {raw.confidence:.2f} below {threshold:.2f} "
                    f"threshold for {final.severity.value}"
                ),
            )
        )

    hits.extend(TriggerHit(trigger=HitlTrigger.RULE, reason=h.reason) for h in post.require_human)

    floor, cap = post.severity_floor, post.severity_cap
    if floor is not None and raw.severity.rank - floor.rank >= DISAGREEMENT_GAP:
        hits.append(
            TriggerHit(
                trigger=HitlTrigger.DISAGREEMENT,
                reason=(
                    f"AI said {raw.severity.value} but rules set floor {floor.value} "
                    f"(rules: {_rule_ids(post)})"
                ),
            )
        )
    if cap is not None and cap.rank - raw.severity.rank >= DISAGREEMENT_GAP:
        hits.append(
            TriggerHit(
                trigger=HitlTrigger.DISAGREEMENT,
                reason=(
                    f"AI said {raw.severity.value} but rules cap it at {cap.value} "
                    f"(rules: {_rule_ids(post)})"
                ),
            )
        )

    unique = list(dict.fromkeys((h.trigger, h.reason) for h in hits))
    unique.sort(key=lambda pair: _ORDER.index(pair[0]))
    return [TriggerHit(trigger=t, reason=r) for t, r in unique]


class GateHook:
    """Pipeline hook: run the gate and enqueue the ticket for human review if any trigger fired."""

    def __init__(self, settings: Settings, queue: ReviewQueue | None) -> None:
        self.settings = settings
        self.queue = queue

    async def __call__(
        self,
        ticket: Ticket,
        result: TriageResult,
        pre: RuleOutcome,
        post: RuleOutcome,
        trace: TraceHandle,
        *,
        raw: TriageResult,
    ) -> list[TriggerHit]:
        hits = evaluate(raw, result, post, self.settings)
        if not hits:
            return hits
        if self.queue is None:
            log.warning(
                "review needed but no store; ticket not queued",
                extra={"ticket_id": ticket.id, "triggers": [h.trigger.value for h in hits]},
            )
            return hits
        try:
            self.queue.enqueue(ticket, result, hits)
        except Exception:
            log.exception("review enqueue failed", extra={"ticket_id": ticket.id})
        return hits

    def __repr__(self) -> str:
        return f"GateHook(queue={'yes' if self.queue else 'no'})"


def build_hook(settings: Settings, engine: Engine | None) -> GateHook:
    """Factory used by `pipeline.default_hooks`."""
    return GateHook(settings, ReviewQueue(engine) if engine is not None else None)
