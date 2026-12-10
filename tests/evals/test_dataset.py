"""`data/labeled.jsonl`: schema, ids, distribution, hard cases, generator parity."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from triage_hitl.agent.triage import TEAMS
from triage_hitl.evals.dataset_gen import generate, to_jsonl
from triage_hitl.evals.runner import load_dataset
from triage_hitl.models import Category, CustomerTier, EvalRecord, Severity

DATASET = Path(__file__).resolve().parents[2] / "data" / "labeled.jsonl"
TARGET_DIST = {Severity.SEV1: 20, Severity.SEV2: 30, Severity.SEV3: 50, Severity.SEV4: 50}


@pytest.fixture(scope="module")
def records() -> list[EvalRecord]:
    return load_dataset(DATASET)


def test_every_line_validates_as_eval_record() -> None:
    lines = [ln for ln in DATASET.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert 140 <= len(lines) <= 160
    for line in lines:
        EvalRecord.model_validate_json(line)
        # no keys outside the EvalRecord schema (T8 exports the same shape)
        assert set(json.loads(line)) <= set(EvalRecord.model_fields)


def test_ids_unique_and_sequential(records: list[EvalRecord]) -> None:
    ids = [r.id for r in records]
    assert len(ids) == len(set(ids))
    assert ids == [f"eval_{i:03d}" for i in range(1, len(ids) + 1)]


def test_severity_distribution_near_targets(records: list[EvalRecord]) -> None:
    counts = Counter(r.expected_severity for r in records)
    for sev, target in TARGET_DIST.items():
        assert abs(counts[sev] - target) <= 5, (sev, counts[sev])


def test_coverage_of_categories_teams_tiers(records: list[EvalRecord]) -> None:
    assert {r.expected_category for r in records} == set(Category)
    assert {r.expected_team for r in records} == set(TEAMS)
    assert {r.customer_tier for r in records} == set(CustomerTier)


def test_all_synthetic(records: list[EvalRecord]) -> None:
    assert all(r.source == "synthetic" for r in records)


def test_hard_cases(records: list[EvalRecord]) -> None:
    hard = [r for r in records if (r.notes or "").startswith("hard:")]
    assert len(hard) >= 30
    kinds = {r.notes.split(":", 1)[1].split(";")[0].strip() for r in hard if r.notes}
    for kind in (
        "angry_trivial",
        "calm_outage",
        "sarcasm",
        "missing_info",
        "mixed_signals",
        "enterprise_noise",
        "security_casual",
        "non_native",
        "very_short",
        "long_rambling",
    ):
        assert kind in kinds, kind


def test_teams_follow_category_conventions(records: list[EvalRecord]) -> None:
    for r in records:
        if r.expected_category in {Category.HOW_TO, Category.FEATURE_REQUEST}:
            assert r.expected_team == "support", r.id
        if r.expected_category is Category.BILLING:
            assert r.expected_team == "payments", r.id
        if r.expected_category is Category.SECURITY:
            assert r.expected_team == "security", r.id
        if r.expected_category is Category.ACCOUNT_ACCESS:
            assert r.expected_team == "identity", r.id


def test_file_matches_generator() -> None:
    """The committed file is exactly what the deterministic generator writes."""
    assert DATASET.read_text(encoding="utf-8") == to_jsonl(generate())
