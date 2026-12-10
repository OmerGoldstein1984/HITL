"""`triage run --input tickets.jsonl`: triage every ticket in a JSONL file.

Each line is a `TicketIn` object (`subject`, `body`, `customer_id`, optional
`customer_tier`, `id`, `source`, `created_at`). Stdout gets one JSON line per ticket,
then one summary line; logs go to stderr. Exit code 1 if the file is missing, the LLM is
not configured, or any line failed.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import typer
from pydantic import ValidationError

from triage_hitl.agent.client import NimConfigError
from triage_hitl.models import Settings
from triage_hitl.observability import configure_logging, flush_tracer
from triage_hitl.pipeline import PipelineOutcome, TicketIn, TriagePipeline, build_pipeline
from triage_hitl.store import get_customer

__all__ = ["outcome_line", "run", "run_file"]


def outcome_line(outcome: PipelineOutcome) -> dict[str, Any]:
    r = outcome.result
    return {
        "ticket_id": r.ticket_id,
        "severity": r.severity.value,
        "category": r.category.value,
        "team": r.team,
        "confidence": r.confidence,
        "triggers": [t.trigger.value for t in outcome.triggers],
        "paged": outcome.paged,
    }


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


async def run_file(path: Path, pipeline: TriagePipeline) -> dict[str, Any]:
    """Process `path` line by line, printing outcomes. Returns the summary.

    Raises `NimConfigError` (no point continuing without an LLM)."""
    severities: Counter[str] = Counter()
    processed = errors = paged = review = 0
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                ticket_in = TicketIn.model_validate_json(line)
            except ValidationError as exc:
                errors += 1
                _emit({"line": lineno, "error": f"invalid ticket: {exc.error_count()} errors"})
                continue
            tier = None
            if ticket_in.customer_tier is None and pipeline.engine is not None:
                customer = get_customer(pipeline.engine, ticket_in.customer_id)
                tier = customer.tier if customer else None
            outcome = await pipeline.process(ticket_in.to_ticket(tier))
            processed += 1
            severities[outcome.result.severity.value] += 1
            paged += outcome.paged
            review += bool(outcome.triggers)
            _emit(outcome_line(outcome))
    return {
        "summary": {
            "processed": processed,
            "errors": errors,
            "paged": paged,
            "needs_review": review,
            "by_severity": dict(sorted(severities.items())),
        }
    }


def run(input: Path) -> None:
    """CLI entry (`triage run`)."""
    if not input.is_file():
        typer.echo(f"run: input file not found: {input}", err=True)
        raise typer.Exit(code=1)
    configure_logging()
    pipeline = build_pipeline(Settings())
    try:
        summary = asyncio.run(run_file(input, pipeline))
    except NimConfigError as exc:
        typer.echo(f"run: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        flush_tracer()
    _emit(summary)
    if summary["summary"]["errors"]:
        raise typer.Exit(code=1)
