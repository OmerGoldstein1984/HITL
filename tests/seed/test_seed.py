"""Seed data files validate against the models; `seed()` is idempotent."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import typer

from triage_hitl.models import (
    Category,
    Customer,
    CustomerTier,
    HitlTrigger,
    Settings,
    Severity,
    Ticket,
    TriageResult,
)
from triage_hitl.pipeline import TicketIn
from triage_hitl.rules import RuleEngine
from triage_hitl.seed import commands
from triage_hitl.store import (
    HistoryTicket,
    count_history,
    dispose_engines,
    get_customer,
    get_engine,
)

REPO_DATA = Path(__file__).resolve().parents[2] / "data"
SEED = REPO_DATA / "seed"
TEAMS = {"platform", "payments", "identity", "data", "security", "support"}
KEYWORD_RULES = {"outage-keywords", "noise-patterns", "security-keywords", "data-loss-legal"}


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def _customers() -> list[Customer]:
    raw = json.loads((SEED / "customers.json").read_text("utf-8"))
    return [Customer.model_validate(c) for c in raw]


def _stream() -> list[dict[str, Any]]:
    return _lines(SEED / "stream.jsonl")


# --- data files ------------------------------------------------------------------


def test_customers_validate_with_mixed_tiers() -> None:
    customers = _customers()
    assert 15 <= len(customers) <= 30
    assert len({c.id for c in customers}) == len(customers)
    assert all(c.id.startswith("cus_") for c in customers)
    assert set(Counter(c.tier for c in customers)) == set(CustomerTier)


def test_history_validates_and_covers_every_label() -> None:
    rows = [HistoryTicket.model_validate(r) for r in _lines(SEED / "history.jsonl")]
    customer_ids = {c.id for c in _customers()}
    assert 150 <= len(rows) <= 260
    assert len({r.id for r in rows}) == len(rows)
    assert {r.customer_id for r in rows} <= customer_ids
    assert {r.category for r in rows} == set(Category)
    assert {r.team for r in rows} == TEAMS
    severities = Counter(r.severity for r in rows)
    assert set(severities) == set(Severity)
    # plausible: many minor tickets, few outages
    assert severities[Severity.SEV1] < severities[Severity.SEV3]
    assert severities[Severity.SEV1] < severities[Severity.SEV4]
    assert all(r.resolution_summary for r in rows)


def test_history_has_near_duplicate_clusters() -> None:
    rows = _lines(SEED / "history.jsonl")
    by_day_and_label = Counter(
        (r["resolved_at"][:10], r["category"], r["team"], r["severity"]) for r in rows
    )
    clusters = [k for k, n in by_day_and_label.items() if n >= 3]
    assert len(clusters) >= 4


def test_stream_rows_validate_as_ticket_in() -> None:
    rows = _stream()
    customers = {c.id: c for c in _customers()}
    assert 40 <= len(rows) <= 60
    assert [r["id"] for r in rows] == [f"stream_{i:03d}" for i in range(1, len(rows) + 1)]
    for row in rows:
        assert "_expect" in row, row["id"]
        ticket = TicketIn.model_validate(commands.strip_private(row))
        assert ticket.customer_id in customers
        assert ticket.customer_tier == customers[ticket.customer_id].tier
        assert ticket.source == "simulator"


def test_stream_covers_every_trigger_kind() -> None:
    expects = [r["_expect"] for r in _stream()]
    triggers = Counter(t for e in expects for t in e["triggers"])
    assert set(triggers) == {t.value for t in HitlTrigger}
    assert all(n >= 3 for n in triggers.values()), triggers
    assert sum(1 for e in expects if e["page"]) >= 5  # clear outages that should page
    assert sum(1 for e in expects if not e["triggers"] and not e["page"]) >= 5  # noise


def _ai(ticket: Ticket, severity: Severity) -> TriageResult:
    return TriageResult(
        ticket_id=ticket.id,
        severity=severity,
        category=Category.OTHER,
        team="support",
        summary="x",
        confidence=0.9,
        rationale="x",
    )


def test_stream_keyword_rules_fire_exactly_as_expected() -> None:
    """Guards against accidental keyword hits (e.g. a stray "how to") in demo rows."""
    engine = RuleEngine.default()
    for row in _stream():
        ticket = TicketIn.model_validate(commands.strip_private(row)).to_ticket()
        pre = engine.pre(ticket)
        post = engine.post(ticket, _ai(ticket, Severity.SEV1), pre)
        fired = set(post.applied_rules)
        expected = set(row["_expect"]["rules"])
        assert fired & KEYWORD_RULES == expected & KEYWORD_RULES, row["id"]
        if "enterprise-sev1-confirm" in expected:
            assert "enterprise-sev1-confirm" in fired, row["id"]
        if "rule" in row["_expect"]["triggers"]:
            assert post.require_human, row["id"]


# --- seed() ------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "seed.db"
    monkeypatch.setenv("TRIAGE_DB_PATH", str(path))
    monkeypatch.delenv("TRIAGE_DATA_DIR", raising=False)
    yield path
    dispose_engines()


def test_seed_is_idempotent(db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    history_lines = len(_lines(SEED / "history.jsonl"))
    customers = _customers()

    first = commands.seed(data_dir=REPO_DATA)
    assert first == commands.SeedCounts(
        customers=len(customers),
        new_customers=len(customers),
        history=history_lines,
        new_history=history_lines,
    )
    engine = get_engine(Settings(_env_file=None))  # type: ignore[call-arg]
    assert count_history(engine) == history_lines
    assert all(get_customer(engine, c.id) == c for c in customers)
    out = capsys.readouterr().out
    assert f"{len(customers)} new" in out and f"{history_lines} new" in out

    second = commands.seed(data_dir=REPO_DATA)
    assert second.new_customers == 0 and second.new_history == 0
    assert count_history(engine) == history_lines
    assert "0 new" in capsys.readouterr().out


def test_seed_default_entry_point_uses_cwd_data(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(REPO_DATA.parent)
    counts = commands.seed()
    assert counts.history == len(_lines(SEED / "history.jsonl"))


def test_resolve_data_dir_prefers_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "seed").mkdir()
    monkeypatch.setenv("TRIAGE_DATA_DIR", str(tmp_path))
    assert commands.resolve_data_dir() == tmp_path


def test_resolve_data_dir_env_missing_fails_clearly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRIAGE_DATA_DIR", str(tmp_path / "nope"))
    with pytest.raises(commands.SeedDataError, match="TRIAGE_DATA_DIR"):
        commands.resolve_data_dir()


def test_resolve_data_dir_falls_back_to_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRIAGE_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)  # no ./data here
    assert commands.resolve_data_dir() == REPO_DATA


def test_seed_missing_files_exits_nonzero(
    db: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty"
    (empty / "seed").mkdir(parents=True)
    with pytest.raises(typer.Exit) as info:
        commands.seed(data_dir=empty)
    assert info.value.exit_code == 1
    assert "customers.json" in capsys.readouterr().err
