"""`triage run`: JSONL in, one JSON line per ticket plus a summary out."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import typer

from triage_hitl.agent import TriageContext
from triage_hitl.agent.commands import run, run_file
from triage_hitl.models import Category, Settings, Severity, Ticket, TriageResult
from triage_hitl.observability import NoopTracer, TraceHandle
from triage_hitl.pipeline import build_pipeline


class FakeAgent:
    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        return TriageResult(
            ticket_id=ticket.id,
            severity=Severity.SEV3,
            category=Category.BUG,
            team="support",
            summary=ticket.subject,
            confidence=0.9,
            rationale="fake",
        )


async def test_run_file_prints_outcomes_and_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "in.jsonl"
    lines = [
        {"id": "A", "subject": "Site is down", "body": "500", "customer_id": "C"},
        {"id": "B", "subject": "Typo", "body": "on page", "customer_id": "C"},
        {"subject": "missing body"},
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n\n", encoding="utf-8")
    settings = Settings(_env_file=None, db_path=tmp_path / "db.sqlite")  # type: ignore[call-arg]
    pipeline = build_pipeline(settings, agent=FakeAgent(), tracer=NoopTracer(), hooks=[])

    summary = await run_file(path, pipeline)

    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert out[0] == {
        "ticket_id": "A",
        "severity": "sev1",
        "category": "bug",
        "team": "support",
        "confidence": 0.9,
        "triggers": [],
        "paged": True,
    }
    assert out[1]["ticket_id"] == "B" and out[1]["severity"] == "sev3"
    assert out[2]["line"] == 3 and "invalid ticket" in out[2]["error"]
    assert summary["summary"] == {
        "processed": 2,
        "errors": 1,
        "paged": 1,
        "needs_review": 0,
        "by_severity": {"sev1": 1, "sev3": 1},
    }


def test_run_missing_file_exits_1(tmp_path: Path) -> None:
    with pytest.raises(typer.Exit) as exc:
        run(tmp_path / "nope.jsonl")
    assert exc.value.exit_code == 1
