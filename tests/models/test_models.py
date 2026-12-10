from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from triage_hitl.models import (
    Category,
    CustomerTier,
    EvalRecord,
    HitlTrigger,
    ReviewDecision,
    ReviewItem,
    ReviewStatus,
    Settings,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)


def make_ticket() -> Ticket:
    return Ticket(
        id="T-1",
        customer_id="C-1",
        customer_tier=CustomerTier.ENTERPRISE,
        subject="Checkout is down",
        body="All payments fail with 500 since 10:00 UTC.",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        source="api",
    )


def make_result(**overrides: object) -> TriageResult:
    data: dict[str, object] = {
        "ticket_id": "T-1",
        "severity": Severity.SEV1,
        "category": Category.OUTAGE,
        "team": "payments",
        "summary": "Checkout outage",
        "confidence": 0.9,
        "rationale": "All payments failing",
    }
    data.update(overrides)
    return TriageResult.model_validate(data)


def test_severity_values_and_rank() -> None:
    assert [s.value for s in Severity] == ["sev1", "sev2", "sev3", "sev4"]
    assert Severity.SEV1.rank == 1
    assert Severity.SEV4.rank == 4
    assert Severity("sev2") is Severity.SEV2


def test_category_values() -> None:
    assert {c.value for c in Category} == {
        "outage",
        "performance",
        "bug",
        "billing",
        "security",
        "data_loss",
        "account_access",
        "feature_request",
        "how_to",
        "other",
    }


def test_tier_trigger_and_status_values() -> None:
    assert {t.value for t in CustomerTier} == {"enterprise", "pro", "free"}
    assert {t.value for t in HitlTrigger} == {
        "ai_flagged",
        "low_confidence",
        "rule",
        "disagreement",
    }
    assert ReviewStatus.PENDING.value == "pending"


def test_triage_result_defaults() -> None:
    result = make_result()
    assert result.applied_rules == []
    assert result.needs_human is False
    assert result.needs_human_reason is None


@pytest.mark.parametrize("confidence", [-0.01, 1.01])
def test_confidence_out_of_bounds_rejected(confidence: float) -> None:
    with pytest.raises(ValidationError):
        make_result(confidence=confidence)


@pytest.mark.parametrize("confidence", [0.0, 1.0])
def test_confidence_bounds_inclusive(confidence: float) -> None:
    assert make_result(confidence=confidence).confidence == confidence


def test_summary_max_length() -> None:
    assert len(make_result(summary="x" * 500).summary) == 500
    with pytest.raises(ValidationError):
        make_result(summary="x" * 501)


def test_invalid_enum_rejected() -> None:
    with pytest.raises(ValidationError):
        make_result(severity="sev5")
    with pytest.raises(ValidationError):
        make_result(category="weather")


def test_triage_result_json_round_trip() -> None:
    result = make_result(applied_rules=["enterprise_sev1"], needs_human=True)
    assert TriageResult.model_validate_json(result.model_dump_json()) == result


def test_review_item_json_round_trip() -> None:
    item = ReviewItem(
        id="R-1",
        ticket=make_ticket(),
        result=make_result(),
        triggers=[TriggerHit(trigger=HitlTrigger.RULE, reason="enterprise + sev1")],
    )
    assert item.status is ReviewStatus.PENDING
    restored = ReviewItem.model_validate_json(item.model_dump_json())
    assert restored == item
    assert restored.triggers[0].trigger is HitlTrigger.RULE


def test_review_decision_defaults() -> None:
    decision = ReviewDecision(
        review_id="R-1",
        severity=Severity.SEV2,
        category=Category.OUTAGE,
        team="payments",
        accepted_ai=False,
        reviewer="alice",
    )
    assert decision.notes is None
    assert decision.decided_at.tzinfo is not None


def test_eval_record_parses_jsonl_row_and_builds_ticket() -> None:
    row = (
        '{"id": "E-1", "customer_id": "C-9", "customer_tier": "free", "subject": "How to export?",'
        ' "body": "Where is CSV export?", "expected_severity": "sev4",'
        ' "expected_category": "how_to", "expected_team": "support"}'
    )
    record = EvalRecord.model_validate_json(row)
    assert record.expected_severity is Severity.SEV4
    assert record.notes is None
    ticket = record.to_ticket()
    assert ticket.id == "E-1"
    assert ticket.customer_tier is CustomerTier.FREE


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("NVIDIA_API_KEY", "TRIAGE_CONFIDENCE_THRESHOLD", "LANGFUSE_PUBLIC_KEY"):
        monkeypatch.delenv(var, raising=False)
    settings = Settings(_env_file=None)
    assert settings.confidence_threshold == 0.7
    assert settings.sev1_confidence_threshold == 0.8
    assert settings.prompt_version == "v1"
    assert settings.nim_model == "nvidia/nemotron-3.5-lightning-30b-a3b"
    assert settings.nim_base_url == "https://integrate.api.nvidia.com/v1"
    assert settings.nvidia_api_key is None
    assert settings.langfuse_enabled is False


def test_settings_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRIAGE_DB_PATH", "/tmp/x.db")
    monkeypatch.setenv("TRIAGE_CONFIDENCE_THRESHOLD", "0.5")
    monkeypatch.setenv("TRIAGE_NIM_MODEL", "some/model")
    monkeypatch.setenv("NVIDIA_API_KEY", "nv-test")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_HOST", "http://langfuse:3000")
    settings = Settings(_env_file=None)
    assert settings.db_path == Path("/tmp/x.db")
    assert settings.confidence_threshold == 0.5
    assert settings.nim_model == "some/model"
    assert settings.nvidia_api_key is not None
    assert settings.nvidia_api_key.get_secret_value() == "nv-test"
    assert "nv-test" not in repr(settings)
    assert settings.langfuse_public_key == "pk-test"
    assert settings.langfuse_secret_key is not None
    assert settings.langfuse_secret_key.get_secret_value() == "sk-test"
    assert settings.langfuse_host == "http://langfuse:3000"
    assert settings.langfuse_enabled is True


def test_blank_langfuse_keys_disable_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "")
    assert Settings(_env_file=None).langfuse_enabled is False  # type: ignore[call-arg]
