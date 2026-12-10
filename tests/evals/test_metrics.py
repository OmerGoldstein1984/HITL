"""Eval metrics on hand-built rows with known answers. Pure functions, no pipeline."""

from __future__ import annotations

import pytest

from triage_hitl.agent.triage import INVALID_OUTPUT
from triage_hitl.evals.metrics import (
    TARGETS,
    EvalRow,
    category_accuracy,
    compute_metrics,
    confusion_matrix,
    hitl_rate,
    invalid_output_rate,
    is_hitl,
    is_invalid_output,
    paged_count,
    per_severity,
    percentile,
    sev1_recall,
    sev4_precision,
    severity_accuracy,
    team_accuracy,
)
from triage_hitl.models import (
    Category,
    CustomerTier,
    EvalRecord,
    HitlTrigger,
    Severity,
    TriageResult,
    TriggerHit,
)
from triage_hitl.pipeline import PipelineOutcome
from triage_hitl.rules import RuleOutcome

S1, S2, S3, S4 = Severity.SEV1, Severity.SEV2, Severity.SEV3, Severity.SEV4


def row(
    expected: Severity,
    got: Severity,
    *,
    exp_cat: Category = Category.BUG,
    got_cat: Category = Category.BUG,
    exp_team: str = "platform",
    got_team: str = "platform",
    triggers: list[TriggerHit] | None = None,
    needs_human: bool = False,
    reason: str | None = None,
    require_human: bool = False,
    paged: bool = False,
    latency_ms: int = 100,
    idx: int = 0,
) -> EvalRow:
    record = EvalRecord(
        id=f"eval_{idx:03d}",
        customer_id="cust_test",
        customer_tier=CustomerTier.PRO,
        subject="s",
        body="b",
        expected_severity=expected,
        expected_category=exp_cat,
        expected_team=exp_team,
    )
    result = TriageResult(
        ticket_id=record.id,
        severity=got,
        category=got_cat,
        team=got_team,
        summary="s",
        confidence=0.9,
        rationale="r",
        needs_human=needs_human,
        needs_human_reason=reason,
    )
    post = RuleOutcome(
        require_human=[TriggerHit(trigger=HitlTrigger.RULE, reason="rule")] if require_human else []
    )
    outcome = PipelineOutcome(
        result=result,
        raw_ai_severity=got,
        pre=RuleOutcome(),
        post=post,
        triggers=triggers or [],
        paged=paged,
        latency_ms=latency_ms,
    )
    return EvalRow(record=record, outcome=outcome)


# Expected -> got: 2x SEV1 correct, 1 SEV1 missed as SEV2, 1 SEV3 correct,
# 1 SEV3 predicted SEV4, 2 SEV4 correct.
MIXED = [
    row(S1, S1, idx=1),
    row(S1, S1, idx=2),
    row(S1, S2, idx=3),
    row(S3, S3, idx=4),
    row(S3, S4, idx=5),
    row(S4, S4, idx=6),
    row(S4, S4, idx=7),
]


class TestAccuracy:
    def test_severity_accuracy(self) -> None:
        assert severity_accuracy(MIXED) == pytest.approx(5 / 7)

    def test_category_and_team_accuracy(self) -> None:
        rows = [
            row(S3, S3, exp_cat=Category.BUG, got_cat=Category.BUG, exp_team="data"),
            row(S3, S3, exp_cat=Category.BILLING, got_cat=Category.BUG, got_team="payments"),
            row(S3, S3, exp_cat=Category.HOW_TO, got_cat=Category.HOW_TO),
            row(S3, S3, exp_cat=Category.OTHER, got_cat=Category.HOW_TO, exp_team="support"),
        ]
        assert category_accuracy(rows) == pytest.approx(0.5)
        # teams: data!=platform, platform!=payments, platform==platform, support!=platform
        assert team_accuracy(rows) == pytest.approx(0.25)

    def test_empty_rows_return_none(self) -> None:
        assert severity_accuracy([]) is None
        assert category_accuracy([]) is None
        assert team_accuracy([]) is None
        assert hitl_rate([]) is None
        assert invalid_output_rate([]) is None
        assert paged_count([]) == 0


class TestPerSeverity:
    def test_precision_recall_f1(self) -> None:
        scores = per_severity(MIXED)
        # SEV1: tp=2, fn=1, fp=0
        assert scores["sev1"].precision == pytest.approx(1.0)
        assert scores["sev1"].recall == pytest.approx(2 / 3)
        assert scores["sev1"].f1 == pytest.approx(0.8)
        assert scores["sev1"].support == 3
        # SEV2: never expected, predicted once (wrong) -> precision 0, recall undefined
        assert scores["sev2"].precision == pytest.approx(0.0)
        assert scores["sev2"].recall is None
        assert scores["sev2"].f1 is None
        assert scores["sev2"].support == 0
        # SEV4: tp=2, fp=1 (the SEV3), fn=0
        assert scores["sev4"].precision == pytest.approx(2 / 3)
        assert scores["sev4"].recall == pytest.approx(1.0)
        assert scores["sev4"].f1 == pytest.approx(0.8)

    def test_never_predicted_class_has_no_precision(self) -> None:
        scores = per_severity([row(S1, S2)])
        assert scores["sev1"].precision is None
        assert scores["sev1"].recall == pytest.approx(0.0)
        assert scores["sev1"].f1 is None

    def test_zero_precision_and_recall_gives_zero_f1(self) -> None:
        scores = per_severity([row(S1, S2), row(S2, S1)])
        assert scores["sev1"].precision == 0.0
        assert scores["sev1"].recall == 0.0
        assert scores["sev1"].f1 == 0.0

    def test_headline_class_metrics(self) -> None:
        assert sev1_recall(MIXED) == pytest.approx(2 / 3)
        assert sev4_precision(MIXED) == pytest.approx(2 / 3)
        assert sev1_recall([row(S3, S3)]) is None
        assert sev4_precision([row(S4, S3)]) is None


class TestConfusionMatrix:
    def test_rows_expected_columns_got(self) -> None:
        cm = confusion_matrix(MIXED)
        assert list(cm) == ["sev1", "sev2", "sev3", "sev4"]
        assert all(list(r) == ["sev1", "sev2", "sev3", "sev4"] for r in cm.values())
        assert cm["sev1"] == {"sev1": 2, "sev2": 1, "sev3": 0, "sev4": 0}
        assert cm["sev2"] == {"sev1": 0, "sev2": 0, "sev3": 0, "sev4": 0}
        assert cm["sev3"] == {"sev1": 0, "sev2": 0, "sev3": 1, "sev4": 1}
        assert cm["sev4"]["sev4"] == 2
        assert sum(sum(r.values()) for r in cm.values()) == len(MIXED)

    def test_empty(self) -> None:
        cm = confusion_matrix([])
        assert sum(sum(r.values()) for r in cm.values()) == 0


class TestHitlAndInvalid:
    def test_is_hitl(self) -> None:
        trig = [TriggerHit(trigger=HitlTrigger.LOW_CONFIDENCE, reason="0.4")]
        assert is_hitl(row(S3, S3, triggers=trig).outcome)
        assert is_hitl(row(S3, S3, needs_human=True, reason="ambiguous").outcome)
        assert is_hitl(row(S3, S3, require_human=True).outcome)
        assert not is_hitl(row(S3, S3).outcome)

    def test_hitl_rate(self) -> None:
        trig = [TriggerHit(trigger=HitlTrigger.RULE, reason="x")]
        rows = [row(S3, S3, triggers=trig), row(S3, S3), row(S3, S3), row(S3, S3)]
        assert hitl_rate(rows) == pytest.approx(0.25)

    def test_invalid_output(self) -> None:
        bad = row(S2, S2, needs_human=True, reason=INVALID_OUTPUT)
        api = row(S2, S2, needs_human=True, reason="llm_error: APITimeoutError")
        human = row(S2, S2, needs_human=True, reason="ambiguous")
        assert is_invalid_output(bad.outcome.result)
        assert is_invalid_output(api.outcome.result)
        assert not is_invalid_output(human.outcome.result)
        assert invalid_output_rate([bad, api, human, row(S3, S3)]) == pytest.approx(0.5)

    def test_paged_count(self) -> None:
        assert paged_count([row(S1, S1, paged=True), row(S2, S2, paged=True), row(S3, S3)]) == 2


class TestPercentile:
    def test_nearest_rank(self) -> None:
        values = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
        assert percentile(values, 50) == 50
        assert percentile(values, 95) == 100
        assert percentile(values, 0) == 10
        assert percentile([7], 95) == 7

    def test_unsorted_input(self) -> None:
        assert percentile([300, 100, 200], 50) == 200

    def test_empty_is_none(self) -> None:
        assert percentile([], 50) is None


class TestComputeMetrics:
    def test_all_fields(self) -> None:
        rows = [*MIXED, row(S2, S2, paged=True, latency_ms=900, idx=8)]
        m = compute_metrics(rows)
        assert m.n == 8
        assert m.severity_accuracy == pytest.approx(6 / 8)
        assert m.sev1_recall == pytest.approx(2 / 3)
        assert m.sev4_precision == pytest.approx(2 / 3)
        assert m.category_accuracy == 1.0
        assert m.team_accuracy == 1.0
        assert m.hitl_rate == 0.0
        assert m.invalid_output_rate == 0.0
        assert m.paged == 1
        assert m.latency_ms_p50 == 100
        assert m.latency_ms_p95 == 900
        assert set(m.per_severity) == {"sev1", "sev2", "sev3", "sev4"}
        assert m.confusion_matrix["sev2"]["sev2"] == 1
        dumped = m.model_dump(mode="json")
        assert "targets" in dumped and "confusion_matrix" in dumped

    def test_targets_pass_fail(self) -> None:
        m = compute_metrics(MIXED)
        names = {t.name for t in m.targets}
        assert names == {"severity_accuracy", "sev1_recall", "sev4_precision", "hitl_rate"}
        by = {t.name: t for t in m.targets}
        assert by["severity_accuracy"].passed is False  # 0.714 < 0.85
        assert by["sev1_recall"].passed is False
        assert by["sev4_precision"].passed is False
        assert by["hitl_rate"].passed is True  # 0.0 <= 0.25
        assert by["hitl_rate"].op == "<="
        assert by["severity_accuracy"].target == TARGETS["severity_accuracy"][1]

    def test_perfect_rows_pass_all_targets(self) -> None:
        rows = [row(s, s, idx=i) for i, s in enumerate([S1, S2, S3, S4])]
        assert all(t.passed for t in compute_metrics(rows).targets)
        assert compute_metrics(rows).all_targets_passed is True

    def test_empty_rows_do_not_crash(self) -> None:
        m = compute_metrics([])
        assert m.n == 0
        assert m.severity_accuracy is None
        assert m.latency_ms_p50 is None
        assert all(t.passed is None for t in m.targets)
        assert m.all_targets_passed is False
