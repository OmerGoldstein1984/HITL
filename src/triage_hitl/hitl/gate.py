"""HITL gate: decides which triage results a human must review.

`evaluate` is pure. `GateHook` is the pipeline's `ResultHook`: it evaluates, queues the
ticket when any trigger fires, and returns the triggers (which also blocks paging).
`build_pipeline` registers it automatically through `build_hook(settings, engine)`.

Triggers, in this order (duplicates removed):

1. `ai_flagged`     the model set `needs_human` (reason: its `needs_human_reason`).
2. `low_confidence` AI confidence below `confidence_threshold`, or below
                    `sev1_confidence_threshold` when the final severity is SEV1.
3. `rule`           every `require_human` hit from the rules, reasons kept.
4. `disagreement`   AI severity at least 2 levels below the rules' floor, or at least
                    2 levels above the rules' cap.

The pipeline already wraps all hooks in the `gate` span and records their triggers as
its output, so the hook does not open a span of its own.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from triage_hitl.hitl.queue import ReviewQueue
from triage_hitl.models import (
    HitlTrigger,
    Settings,
    Severity,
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
"""Severity levels between the AI and a rule floor/cap that count as disagreement."""

_ORDER: Final = (
    HitlTrigger.AI_FLAGGED,
    HitlTrigger.LOW_CONFIDENCE,
    HitlTrigger.RULE,
    HitlTrigger.DISAGREEMENT,
)


def _threshold(final: TriageResult, settings: Settings) -> float:
    if final.severity is Severity.SEV1:
        return settings.sev1_confidence_threshold
    return settings.confidence_threshold


def _rule_ids(post: RuleOutcome) -> str:
    return ", ".join(post.applied_rules) or "unknown"


def evaluate(
    raw: TriageResult, final: TriageResult, post: RuleOutcome, settings: Settings
) -> list[TriggerHit]:
    """HITL triggers for one ticket. `raw` is the AI result, `final` has rules applied,
    `post` is the cumulative rule outcome. Empty list = no review needed."""
    hits: list[TriggerHit] = []

    if raw.needs_human:
        reason = (raw.needs_human_reason or "").strip() or "unspecified"
        hits.append(TriggerHit(trigger=HitlTrigger.AI_FLAGGED, reason=reason))

    threshold = _threshold(final, settings)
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
    unique.sort(key=lambda pair: _ORDER.index(pair[0]))  # stable: keeps order within a kind
    return [TriggerHit(trigger=t, reason=r) for t, r in unique]


class GateHook:
    """`ResultHook` that evaluates the gate and queues tickets that need a human."""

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
            # Keep the triggers: the ticket is still held back from paging.
            log.exception("review enqueue failed", extra={"ticket_id": ticket.id})
        return hits

    def __repr__(self) -> str:
        return f"GateHook(queue={'yes' if self.queue else 'no'})"


def build_hook(settings: Settings, engine: Engine | None) -> GateHook:
    """Factory used by `pipeline.default_hooks`. No engine: evaluate only, queue nothing."""
    return GateHook(settings, ReviewQueue(engine) if engine is not None else None)
