"""Failure analysis: an eval report (plus optional human decisions) into failure clusters.

    report = load_report(Path("reports/latest.json"))
    decisions = load_decisions(Path("exports/decisions.jsonl"))   # optional
    summary = analyze(report, decisions)
    text = format_summary(summary)            # compact text for the improver prompt

Pure and deterministic: same inputs, same clusters in the same order. Cluster kinds:

- `severity_pair`: expected -> got severity on wrong-severity tickets.
- `rule_override`: a rule moved the AI's severity and the final severity is wrong
  (`got != raw_ai`). The rule is the likely cause, not the model.
- `category_pair`: expected -> got category on wrong-category tickets.
- `tier`: wrong-severity tickets per customer tier.
- `judge_disagreement`: swarm judges split or outvoted the system (only with a swarm).
- `human_correction`: an exported human decision disagrees with the report's severity.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ValidationError

from triage_hitl.evals.runner import EvalReport, Failure
from triage_hitl.models import EvalRecord
from triage_hitl.rules.engine import FLOOR_OVER_CAP

__all__ = [
    "HEADLINE_METRICS",
    "AnalysisError",
    "Cluster",
    "ClusterKind",
    "Example",
    "FailureSummary",
    "analyze",
    "format_metrics",
    "format_summary",
    "headline",
    "load_decisions",
    "load_report",
]

ClusterKind = Literal[
    "severity_pair",
    "rule_override",
    "category_pair",
    "tier",
    "judge_disagreement",
    "human_correction",
]

HEADLINE_METRICS: Final[tuple[str, ...]] = (
    "severity_accuracy",
    "sev1_recall",
    "sev4_precision",
    "hitl_rate",
    "category_accuracy",
    "team_accuracy",
)
DEFAULT_EXAMPLES: Final = 3
_BODY_MAX: Final = 240


class AnalysisError(ValueError):
    """The report or the decisions file is missing or invalid."""


class Example(BaseModel):
    ticket_id: str
    subject: str
    body: str
    customer_tier: str
    expected_severity: str
    got_severity: str
    raw_ai_severity: str | None = None
    applied_rules: list[str] = []
    note: str | None = None


class Cluster(BaseModel):
    key: str
    kind: ClusterKind
    description: str
    count: int
    ticket_ids: list[str]
    examples: list[Example]


class FailureSummary(BaseModel):
    report_run_id: str
    prompt_version: str
    mock: bool
    n: int
    n_failures: int
    metrics: dict[str, float | None]
    human_decisions: int
    clusters: list[Cluster]


# --- Loading -----------------------------------------------------------------


def load_report(path: Path) -> EvalReport:
    if not path.is_file():
        raise AnalysisError(f"report not found: {path}")
    try:
        return EvalReport.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise AnalysisError(f"{path}: not a valid eval report: {exc.error_count()} errors") from exc


def load_decisions(path: Path) -> list[EvalRecord]:
    """Exported human decisions (`ResolvedReview.to_eval_record`, labeled.jsonl schema)."""
    if not path.is_file():
        raise AnalysisError(f"decisions file not found: {path}")
    records: list[EvalRecord] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(EvalRecord.model_validate_json(line))
        except ValidationError as exc:
            raise AnalysisError(f"{path}: line {lineno}: invalid decision record") from exc
    return records


def headline(values: object) -> dict[str, float | None]:
    """The headline metric values of an `EvalMetrics` (or any object with those fields)."""
    out: dict[str, float | None] = {}
    for name in HEADLINE_METRICS:
        value = getattr(values, name, None)
        out[name] = float(value) if isinstance(value, int | float) else None
    return out


# --- Clustering --------------------------------------------------------------


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _BODY_MAX else text[: _BODY_MAX - 3] + "..."


def _example(f: Failure, note: str | None = None) -> Example:
    return Example(
        ticket_id=f.ticket_id,
        subject=f.subject,
        body=_clip(f.body),
        customer_tier=f.customer_tier.value,
        expected_severity=f.expected_severity.value,
        got_severity=f.got_severity.value,
        raw_ai_severity=f.raw_ai_severity.value,
        applied_rules=list(f.applied_rules),
        note=note,
    )


class _Builder:
    def __init__(self, max_examples: int) -> None:
        self.max_examples = max_examples
        self.groups: dict[tuple[ClusterKind, str], tuple[str, list[Example]]] = {}
        self.ids: dict[tuple[ClusterKind, str], list[str]] = defaultdict(list)

    def add(self, kind: ClusterKind, key: str, description: str, example: Example) -> None:
        ident = (kind, key)
        if example.ticket_id in self.ids[ident]:
            return
        self.ids[ident].append(example.ticket_id)
        _, examples = self.groups.setdefault(ident, (description, []))
        if len(examples) < self.max_examples:
            examples.append(example)

    def clusters(self) -> list[Cluster]:
        out = [
            Cluster(
                key=key,
                kind=kind,
                description=description,
                count=len(self.ids[(kind, key)]),
                ticket_ids=sorted(self.ids[(kind, key)]),
                examples=examples,
            )
            for (kind, key), (description, examples) in self.groups.items()
        ]
        return sorted(out, key=lambda c: (-c.count, c.kind, c.key))


def analyze(
    report: EvalReport,
    decisions: Sequence[EvalRecord] = (),
    *,
    max_examples: int = DEFAULT_EXAMPLES,
    min_count: int = 1,
) -> FailureSummary:
    """Cluster the report's failures. Clusters smaller than `min_count` are dropped."""
    b = _Builder(max_examples)
    failures = sorted(report.failures, key=lambda f: f.ticket_id)
    for f in failures:
        exp, got = f.expected_severity.value, f.got_severity.value
        if "wrong_severity" in f.kinds:
            b.add(
                "severity_pair",
                f"severity:{exp}->{got}",
                f"expected {exp}, system said {got}",
                _example(f),
            )
            b.add(
                "tier",
                f"tier:{f.customer_tier.value}",
                f"wrong severity on {f.customer_tier.value} tickets",
                _example(f),
            )
            if f.got_severity != f.raw_ai_severity:
                direction = "raised" if f.got_severity.rank < f.raw_ai_severity.rank else "lowered"
                for rule in f.applied_rules:
                    if rule == FLOOR_OVER_CAP:
                        continue
                    b.add(
                        "rule_override",
                        f"rule:{rule}",
                        f"rules {direction} the AI severity and the final severity is wrong "
                        f"(rule {rule} applied)",
                        _example(f, note=f"AI said {f.raw_ai_severity.value}, final {got}"),
                    )
        if "wrong_category" in f.kinds:
            ec, gc = f.expected_category.value, f.got_category.value
            b.add(
                "category_pair",
                f"category:{ec}->{gc}",
                f"expected category {ec}, system said {gc}",
                _example(f),
            )

    if report.swarm is not None:
        by_id = {t.id: t for t in report.tickets}
        failure_by_id = {f.ticket_id: f for f in failures}
        for d in sorted(report.swarm.judge_disagreements, key=lambda d: d.ticket_id):
            majority = d.majority_severity.value if d.majority_severity else "none"
            note = f"judges: {', '.join(d.reasons)}; majority {majority}"
            fail = failure_by_id.get(d.ticket_id)
            if fail is not None:
                example = _example(fail, note=note)
            else:
                row = by_id.get(d.ticket_id)
                example = Example(
                    ticket_id=d.ticket_id,
                    subject=d.subject,
                    body="",
                    customer_tier=row.customer_tier.value if row else "unknown",
                    expected_severity=d.expected_severity.value,
                    got_severity=d.system_severity.value,
                    raw_ai_severity=row.raw_ai_severity.value if row else None,
                    applied_rules=list(row.applied_rules) if row else [],
                    note=note,
                )
            for reason in d.reasons:
                b.add("judge_disagreement", f"judges:{reason}", f"swarm judges: {reason}", example)

    rows = {t.id: t for t in report.tickets}
    for record in sorted(decisions, key=lambda r: r.id):
        row = rows.get(record.id)
        if row is None or row.got_severity == record.expected_severity:
            continue
        got, exp = row.got_severity.value, record.expected_severity.value
        b.add(
            "human_correction",
            f"human:{got}->{exp}",
            f"a human reviewer changed {got} to {exp}",
            Example(
                ticket_id=record.id,
                subject=record.subject,
                body=_clip(record.body),
                customer_tier=record.customer_tier.value,
                expected_severity=exp,
                got_severity=got,
                raw_ai_severity=row.raw_ai_severity.value,
                applied_rules=list(row.applied_rules),
                note=record.notes,
            ),
        )

    return FailureSummary(
        report_run_id=report.run_id,
        prompt_version=report.prompt_version,
        mock=report.mock,
        n=report.metrics.n,
        n_failures=len(report.failures),
        metrics=headline(report.metrics),
        human_decisions=len(decisions),
        clusters=[c for c in b.clusters() if c.count >= min_count],
    )


# --- Text --------------------------------------------------------------------


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def format_metrics(metrics: dict[str, float | None]) -> str:
    return "\n".join(f"- {name}: {_fmt(value)}" for name, value in metrics.items())


def format_summary(summary: FailureSummary, *, max_clusters: int = 15) -> str:
    """Deterministic, compact text for the improver prompt and the CLI."""
    lines = [
        f"{summary.n_failures} of {summary.n} tickets failed (report {summary.report_run_id}, "
        f"prompt {summary.prompt_version}, mock={summary.mock}); "
        f"{summary.human_decisions} human decisions loaded.",
    ]
    for c in summary.clusters[:max_clusters]:
        lines += ["", f"### {c.key} ({c.kind}, {c.count} tickets): {c.description}"]
        lines += [_example_line(e) for e in c.examples]
    if len(summary.clusters) > max_clusters:
        lines += ["", f"({len(summary.clusters) - max_clusters} smaller clusters omitted)"]
    return "\n".join(lines)


def _example_line(e: Example) -> str:
    rules = ",".join(e.applied_rules) or "none"
    raw = e.raw_ai_severity or "?"
    line = (
        f"- [{e.ticket_id}] tier={e.customer_tier} expected={e.expected_severity} "
        f"got={e.got_severity} ai={raw} rules={rules} | {e.subject}"
    )
    if e.body:
        line += f" | {e.body}"
    if e.note:
        line += f" ({e.note})"
    return line
