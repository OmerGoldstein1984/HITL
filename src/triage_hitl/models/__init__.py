"""Domain vocabulary: tickets, severities, triage results, HITL review items, settings."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = [
    "Category",
    "Customer",
    "CustomerTier",
    "EvalRecord",
    "HitlTrigger",
    "ReviewDecision",
    "ReviewItem",
    "ReviewStatus",
    "Settings",
    "Severity",
    "Ticket",
    "TriageResult",
    "TriggerHit",
    "as_utc",
    "utcnow",
]


def utcnow() -> datetime:
    """Timezone-aware current UTC time."""
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """SQLite drops tzinfo; treat naive datetimes read back from it as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class Severity(StrEnum):
    """Incident severity: SEV1 = outage/critical (page now) .. SEV4 = question/noise."""

    SEV1 = "sev1"
    SEV2 = "sev2"
    SEV3 = "sev3"
    SEV4 = "sev4"

    @property
    def rank(self) -> int:
        """1 for SEV1 (most severe) .. 4 for SEV4."""
        return int(self.value.removeprefix("sev"))


class Category(StrEnum):
    """What kind of problem the ticket describes."""

    OUTAGE = "outage"
    PERFORMANCE = "performance"
    BUG = "bug"
    BILLING = "billing"
    SECURITY = "security"
    DATA_LOSS = "data_loss"
    ACCOUNT_ACCESS = "account_access"
    FEATURE_REQUEST = "feature_request"
    HOW_TO = "how_to"
    OTHER = "other"


class CustomerTier(StrEnum):
    """Customer plan; enterprise tickets get stricter rules."""

    ENTERPRISE = "enterprise"
    PRO = "pro"
    FREE = "free"


class HitlTrigger(StrEnum):
    """Why a ticket goes to a human: AI unsure, low confidence, a rule, or AI-vs-rules clash."""

    AI_FLAGGED = "ai_flagged"
    LOW_CONFIDENCE = "low_confidence"
    RULE = "rule"
    DISAGREEMENT = "disagreement"


class ReviewStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


class Customer(BaseModel):
    id: str
    name: str
    tier: CustomerTier


class Ticket(BaseModel):
    """A support ticket as it arrives from a customer."""

    id: str
    customer_id: str
    customer_tier: CustomerTier
    subject: str
    body: str
    created_at: datetime = Field(default_factory=utcnow)
    source: str = "api"


class TriageResult(BaseModel):
    """The triage decision: severity, category, owning team, confidence, and why."""

    ticket_id: str
    severity: Severity
    category: Category
    team: str
    summary: str = Field(max_length=500)
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str
    applied_rules: list[str] = []
    needs_human: bool = False
    needs_human_reason: str | None = None


class TriggerHit(BaseModel):
    """One HITL trigger with a human-readable reason."""

    trigger: HitlTrigger
    reason: str


class ReviewItem(BaseModel):
    """A ticket waiting in (or resolved from) the human review queue."""

    id: str
    ticket: Ticket
    result: TriageResult
    triggers: list[TriggerHit]
    status: ReviewStatus = ReviewStatus.PENDING
    created_at: datetime = Field(default_factory=utcnow)


class ReviewDecision(BaseModel):
    """What the human reviewer decided; becomes a new labeled training/eval example."""

    review_id: str
    severity: Severity
    category: Category
    team: str
    accepted_ai: bool
    notes: str | None = None
    reviewer: str
    decided_at: datetime = Field(default_factory=utcnow)


class EvalRecord(BaseModel):
    """One row of `data/labeled.jsonl`: a ticket plus its expected triage."""

    id: str
    customer_id: str
    customer_tier: CustomerTier
    subject: str
    body: str
    created_at: datetime = Field(default_factory=utcnow)
    expected_severity: Severity
    expected_category: Category
    expected_team: str
    notes: str | None = None
    source: str | None = None

    def to_ticket(self) -> Ticket:
        return Ticket(
            id=self.id,
            customer_id=self.customer_id,
            customer_tier=self.customer_tier,
            subject=self.subject,
            body=self.body,
            created_at=self.created_at,
            source="eval",
        )


class Settings(BaseSettings):
    """Runtime config from env/.env: thresholds, model, DB path, API keys."""

    model_config = SettingsConfigDict(
        env_prefix="TRIAGE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    db_path: Path = Path("data/triage.db")
    confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    sev1_confidence_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    prompt_version: str = "v1"
    nim_model: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    nim_base_url: str = "https://integrate.api.nvidia.com/v1"

    nvidia_api_key: SecretStr | None = Field(default=None, validation_alias="NVIDIA_API_KEY")
    langfuse_public_key: str | None = Field(default=None, validation_alias="LANGFUSE_PUBLIC_KEY")
    langfuse_secret_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_SECRET_KEY"
    )
    langfuse_host: str | None = Field(default=None, validation_alias="LANGFUSE_HOST")

    def threshold_for(self, severity: Severity) -> float:
        """Minimum AI confidence to skip human review: stricter for SEV1."""
        if severity is Severity.SEV1:
            return self.sev1_confidence_threshold
        return self.confidence_threshold

    @property
    def langfuse_enabled(self) -> bool:
        """Tracing is a no-op unless both Langfuse keys are set and non-blank."""
        return bool(self.langfuse_public_key) and bool(
            self.langfuse_secret_key and self.langfuse_secret_key.get_secret_value()
        )
