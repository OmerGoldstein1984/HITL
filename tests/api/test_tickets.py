"""POST /tickets and GET /tickets/{id} with a fake-agent pipeline on a tmp db."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from triage_hitl.agent import TriageContext
from triage_hitl.api.app import app
from triage_hitl.api.deps import get_pipeline
from triage_hitl.models import (
    Category,
    Customer,
    CustomerTier,
    Settings,
    Severity,
    Ticket,
    TriageResult,
)
from triage_hitl.observability import NoopTracer, TraceHandle
from triage_hitl.pipeline import TriagePipeline, build_pipeline
from triage_hitl.store import upsert_customer


class FakeAgent:
    def __init__(self) -> None:
        self.tickets: list[Ticket] = []

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        self.tickets.append(ticket)
        return TriageResult(
            ticket_id=ticket.id,
            severity=Severity.SEV2,
            category=Category.OUTAGE,
            team="platform",
            summary=ticket.subject,
            confidence=0.9,
            rationale="fake",
        )


def make_settings(tmp_path: Path) -> Settings:
    return Settings(_env_file=None, db_path=tmp_path / "api.db")  # type: ignore[call-arg]


@pytest.fixture
def agent() -> FakeAgent:
    return FakeAgent()


@pytest.fixture
def pipeline(tmp_path: Path, agent: FakeAgent) -> TriagePipeline:
    return build_pipeline(make_settings(tmp_path), agent=agent, tracer=NoopTracer(), hooks=[])


@pytest.fixture
def client(pipeline: TriagePipeline) -> Iterator[TestClient]:
    app.dependency_overrides[get_pipeline] = lambda: pipeline
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


BODY: dict[str, Any] = {
    "subject": "API is down",
    "body": "Every request returns 500.",
    "customer_id": "C-1",
}


def test_post_returns_201_and_get_reads_it_back(client: TestClient) -> None:
    resp = client.post("/tickets", json={**BODY, "id": "T-42", "customer_tier": "pro"})
    assert resp.status_code == 201
    data = resp.json()
    assert data["result"]["ticket_id"] == "T-42"
    assert data["result"]["severity"] == "sev1"  # outage-keywords floor
    assert data["raw_ai_severity"] == "sev2"
    assert data["paged"] is True
    assert data["triggers"] == []
    assert isinstance(data["latency_ms"], int)

    got = client.get("/tickets/T-42")
    assert got.status_code == 200
    stored = got.json()
    assert stored["result"] == data["result"]
    assert stored["ticket"]["customer_tier"] == "pro"
    assert stored["paged"] is True


def test_tier_from_customer_store_else_free(
    client: TestClient, pipeline: TriagePipeline, agent: FakeAgent
) -> None:
    assert pipeline.engine is not None
    upsert_customer(pipeline.engine, Customer(id="C-ent", name="Big", tier=CustomerTier.ENTERPRISE))
    assert client.post("/tickets", json={**BODY, "customer_id": "C-ent"}).status_code == 201
    assert client.post("/tickets", json={**BODY, "customer_id": "C-new"}).status_code == 201
    assert [t.customer_tier for t in agent.tickets] == [CustomerTier.ENTERPRISE, CustomerTier.FREE]
    assert all(t.id.startswith("T-") and t.source == "api" for t in agent.tickets)


def test_get_unknown_is_404(client: TestClient) -> None:
    assert client.get("/tickets/nope").status_code == 404


def test_invalid_body_is_422(client: TestClient) -> None:
    assert client.post("/tickets", json={"subject": "x"}).status_code == 422


def test_post_without_key_is_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    pipeline = build_pipeline(make_settings(tmp_path), tracer=NoopTracer(), hooks=[])
    app.dependency_overrides[get_pipeline] = lambda: pipeline
    try:
        resp = TestClient(app).post("/tickets", json=BODY)
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 503
    assert "NVIDIA_API_KEY" in resp.json()["detail"]


def test_startup_without_key_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setenv("TRIAGE_DB_PATH", str(tmp_path / "startup.db"))
    app.state.pipeline = None
    try:
        with TestClient(app) as c:
            assert c.get("/health").status_code == 200
            assert isinstance(app.state.pipeline, TriagePipeline)
    finally:
        app.state.pipeline = None
    assert (tmp_path / "startup.db").exists()
