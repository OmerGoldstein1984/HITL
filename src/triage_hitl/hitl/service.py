"""Review service: what the review page and its API do, without FastAPI.

    service = ReviewService(ReviewQueue(engine), enricher)
    service.pending()                          # list[ReviewView], newest first
    service.decide(review_id, DecisionIn(...)) # -> ResolvedReview; publishes review.resolved
    service.export_jsonl()                     # labeled.jsonl text of every decision
    async for msg in service.stream(bus): ...  # StreamMessage per bus event

Similar tickets are not stored with a review item; they are looked up again from the
resolved-ticket history (TF-IDF enrichment) when an item is shown.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, field_validator
from starlette.concurrency import run_in_threadpool

from triage_hitl.agent.triage import SimilarTicket
from triage_hitl.hitl.events import EventBus, ReviewEvent
from triage_hitl.hitl.queue import (
    ResolvedReview,
    ReviewAlreadyResolvedError,
    ReviewNotFoundError,
    ReviewQueue,
)
from triage_hitl.models import (
    Category,
    ReviewDecision,
    ReviewItem,
    ReviewStatus,
    Severity,
)
from triage_hitl.observability import get_logger

if TYPE_CHECKING:
    from triage_hitl.agent.enrich import Enricher

__all__ = [
    "DEFAULT_REVIEWER",
    "DecisionIn",
    "ReviewAlreadyResolvedError",
    "ReviewNotFoundError",
    "ReviewService",
    "ReviewView",
    "StreamMessage",
]

log = get_logger(__name__)

DEFAULT_REVIEWER = "reviewer"


class DecisionIn(BaseModel):
    """A reviewer's decision as posted by the page (form) or an API client (JSON).

    `accept` takes the AI result as is and ignores the other label fields. `correct`
    uses the given fields; a field left empty keeps the AI value.
    """

    action: Literal["accept", "correct"] = "correct"
    severity: Severity | None = None
    category: Category | None = None
    team: str | None = None
    notes: str | None = None
    reviewer: str = DEFAULT_REVIEWER

    @field_validator("severity", "category", "team", "notes", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("reviewer", mode="before")
    @classmethod
    def _blank_reviewer(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or DEFAULT_REVIEWER
        return value

    def to_decision(self, item: ReviewItem) -> ReviewDecision:
        ai = item.result
        if self.action == "accept":
            severity, category, team = ai.severity, ai.category, ai.team
        else:
            severity = self.severity or ai.severity
            category = self.category or ai.category
            team = self.team or ai.team
        return ReviewDecision(
            review_id=item.id,
            severity=severity,
            category=category,
            team=team,
            accepted_ai=(severity, category, team) == (ai.severity, ai.category, ai.team),
            notes=self.notes,
            reviewer=self.reviewer,
        )


class ReviewView(BaseModel):
    """A review item as the page shows it."""

    item: ReviewItem
    similar: list[SimilarTicket] = []


class StreamMessage(BaseModel):
    """One SSE message: `event` is the bus event type, `data` its JSON payload.

    `review.created` carries the full `ReviewView`; `review.resolved` only the ids.
    """

    event: str
    data: str


class ReviewService:
    """Business logic behind `/review`. Synchronous except for `stream`."""

    def __init__(
        self, queue: ReviewQueue, enricher: Enricher | None = None, similar_k: int = 3
    ) -> None:
        self.queue = queue
        self.enricher = enricher
        self.similar_k = similar_k

    def _similar(self, item: ReviewItem) -> list[SimilarTicket]:
        if self.enricher is None:
            return []
        try:
            return self.enricher.similar(item.ticket, k=self.similar_k)
        except Exception:  # similar tickets are a hint; never break the page
            log.exception("similar lookup failed", extra={"review_id": item.id})
            return []

    def view(self, review_id: str) -> ReviewView | None:
        item = self.queue.get(review_id)
        return ReviewView(item=item, similar=self._similar(item)) if item else None

    def pending(self, limit: int = 50) -> list[ReviewView]:
        """Pending items, newest first."""
        return [
            ReviewView(item=i, similar=self._similar(i))
            for i in self.queue.list(ReviewStatus.PENDING, limit)
        ]

    def decide(self, review_id: str, body: DecisionIn) -> ResolvedReview:
        """Resolve one item. Raises `ReviewNotFoundError` / `ReviewAlreadyResolvedError`."""
        item = self.queue.get(review_id)
        if item is None:
            raise ReviewNotFoundError(review_id)
        if item.status is not ReviewStatus.PENDING:
            raise ReviewAlreadyResolvedError(f"review {review_id} is already resolved")
        decision = body.to_decision(item)
        resolved = self.queue.resolve(review_id, decision)
        return ResolvedReview(item=resolved, decision=decision, resolved_at=decision.decided_at)

    def export_lines(self) -> Iterator[str]:
        """One `labeled.jsonl` line (with newline) per decision, oldest first."""
        for row in self.queue.decisions():
            yield row.to_eval_record().model_dump_json() + "\n"

    def export_jsonl(self) -> str:
        return "".join(self.export_lines())

    async def message_for(self, event: ReviewEvent) -> StreamMessage:
        """The SSE message for one bus event. A `review.created` whose item was
        resolved (or vanished) meanwhile is sent as `review.resolved`."""
        if event.type == "review.created":
            view = await run_in_threadpool(self.view, event.review_id)
            if view is not None and view.item.status is ReviewStatus.PENDING:
                return StreamMessage(event=event.type, data=view.model_dump_json())
        gone = event.model_copy(update={"type": "review.resolved"})
        return StreamMessage(event=gone.type, data=gone.model_dump_json())

    async def stream(self, bus: EventBus) -> AsyncGenerator[StreamMessage]:
        """SSE messages for every bus event until the consumer stops iterating."""
        async with bus.subscribe() as events:
            async for event in events:
                yield await self.message_for(event)
