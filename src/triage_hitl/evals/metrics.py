"""Eval metrics: pure functions over `EvalRow` (labeled record + pipeline outcome).

Every ratio returns `None` when its denominator is zero (no rows, a class never
expected or never predicted), so an empty or lopsided run never crashes.

Definitions:

- severity / category / team accuracy: share of rows where the final (rules-applied)
  value equals the label.
- per-severity precision, recall, F1 (one-vs-rest). F1 is `None` if precision or
  recall is `None`, and 0.0 if both are 0.
- SEV1 recall: recall of `sev1` (missed outages are the costliest error).
- SEV4 precision ("noise precision"): of tickets predicted `sev4`, the share that
  really are noise (a real problem filed as noise is never looked at).
- HITL rate: share routed to a human: any gate trigger, the AI's own `needs_human`,
  or a rule that requires a human (`post.require_human`), so the metric holds even
  when no gate hook is registered.
- invalid-output rate: share where the agent fell back to its fail-safe
  (`needs_human_reason` is `invalid_output` or starts with `llm_error`).
- latency p50/p95: nearest-rank percentiles of `PipelineOutcome.latency_ms`.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, computed_field

from triage_hitl.agent.triage import INVALID_OUTPUT
from triage_hitl.models import EvalRecord, Severity, TriageResult
from triage_hitl.pipeline import PipelineOutcome

__all__ = [
    "LLM_ERROR_PREFIX",
    "SEVERITIES",
    "TARGETS",
    "ClassScores",
    "EvalMetrics",
    "EvalRow",
    "TargetCheck",
    "category_accuracy",
    "check_targets",
    "compute_metrics",
    "confusion_matrix",
    "hitl_rate",
    "invalid_output_rate",
    "is_hitl",
    "is_invalid_output",
    "paged_count",
    "per_severity",
    "percentile",
    "sev1_recall",
    "sev4_precision",
    "severity_accuracy",
    "team_accuracy",
]

SEVERITIES: Final[tuple[Severity, ...]] = (
    Severity.SEV1,
    Severity.SEV2,
    Severity.SEV3,
    Severity.SEV4,
)
LLM_ERROR_PREFIX: Final = "llm_error"

Op = Literal[">=", "<="]

TARGETS: Final[dict[str, tuple[Op, float]]] = {
    # spec Success Criteria 2 and 3
    "severity_accuracy": (">=", 0.85),
    "sev1_recall": (">=", 0.95),
    "sev4_precision": (">=", 0.90),
    "hitl_rate": ("<=", 0.25),
}


@dataclass(frozen=True)
class EvalRow:
    """One labeled ticket and what the pipeline decided for it."""

    record: EvalRecord
    outcome: PipelineOutcome


class ClassScores(BaseModel):
    precision: float | None
    recall: float | None
    f1: float | None
    support: int  # rows with this expected label


class TargetCheck(BaseModel):
    name: str
    op: Op
    target: float
    value: float | None
    passed: bool | None  # None when the value could not be computed


class EvalMetrics(BaseModel):
    n: int
    severity_accuracy: float | None
    category_accuracy: float | None
    team_accuracy: float | None
    sev1_recall: float | None
    sev4_precision: float | None
    hitl_rate: float | None
    invalid_output_rate: float | None
    paged: int
    latency_ms_p50: float | None
    latency_ms_p95: float | None
    per_severity: dict[str, ClassScores]
    confusion_matrix: dict[str, dict[str, int]]  # expected -> got -> count
    targets: list[TargetCheck]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def all_targets_passed(self) -> bool:
        return all(t.passed is True for t in self.targets)


# --- Helpers -----------------------------------------------------------------


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def _share(rows: Sequence[EvalRow], pred: Callable[[EvalRow], bool]) -> float | None:
    return _ratio(sum(1 for r in rows if pred(r)), len(rows))


# --- Accuracy ----------------------------------------------------------------


def severity_accuracy(rows: Sequence[EvalRow]) -> float | None:
    return _share(rows, lambda r: r.outcome.result.severity == r.record.expected_severity)


def category_accuracy(rows: Sequence[EvalRow]) -> float | None:
    return _share(rows, lambda r: r.outcome.result.category == r.record.expected_category)


def team_accuracy(rows: Sequence[EvalRow]) -> float | None:
    return _share(rows, lambda r: r.outcome.result.team == r.record.expected_team)


# --- Per class ---------------------------------------------------------------


def per_severity(rows: Sequence[EvalRow]) -> dict[str, ClassScores]:
    """One-vs-rest precision, recall, F1 for each severity, keyed by its value."""
    scores: dict[str, ClassScores] = {}
    for sev in SEVERITIES:
        tp = sum(
            1
            for r in rows
            if r.record.expected_severity == sev and r.outcome.result.severity == sev
        )
        predicted = sum(1 for r in rows if r.outcome.result.severity == sev)
        actual = sum(1 for r in rows if r.record.expected_severity == sev)
        precision = _ratio(tp, predicted)
        recall = _ratio(tp, actual)
        f1: float | None
        if precision is None or recall is None:
            f1 = None
        elif precision + recall == 0:
            f1 = 0.0
        else:
            f1 = 2 * precision * recall / (precision + recall)
        scores[sev.value] = ClassScores(precision=precision, recall=recall, f1=f1, support=actual)
    return scores


def sev1_recall(rows: Sequence[EvalRow]) -> float | None:
    return per_severity(rows)[Severity.SEV1.value].recall


def sev4_precision(rows: Sequence[EvalRow]) -> float | None:
    return per_severity(rows)[Severity.SEV4.value].precision


def confusion_matrix(rows: Sequence[EvalRow]) -> dict[str, dict[str, int]]:
    """4x4 counts: `cm[expected][got]`, both ordered sev1..sev4."""
    cm = {e.value: {g.value: 0 for g in SEVERITIES} for e in SEVERITIES}
    for r in rows:
        cm[r.record.expected_severity.value][r.outcome.result.severity.value] += 1
    return cm


# --- HITL, failures, paging --------------------------------------------------


def is_hitl(outcome: PipelineOutcome) -> bool:
    """Routed to a human: a gate trigger, the AI's own flag, or a rule demanding review."""
    return bool(outcome.triggers or outcome.result.needs_human or outcome.post.require_human)


def is_invalid_output(result: TriageResult) -> bool:
    """The agent's fail-safe fired: unparseable output or an API error."""
    reason = result.needs_human_reason or ""
    return reason == INVALID_OUTPUT or reason.startswith(LLM_ERROR_PREFIX)


def hitl_rate(rows: Sequence[EvalRow]) -> float | None:
    return _share(rows, lambda r: is_hitl(r.outcome))


def invalid_output_rate(rows: Sequence[EvalRow]) -> float | None:
    return _share(rows, lambda r: is_invalid_output(r.outcome.result))


def paged_count(rows: Sequence[EvalRow]) -> int:
    return sum(1 for r in rows if r.outcome.paged)


# --- Latency -----------------------------------------------------------------


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile (`p` in 0..100). `None` for no values."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(p / 100 * len(ordered)) - 1)
    return ordered[min(index, len(ordered) - 1)]


# --- Summary -----------------------------------------------------------------


def check_targets(values: dict[str, float | None]) -> list[TargetCheck]:
    """Compare metric values to the spec targets in `TARGETS`."""
    checks = []
    for name, (op, target) in TARGETS.items():
        value = values.get(name)
        passed: bool | None
        if value is None:
            passed = None
        elif op == ">=":
            passed = value >= target
        else:
            passed = value <= target
        checks.append(TargetCheck(name=name, op=op, target=target, value=value, passed=passed))
    return checks


def compute_metrics(rows: Sequence[EvalRow]) -> EvalMetrics:
    latencies = [r.outcome.latency_ms for r in rows]
    scores = per_severity(rows)
    headline = {
        "severity_accuracy": severity_accuracy(rows),
        "sev1_recall": scores[Severity.SEV1.value].recall,
        "sev4_precision": scores[Severity.SEV4.value].precision,
        "hitl_rate": hitl_rate(rows),
    }
    return EvalMetrics(
        n=len(rows),
        severity_accuracy=headline["severity_accuracy"],
        category_accuracy=category_accuracy(rows),
        team_accuracy=team_accuracy(rows),
        sev1_recall=headline["sev1_recall"],
        sev4_precision=headline["sev4_precision"],
        hitl_rate=headline["hitl_rate"],
        invalid_output_rate=invalid_output_rate(rows),
        paged=paged_count(rows),
        latency_ms_p50=percentile(latencies, 50),
        latency_ms_p95=percentile(latencies, 95),
        per_severity=scores,
        confusion_matrix=confusion_matrix(rows),
        targets=check_targets(headline),
    )
