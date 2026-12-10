"""Eval runner: labeled records through the real pipeline, into an `EvalReport`.

    records = load_dataset(Path("data/labeled.jsonl"))
    pipeline = build_eval_pipeline(settings, mock=True)
    report = await run_eval(records, pipeline, concurrency=4, dataset_path=..., mock=True)
    write_report(report, Path("reports"))   # reports/eval-<UTC>.json + reports/latest.json

Evals never write the main database: the pipeline is built with `persist=False`, and
the default hooks get `engine=None`, so HITL triggers are computed but nothing is
queued. The report's `failures` list is the input of the improver (T12), and so is
`swarm.judge_disagreements` when judges ran (`run_eval(..., judges=...)`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ValidationError

from triage_hitl.evals.metrics import (
    EvalMetrics,
    EvalRow,
    compute_metrics,
    is_hitl,
    is_invalid_output,
)
from triage_hitl.evals.mock import MOCK_MODEL, MockClassifier
from triage_hitl.evals.swarm import (
    DEFAULT_JUDGE_CONCURRENCY,
    Judge,
    JudgeItem,
    SwarmReport,
    run_swarm,
)
from triage_hitl.models import (
    Category,
    CustomerTier,
    EvalRecord,
    Settings,
    Severity,
    utcnow,
)
from triage_hitl.observability import NoopTracer
from triage_hitl.pipeline import PAGE_SEVERITIES, PipelineOutcome, TriagePipeline, build_pipeline

__all__ = [
    "HARD_PREFIX",
    "DatasetError",
    "DatasetInfo",
    "EvalReport",
    "Failure",
    "FailureKind",
    "TicketRow",
    "build_eval_pipeline",
    "failure_kinds",
    "load_dataset",
    "run_eval",
    "write_report",
]

HARD_PREFIX: Final = "hard:"

FailureKind = Literal[
    "wrong_severity",
    "missed_sev1",
    "false_page",
    "invalid_output",
    "wrong_category",
    "wrong_team",
]


class DatasetError(ValueError):
    """The labeled dataset is missing, empty, or has an invalid line."""


# --- Report models -----------------------------------------------------------


class DatasetInfo(BaseModel):
    path: str | None
    sha256: str
    records: int


class TicketRow(BaseModel):
    """One labeled ticket: expected vs got, plus what the pipeline decided."""

    id: str
    subject: str
    customer_tier: CustomerTier
    hard: bool
    notes: str | None
    expected_severity: Severity
    got_severity: Severity
    raw_ai_severity: Severity
    expected_category: Category
    got_category: Category
    expected_team: str
    got_team: str
    severity_correct: bool
    category_correct: bool
    team_correct: bool
    confidence: float
    needs_human: bool
    needs_human_reason: str | None
    triggers: list[str]
    hitl: bool
    paged: bool
    applied_rules: list[str]
    latency_ms: int
    trace_id: str | None


class Failure(BaseModel):
    """A ticket the system got wrong, with enough context for the improver to cluster."""

    ticket_id: str
    kinds: list[FailureKind]
    subject: str
    body: str
    customer_tier: CustomerTier
    notes: str | None
    hard: bool
    expected_severity: Severity
    got_severity: Severity
    raw_ai_severity: Severity
    expected_category: Category
    got_category: Category
    expected_team: str
    got_team: str
    confidence: float
    needs_human_reason: str | None
    triggers: list[str]
    applied_rules: list[str]
    paged: bool
    rationale: str


class EvalReport(BaseModel):
    run_id: str
    started_at: datetime
    finished_at: datetime
    duration_s: float
    dataset: DatasetInfo
    model: str
    prompt_version: str
    mock: bool
    concurrency: int
    metrics: EvalMetrics
    tickets: list[TicketRow]
    failures: list[Failure]
    swarm: SwarmReport | None = None  # only with `--swarm N`; omitted from the JSON when off


# --- Dataset -----------------------------------------------------------------


def load_dataset(path: Path) -> list[EvalRecord]:
    """Read and validate a labeled JSONL file. Raises `DatasetError` with the line number."""
    if not path.is_file():
        raise DatasetError(f"dataset not found: {path}")
    records: list[EvalRecord] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                record = EvalRecord.model_validate_json(line)
            except ValidationError as exc:
                first = exc.errors(include_url=False)[0]
                where = ".".join(str(p) for p in first["loc"]) or "line"
                raise DatasetError(
                    f"{path}: line {lineno}: invalid record ({where}: {first['msg']})"
                ) from exc
            if record.id in seen:
                raise DatasetError(f"{path}: line {lineno}: duplicate id {record.id!r}")
            seen.add(record.id)
            records.append(record)
    if not records:
        raise DatasetError(f"{path}: no records")
    return records


def _sha256(records: Sequence[EvalRecord], path: Path | None) -> str:
    if path is not None and path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    payload = "".join(r.model_dump_json() + "\n" for r in records)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --- Pipeline ----------------------------------------------------------------


def build_eval_pipeline(settings: Settings, *, mock: bool) -> TriagePipeline:
    """Pipeline for evals: no SQLite, default hooks with no engine (nothing queued).

    `mock=True` uses `MockClassifier` and a no-op tracer (no network at all).
    """
    if mock:
        return build_pipeline(settings, agent=MockClassifier(), tracer=NoopTracer(), persist=False)
    return build_pipeline(settings, persist=False)


# --- Rows and failures -------------------------------------------------------


def failure_kinds(record: EvalRecord, outcome: PipelineOutcome) -> list[FailureKind]:
    result = outcome.result
    kinds: list[FailureKind] = []
    if result.severity != record.expected_severity:
        kinds.append("wrong_severity")
        if record.expected_severity is Severity.SEV1:
            kinds.append("missed_sev1")
    if outcome.paged and record.expected_severity not in PAGE_SEVERITIES:
        kinds.append("false_page")
    if result.category != record.expected_category:
        kinds.append("wrong_category")
    if result.team != record.expected_team:
        kinds.append("wrong_team")
    if is_invalid_output(result):
        kinds.append("invalid_output")
    return kinds


def _is_hard(record: EvalRecord) -> bool:
    return (record.notes or "").startswith(HARD_PREFIX)


def _ticket_row(row: EvalRow) -> TicketRow:
    record, outcome = row.record, row.outcome
    result = outcome.result
    return TicketRow(
        id=record.id,
        subject=record.subject,
        customer_tier=record.customer_tier,
        hard=_is_hard(record),
        notes=record.notes,
        expected_severity=record.expected_severity,
        got_severity=result.severity,
        raw_ai_severity=outcome.raw_ai_severity,
        expected_category=record.expected_category,
        got_category=result.category,
        expected_team=record.expected_team,
        got_team=result.team,
        severity_correct=result.severity == record.expected_severity,
        category_correct=result.category == record.expected_category,
        team_correct=result.team == record.expected_team,
        confidence=result.confidence,
        needs_human=result.needs_human,
        needs_human_reason=result.needs_human_reason,
        triggers=[t.trigger.value for t in outcome.triggers],
        hitl=is_hitl(outcome),
        paged=outcome.paged,
        applied_rules=result.applied_rules,
        latency_ms=outcome.latency_ms,
        trace_id=outcome.trace_id,
    )


def _failure(row: EvalRow, kinds: list[FailureKind]) -> Failure:
    record, outcome = row.record, row.outcome
    result = outcome.result
    return Failure(
        ticket_id=record.id,
        kinds=kinds,
        subject=record.subject,
        body=record.body,
        customer_tier=record.customer_tier,
        notes=record.notes,
        hard=_is_hard(record),
        expected_severity=record.expected_severity,
        got_severity=result.severity,
        raw_ai_severity=outcome.raw_ai_severity,
        expected_category=record.expected_category,
        got_category=result.category,
        expected_team=record.expected_team,
        got_team=result.team,
        confidence=result.confidence,
        needs_human_reason=result.needs_human_reason,
        triggers=[t.trigger.value for t in outcome.triggers],
        applied_rules=result.applied_rules,
        paged=outcome.paged,
        rationale=result.rationale,
    )


# --- Run ---------------------------------------------------------------------


async def run_eval(
    records: Sequence[EvalRecord],
    pipeline: TriagePipeline,
    concurrency: int = 4,
    *,
    dataset_path: Path | None = None,
    mock: bool = False,
    model: str | None = None,
    judges: Sequence[Judge] = (),
    judge_concurrency: int = DEFAULT_JUDGE_CONCURRENCY,
) -> EvalReport:
    """Triage every record (at most `concurrency` at once) and score the results.

    With `judges`, every judge then grades every result (see `evals.swarm`); judges
    never see the labels. Rows keep dataset order. Raises `NimConfigError` if the
    real agent has no key.
    """
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1")
    started = utcnow()
    semaphore = asyncio.Semaphore(concurrency)

    async def one(record: EvalRecord) -> EvalRow:
        async with semaphore:
            outcome = await pipeline.process(record.to_ticket())
        return EvalRow(record=record, outcome=outcome)

    rows = list(await asyncio.gather(*(one(r) for r in records)))
    swarm = None
    if judges:
        swarm = await run_swarm(
            [JudgeItem(ticket=r.record.to_ticket(), system=r.outcome.result) for r in rows],
            {r.record.id: r.record.expected_severity for r in rows},
            judges,
            judge_concurrency,
        )
    finished = utcnow()

    failures = []
    for row in rows:
        kinds = failure_kinds(row.record, row.outcome)
        if kinds:
            failures.append(_failure(row, kinds))

    settings = pipeline.settings
    return EvalReport(
        run_id=uuid.uuid4().hex[:12],
        started_at=started,
        finished_at=finished,
        duration_s=round((finished - started).total_seconds(), 3),
        dataset=DatasetInfo(
            path=str(dataset_path) if dataset_path is not None else None,
            sha256=_sha256(records, dataset_path),
            records=len(records),
        ),
        model=model or (MOCK_MODEL if mock else settings.nim_model),
        prompt_version=settings.prompt_version,
        mock=mock,
        concurrency=concurrency,
        metrics=compute_metrics(rows),
        tickets=[_ticket_row(r) for r in rows],
        failures=failures,
        swarm=swarm,
    )


def write_report(report: EvalReport, reports_dir: Path) -> Path:
    """Write `eval-<UTC timestamp>.json` and overwrite `latest.json`. Returns the first."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    stamp = report.started_at.strftime("%Y%m%dT%H%M%SZ")
    path = reports_dir / f"eval-{stamp}.json"
    if path.exists():
        path = reports_dir / f"eval-{stamp}-{report.run_id}.json"
    data = report.model_dump(mode="json")
    if data.get("swarm") is None:
        data.pop("swarm", None)  # keep the T10 key set when the swarm did not run
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    (reports_dir / "latest.json").write_text(text, encoding="utf-8")
    return path
