"""/review page, decisions, SSE stream, and label export on a tmp db."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import cast

import pytest
from fastapi.testclient import TestClient

from triage_hitl.api.app import app
from triage_hitl.api.deps import get_pipeline
from triage_hitl.api.routes.review import review_stream
from triage_hitl.hitl.events import EventBus, ReviewEvent
from triage_hitl.hitl.queue import ReviewQueue
from triage_hitl.hitl.service import DecisionIn, ReviewService
from triage_hitl.models import (
    Category,
    CustomerTier,
    EvalRecord,
    HitlTrigger,
    ReviewItem,
    ReviewStatus,
    Settings,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)
from triage_hitl.observability import NoopTracer
from triage_hitl.pipeline import TriagePipeline, build_pipeline
from triage_hitl.store import HistoryTicket, add_history

LABELED = Path(__file__).resolve().parents[2] / "data" / "labeled.jsonl"
XSS = "<script>alert('x')</script>"


@pytest.fixture
def pipeline(tmp_path: Path) -> TriagePipeline:
    settings = Settings(_env_file=None, db_path=tmp_path / "review.db")  # type: ignore[call-arg]
    return build_pipeline(settings, tracer=NoopTracer(), hooks=[])


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


@pytest.fixture
def queue(pipeline: TriagePipeline, bus: EventBus) -> ReviewQueue:
    assert pipeline.engine is not None
    return ReviewQueue(pipeline.engine, bus)


@pytest.fixture
def client(pipeline: TriagePipeline) -> Iterator[TestClient]:
    app.dependency_overrides[get_pipeline] = lambda: pipeline
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def enqueue(queue: ReviewQueue, ticket_id: str = "T-1", body: str = "Login fails") -> ReviewItem:
    ticket = Ticket(
        id=ticket_id,
        customer_id="C-ent",
        customer_tier=CustomerTier.ENTERPRISE,
        subject="Cannot sign in",
        body=body,
    )
    result = TriageResult(
        ticket_id=ticket_id,
        severity=Severity.SEV2,
        category=Category.ACCOUNT_ACCESS,
        team="identity",
        summary="Users cannot log in",
        confidence=0.55,
        rationale="SSO errors reported",
    )
    hits = [TriggerHit(trigger=HitlTrigger.LOW_CONFIDENCE, reason="confidence 0.55 below 0.70")]
    return queue.enqueue(ticket, result, hits)


# --- decisions -----------------------------------------------------------------


def test_accept_json_takes_ai_labels(client: TestClient, queue: ReviewQueue) -> None:
    item = enqueue(queue)
    resp = client.post(
        f"/review/{item.id}/decision",
        json={"action": "accept", "severity": "sev1", "notes": " looks right "},
    )
    assert resp.status_code == 200
    decision = resp.json()["decision"]
    assert decision["severity"] == "sev2"  # accept ignores label fields
    assert decision["category"] == "account_access"
    assert decision["team"] == "identity"
    assert decision["accepted_ai"] is True
    assert decision["notes"] == "looks right"
    assert resp.json()["item"]["status"] == "resolved"
    assert queue.count() == 0


def test_correct_form_redirects_and_stores_correction(
    client: TestClient, queue: ReviewQueue
) -> None:
    item = enqueue(queue)
    resp = client.post(
        f"/review/{item.id}/decision",
        data={
            "action": "correct",
            "severity": "sev1",
            "category": "security",
            "team": "",
            "notes": "",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/review"
    [row] = list(queue.decisions())
    assert row.decision.severity is Severity.SEV1
    assert row.decision.category is Category.SECURITY
    assert row.decision.team == "identity"  # blank keeps the AI value
    assert row.decision.accepted_ai is False
    assert row.decision.notes is None


def test_unknown_is_404_and_second_decision_is_409(client: TestClient, queue: ReviewQueue) -> None:
    assert client.post("/review/R-nope/decision", json={"action": "accept"}).status_code == 404
    item = enqueue(queue)
    url = f"/review/{item.id}/decision"
    assert client.post(url, json={"action": "accept"}).status_code == 200
    assert client.post(url, json={"action": "accept"}).status_code == 409
    assert client.post(url, data={"action": "accept"}).status_code == 409


def test_invalid_decision_is_422(client: TestClient, queue: ReviewQueue) -> None:
    item = enqueue(queue)
    url = f"/review/{item.id}/decision"
    assert client.post(url, json={"severity": "sev9"}).status_code == 422
    assert (
        client.post(url, content=b"{", headers={"content-type": "application/json"}).status_code
        == 422
    )
    assert queue.count() == 1


# --- export --------------------------------------------------------------------


def test_export_matches_labeled_schema(client: TestClient, queue: ReviewQueue) -> None:
    first = enqueue(queue, "T-1")
    second = enqueue(queue, "T-2")
    client.post(f"/review/{first.id}/decision", json={"action": "accept"})
    client.post(
        f"/review/{second.id}/decision",
        json={"severity": "sev3", "category": "bug", "team": "web", "notes": "minor"},
    )
    resp = client.get("/review/export.jsonl")
    assert resp.status_code == 200
    lines = resp.text.splitlines()
    assert len(lines) == 2

    with LABELED.open(encoding="utf-8") as f:
        expected_keys = set(json.loads(f.readline()))
    rows = [json.loads(line) for line in lines]
    assert all(set(r) == expected_keys for r in rows)
    assert [r["id"] for r in rows] == ["T-1", "T-2"]  # oldest decision first
    assert rows[1]["expected_severity"] == "sev3"
    assert rows[1]["notes"] == "minor"
    assert rows[0]["source"] == "human_review"
    for r in rows:
        EvalRecord.model_validate(r)


def test_export_empty(client: TestClient) -> None:
    resp = client.get("/review/export.jsonl")
    assert resp.status_code == 200
    assert resp.text == ""


# --- page ----------------------------------------------------------------------


def test_page_renders_pending_item_escaped(
    client: TestClient, queue: ReviewQueue, pipeline: TriagePipeline
) -> None:
    assert pipeline.engine is not None
    add_history(
        pipeline.engine,
        [
            HistoryTicket(
                id="H-1",
                customer_id="C-x",
                subject="Cannot sign in with SSO",
                body="Login fails after SSO redirect",
                severity=Severity.SEV2,
                category=Category.ACCOUNT_ACCESS,
                team="identity",
            )
        ],
    )
    item = enqueue(queue, body=f"Login fails {XSS}")
    resp = client.get("/review")
    assert resp.status_code == 200
    html = resp.text
    assert f'data-review-id="{item.id}"' in html
    assert "Cannot sign in" in html
    assert "enterprise" in html
    assert "low_confidence" in html
    assert "confidence 0.55 below 0.70" in html
    assert "SSO errors reported" in html
    assert "0.55" in html
    assert "Cannot sign in with SSO" in html  # similar ticket from history
    assert f'action="/review/{item.id}/decision"' in html
    assert XSS not in html
    assert "&lt;script&gt;" in html


def test_page_empty(client: TestClient) -> None:
    resp = client.get("/review")
    assert resp.status_code == 200
    assert "Nothing to review." in resp.text


# --- stream --------------------------------------------------------------------


async def test_service_stream_yields_created_then_resolved(
    queue: ReviewQueue, bus: EventBus
) -> None:
    service = ReviewService(queue)
    stream = service.stream(bus)
    first = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0)  # let the generator subscribe
    assert bus.subscriber_count == 1
    item = enqueue(queue)
    msg = await asyncio.wait_for(first, timeout=2)
    assert msg.event == "review.created"
    data = json.loads(msg.data)
    assert data["item"]["id"] == item.id
    assert data["item"]["ticket"]["body"] == "Login fails"

    await asyncio.to_thread(service.decide, item.id, DecisionIn(action="accept"))
    msg = await asyncio.wait_for(anext(stream), timeout=2)
    assert msg.event == "review.resolved"
    assert json.loads(msg.data)["review_id"] == item.id

    await stream.aclose()
    assert bus.subscriber_count == 0


async def test_created_for_resolved_item_is_sent_as_resolved(
    queue: ReviewQueue, bus: EventBus
) -> None:
    item = enqueue(queue)
    service = ReviewService(queue)
    service.decide(item.id, DecisionIn(action="accept"))
    stale = queue.get(item.id)
    assert stale is not None and stale.status is ReviewStatus.RESOLVED
    msg = await service.message_for(
        ReviewEvent(
            type="review.created", review_id=item.id, ticket_id="T-1", severity=Severity.SEV2
        )
    )
    assert msg.event == "review.resolved"


async def test_stream_route_reads_one_event_after_enqueue(
    queue: ReviewQueue, bus: EventBus
) -> None:
    resp = await review_stream(ReviewService(queue), bus)
    body = cast(AsyncGenerator[dict[str, str]], resp.body_iterator)
    first = asyncio.ensure_future(anext(body))
    await asyncio.sleep(0)
    item = enqueue(queue)
    event = await asyncio.wait_for(first, timeout=2)
    assert event["event"] == "review.created"
    assert json.loads(event["data"])["item"]["id"] == item.id
    await body.aclose()
    assert bus.subscriber_count == 0
