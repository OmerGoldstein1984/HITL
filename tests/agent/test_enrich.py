"""TF-IDF enrichment: near-duplicates rank first, unrelated tickets are dropped."""

from __future__ import annotations

from triage_hitl.agent.enrich import Enricher, tokenize
from triage_hitl.models import Category, CustomerTier, Severity, Ticket
from triage_hitl.store import HistoryTicket


def past(id_: str, subject: str, body: str, **kw: object) -> HistoryTicket:
    values: dict[str, object] = {
        "id": id_,
        "customer_id": "C-1",
        "subject": subject,
        "body": body,
        "severity": Severity.SEV3,
        "category": Category.BUG,
        "team": "support",
    }
    values.update(kw)
    return HistoryTicket.model_validate(values)


HISTORY = [
    past(
        "H-outage",
        "Checkout API returning 500 errors",
        "All checkout requests fail with HTTP 500 since the deploy.",
        severity=Severity.SEV1,
        category=Category.OUTAGE,
        team="platform",
        resolution_summary="Rolled back deploy",
    ),
    past("H-invoice", "Invoice shows wrong VAT", "Our invoice for March has the wrong VAT rate."),
    past("H-dark", "Feature request: dark mode", "Please add a dark mode to the dashboard."),
    past("H-login", "Cannot reset password", "Password reset email never arrives."),
]


def ticket(subject: str, body: str, id_: str = "T-1") -> Ticket:
    return Ticket(
        id=id_, customer_id="C-2", customer_tier=CustomerTier.PRO, subject=subject, body=body
    )


def test_tokenize_lowercases_and_drops_stopwords() -> None:
    assert tokenize("The API is DOWN, a 500 error!") == ["api", "down", "500", "error"]


def test_near_duplicate_ranks_first() -> None:
    enricher = Enricher(lambda: HISTORY)
    got = enricher.similar(ticket("Checkout API 500 errors", "Checkout requests fail with 500."))
    assert got[0].ticket_id == "H-outage"
    assert got[0].severity is Severity.SEV1
    assert got[0].resolution_summary == "Rolled back deploy"
    assert 0.1 <= got[0].score <= 1.0
    assert all(s.ticket_id != "H-dark" for s in got)
    assert [s.score for s in got] == sorted((s.score for s in got), reverse=True)


def test_unrelated_ticket_gets_nothing() -> None:
    enricher = Enricher(lambda: HISTORY)
    assert enricher.similar(ticket("Kangaroo zebra", "Quantum giraffe migration")) == []


def test_k_limits_results_and_self_is_skipped() -> None:
    enricher = Enricher(lambda: HISTORY)
    got = enricher.similar(ticket("Checkout API 500", "invoice VAT password dark", id_="H-outage"))
    assert "H-outage" not in [s.ticket_id for s in got]
    assert len(enricher.similar(ticket("invoice VAT password dark mode", "x"), k=1)) == 1


def test_empty_history_and_empty_query() -> None:
    assert Enricher(list).similar(ticket("API down", "500")) == []
    assert Enricher(lambda: HISTORY).similar(ticket("the and of", "a")) == []


def test_index_rebuilds_when_history_size_changes() -> None:
    items = list(HISTORY[1:])
    loads = 0

    def loader() -> list[HistoryTicket]:
        nonlocal loads
        loads += 1
        return list(items)

    enricher = Enricher(loader, lambda: len(items))
    query = ticket("Checkout API 500 errors", "fail")
    assert all(s.ticket_id != "H-outage" for s in enricher.similar(query))
    enricher.similar(query)
    assert loads == 1  # size unchanged: index reused
    items.append(HISTORY[0])
    assert enricher.similar(query)[0].ticket_id == "H-outage"
    assert loads == 2
