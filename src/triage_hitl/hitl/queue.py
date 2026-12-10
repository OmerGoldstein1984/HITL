"""Human review queue in SQLite. Framework-free; the API layer (T8) builds on it.

    queue = ReviewQueue(engine)                      # bus defaults to get_bus()
    item = queue.enqueue(ticket, result, triggers)   # -> ReviewItem; publishes review.created
    queue.list()                                     # pending, newest first
    queue.resolve(item.id, decision)                 # publishes review.resolved
    for row in queue.decisions():                    # ResolvedReview, oldest decision first
        row.to_eval_record()                         # one `data/labeled.jsonl` row

At most one pending item exists per ticket: re-triaging a ticket that is still waiting
updates that item (same id, same `created_at`) instead of adding a second one. Once the
item is resolved, a later re-triage that raises triggers opens a new item.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import JSON, Column, CursorResult, func, literal_column, update
from sqlmodel import Field, Session, SQLModel, select

from triage_hitl.hitl.events import EventBus, EventType, ReviewEvent, get_bus
from triage_hitl.models import (
    EvalRecord,
    ReviewDecision,
    ReviewItem,
    ReviewStatus,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
    utcnow,
)
from triage_hitl.observability import get_logger

if TYPE_CHECKING:
    from sqlalchemy import Engine

__all__ = [
    "ResolvedReview",
    "ReviewAlreadyResolvedError",
    "ReviewNotFoundError",
    "ReviewQueue",
    "ReviewRow",
]

log = get_logger(__name__)

LABEL_SOURCE = "human_review"


def _aware(value: datetime) -> datetime:
    """SQLite drops tzinfo; every stored timestamp is UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class ReviewNotFoundError(KeyError):
    """No review item with that id."""


class ReviewAlreadyResolvedError(ValueError):
    """The review item already has a decision."""


class ReviewRow(SQLModel, table=True):
    __tablename__ = "reviews"

    id: str = Field(primary_key=True)
    ticket_id: str = Field(index=True)
    status: ReviewStatus = Field(index=True)
    item: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))  # ReviewItem JSON
    triggers: list[dict[str, Any]] = Field(sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=utcnow, index=True)
    resolved_at: datetime | None = None
    decision: dict[str, Any] | None = Field(  # ReviewDecision JSON
        default=None, sa_column=Column(JSON, nullable=True)
    )

    def to_item(self) -> ReviewItem:
        return ReviewItem.model_validate(
            {**self.item, "status": self.status, "created_at": _aware(self.created_at)}
        )


class ResolvedReview(BaseModel):
    """A resolved item and the human decision on it (one export row)."""

    item: ReviewItem
    decision: ReviewDecision
    resolved_at: datetime

    def to_eval_record(self) -> EvalRecord:
        """The decision as a labeled example (`data/labeled.jsonl` schema)."""
        t = self.item.ticket
        return EvalRecord(
            id=t.id,
            customer_id=t.customer_id,
            customer_tier=t.customer_tier,
            subject=t.subject,
            body=t.body,
            created_at=t.created_at,
            expected_severity=self.decision.severity,
            expected_category=self.decision.category,
            expected_team=self.decision.team,
            notes=self.decision.notes,
            source=LABEL_SOURCE,
        )


# Newest first; rowid breaks ties between items created in the same microsecond.
_NEWEST_FIRST: tuple[Any, ...] = (
    ReviewRow.created_at.desc(),  # type: ignore[attr-defined]
    literal_column("reviews.rowid").desc(),
)


class ReviewQueue:
    """Pending and resolved review items. Every change is published on `bus`."""

    def __init__(self, engine: Engine, bus: EventBus | None = None) -> None:
        self.engine = engine
        self.bus = bus if bus is not None else get_bus()

    def enqueue(
        self, ticket: Ticket, result: TriageResult, triggers: Sequence[TriggerHit]
    ) -> ReviewItem:
        """Queue `ticket` for review, or update its pending item. Publishes `review.created`."""
        hits = builtins.list(triggers)
        with Session(self.engine) as session:
            row = session.exec(
                select(ReviewRow)
                .where(ReviewRow.ticket_id == ticket.id, ReviewRow.status == ReviewStatus.PENDING)
                .order_by(*_NEWEST_FIRST)
            ).first()
            if row is None:
                item = ReviewItem(
                    id=f"R-{uuid.uuid4().hex[:12]}", ticket=ticket, result=result, triggers=hits
                )
                row = ReviewRow(
                    id=item.id,
                    ticket_id=ticket.id,
                    status=item.status,
                    item=item.model_dump(mode="json"),
                    triggers=[h.model_dump(mode="json") for h in hits],
                    created_at=item.created_at,
                )
            else:
                item = row.to_item().model_copy(
                    update={"ticket": ticket, "result": result, "triggers": hits}
                )
                row.item = item.model_dump(mode="json")
                row.triggers = [h.model_dump(mode="json") for h in hits]
            session.add(row)
            session.commit()
        log.info(
            "review.queued",
            extra={
                "event": "review.queued",
                "review_id": item.id,
                "ticket_id": ticket.id,
                "triggers": [h.trigger.value for h in hits],
            },
        )
        self._publish("review.created", item, result.severity)
        return item

    def get(self, review_id: str) -> ReviewItem | None:
        with Session(self.engine) as session:
            row = session.get(ReviewRow, review_id)
            return row.to_item() if row else None

    def list(
        self, status: ReviewStatus | None = ReviewStatus.PENDING, limit: int = 50
    ) -> builtins.list[ReviewItem]:
        """Items with `status` (None = all), newest first."""
        with Session(self.engine) as session:
            query = select(ReviewRow)
            if status is not None:
                query = query.where(ReviewRow.status == status)
            rows = session.exec(query.order_by(*_NEWEST_FIRST).limit(limit)).all()
            return [r.to_item() for r in rows]

    def count(self, status: ReviewStatus | None = ReviewStatus.PENDING) -> int:
        with Session(self.engine) as session:
            query = select(func.count()).select_from(ReviewRow)
            if status is not None:
                query = query.where(ReviewRow.status == status)
            return int(session.exec(query).one())

    def resolve(self, review_id: str, decision: ReviewDecision) -> ReviewItem:
        """Record the human decision. Publishes `review.resolved`.

        Raises `ReviewNotFoundError` for an unknown id, `ValueError` if the decision is
        for another review, and `ReviewAlreadyResolvedError` if a decision exists.
        """
        if decision.review_id != review_id:
            raise ValueError(
                f"decision.review_id {decision.review_id!r} does not match {review_id!r}"
            )
        resolved_at = utcnow()
        with Session(self.engine) as session:
            # Conditional update: of two concurrent resolves, exactly one wins.
            outcome: CursorResult[Any] = session.execute(  # type: ignore[assignment]
                update(ReviewRow)
                .where(
                    ReviewRow.id == review_id,  # type: ignore[arg-type]
                    ReviewRow.status == ReviewStatus.PENDING,  # type: ignore[arg-type]
                )
                .values(
                    status=ReviewStatus.RESOLVED,
                    resolved_at=resolved_at,
                    decision=decision.model_dump(mode="json"),
                )
            )
            changed = outcome.rowcount
            session.commit()
            row = session.get(ReviewRow, review_id)
            if row is None:
                raise ReviewNotFoundError(review_id)
            if not changed:
                raise ReviewAlreadyResolvedError(f"review {review_id} is already resolved")
            item = row.to_item()
        log.info(
            "review.resolved",
            extra={
                "event": "review.resolved",
                "review_id": review_id,
                "ticket_id": item.ticket.id,
                "accepted_ai": decision.accepted_ai,
                "reviewer": decision.reviewer,
            },
        )
        self._publish("review.resolved", item, decision.severity)
        return item

    def decisions(self) -> Iterator[ResolvedReview]:
        """Every resolved item with its decision, oldest decision first."""
        with Session(self.engine) as session:
            rows = session.exec(
                select(ReviewRow)
                .where(ReviewRow.status == ReviewStatus.RESOLVED)
                .order_by(ReviewRow.resolved_at, literal_column("reviews.rowid"))  # type: ignore[arg-type]
            ).all()
        for row in rows:
            if row.decision is None or row.resolved_at is None:
                continue
            yield ResolvedReview(
                item=row.to_item(),
                decision=ReviewDecision.model_validate(row.decision),
                resolved_at=_aware(row.resolved_at),
            )

    def _publish(self, kind: EventType, item: ReviewItem, severity: Severity) -> None:
        self.bus.publish(
            ReviewEvent(
                type=kind,
                review_id=item.id,
                ticket_id=item.ticket.id,
                severity=severity,
                triggers=item.triggers,
            )
        )
