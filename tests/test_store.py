"""SQLite store: round-trips and idempotent upserts. Each test uses its own db file."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect

from triage_hitl.models import (
    Category,
    Customer,
    CustomerTier,
    HitlTrigger,
    Settings,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)
from triage_hitl.store import (
    HistoryTicket,
    add_history,
    count_history,
    get_customer,
    get_engine,
    get_ticket,
    get_triage,
    init_db,
    list_history,
    save_ticket,
    save_triage,
    upsert_customer,
)


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(path=tmp_path / "nested" / "t.db")
    init_db(eng)
    return eng


def make_result(ticket_id: str = "T-1", severity: Severity = Severity.SEV2) -> TriageResult:
    return TriageResult(
        ticket_id=ticket_id,
        severity=severity,
        category=Category.OUTAGE,
        team="platform",
        summary="API down",
        confidence=0.9,
        rationale="r",
        applied_rules=["outage-keywords"],
    )


def history(i: int, **kw: object) -> HistoryTicket:
    values: dict[str, object] = {
        "id": f"H-{i}",
        "customer_id": "C-1",
        "subject": f"subject {i}",
        "body": "body",
        "severity": Severity.SEV3,
        "category": Category.BUG,
        "team": "support",
        "resolved_at": datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=i),
    }
    values.update(kw)
    return HistoryTicket.model_validate(values)


def test_engine_cached_per_path_and_creates_parent(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "x.db"
    e1 = get_engine(Settings(_env_file=None, db_path=path))  # type: ignore[call-arg]
    e2 = get_engine(path=path)
    assert e1 is e2
    assert path.parent.is_dir()


def test_init_db_creates_tables_and_is_idempotent(engine: Engine) -> None:
    init_db(engine)
    names = set(inspect(engine).get_table_names())
    assert {"customers", "tickets", "triages", "history"} <= names


def test_customer_upsert_is_idempotent(engine: Engine) -> None:
    upsert_customer(engine, Customer(id="C-1", name="Acme", tier=CustomerTier.PRO))
    upsert_customer(engine, Customer(id="C-1", name="Acme Inc", tier=CustomerTier.ENTERPRISE))
    got = get_customer(engine, "C-1")
    assert got == Customer(id="C-1", name="Acme Inc", tier=CustomerTier.ENTERPRISE)
    assert get_customer(engine, "missing") is None


def test_ticket_and_triage_round_trip(engine: Engine) -> None:
    ticket = Ticket(
        id="T-1",
        customer_id="C-1",
        customer_tier=CustomerTier.FREE,
        subject="API down",
        body="500s",
    )
    save_ticket(engine, ticket)
    triggers = [TriggerHit(trigger=HitlTrigger.LOW_CONFIDENCE, reason="0.4 < 0.7")]
    save_triage(engine, make_result(), trace_id="tr-1", triggers=triggers, paged=False)

    assert get_ticket(engine, "T-1") == ticket
    stored = get_triage(engine, "T-1")
    assert stored is not None
    assert stored.ticket == ticket
    assert stored.result == make_result()
    assert stored.triggers == triggers
    assert stored.trace_id == "tr-1"
    assert stored.created_at.tzinfo is not None
    assert get_triage(engine, "nope") is None


def test_save_triage_replaces_previous(engine: Engine) -> None:
    save_triage(engine, make_result(severity=Severity.SEV3))
    save_triage(engine, make_result(severity=Severity.SEV1), paged=True)
    stored = get_triage(engine, "T-1")
    assert stored is not None
    assert stored.result.severity is Severity.SEV1
    assert stored.paged is True
    assert stored.ticket is None  # ticket itself never saved


def test_history_add_is_idempotent_and_lists_newest_first(engine: Engine) -> None:
    assert add_history(engine, [history(1), history(2), history(3)]) == 3
    assert add_history(engine, [history(2, subject="updated")]) == 1
    assert count_history(engine) == 3
    items = list_history(engine)
    assert [h.id for h in items] == ["H-3", "H-2", "H-1"]
    assert items[1].subject == "updated"
    assert items[0].severity is Severity.SEV3
    assert items[0].resolved_at == history(3).resolved_at
    assert [h.id for h in list_history(engine, limit=1)] == ["H-3"]
