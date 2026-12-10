"""Shared contract: every typed model and the app settings.

All packages import from here (`from triage_hitl.models import X`). Changing a field
here is a contract change: the spec requires asking first for `TriageResult`.
"""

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
    "utcnow",
]


def utcnow() -> datetime:
    """Timezone-aware current UTC time. Use for every timestamp default."""
    return datetime.now(UTC)


# --- Enums -------------------------------------------------------------------


class Severity(StrEnum):
    SEV1 = "sev1"  # customer-facing outage
    SEV2 = "sev2"
    SEV3 = "sev3"
    SEV4 = "sev4"  # noise / question

    @property
    def rank(self) -> int:
        """1 for SEV1 (most severe) .. 4 for SEV4. Gap math: abs(a.rank - b.rank)."""
        return int(self.value.removeprefix("sev"))


class Category(StrEnum):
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
    ENTERPRISE = "enterprise"
    PRO = "pro"
    FREE = "free"


class HitlTrigger(StrEnum):
    AI_FLAGGED = "ai_flagged"  # model set needs_human
    LOW_CONFIDENCE = "low_confidence"
    RULE = "rule"  # a rule demanded review
    DISAGREEMENT = "disagreement"  # rules vs AI severity gap >= 2


class ReviewStatus(StrEnum):
    PENDING = "pending"
    RESOLVED = "resolved"


# --- Domain ------------------------------------------------------------------


class Customer(BaseModel):
    id: str
    name: str
    tier: CustomerTier


class Ticket(BaseModel):
    id: str
    customer_id: str
    customer_tier: CustomerTier
    subject: str
    body: str
    created_at: datetime = Field(default_factory=utcnow)
    source: str = "api"  # intake channel: api, jsonl, simulator, seed


class TriageResult(BaseModel):
    """AI output. The LLM response is validated into this class, never used as a dict."""

    ticket_id: str
    severity: Severity
    category: Category
    team: str
    summary: str = Field(max_length=500)
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str
    applied_rules: list[str] = []
    needs_human: bool = False  # set by the AI itself
    needs_human_reason: str | None = None


class TriggerHit(BaseModel):
    trigger: HitlTrigger
    reason: str


class ReviewItem(BaseModel):
    id: str
    ticket: Ticket
    result: TriageResult
    triggers: list[TriggerHit]
    status: ReviewStatus = ReviewStatus.PENDING
    created_at: datetime = Field(default_factory=utcnow)


class ReviewDecision(BaseModel):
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
    source: str | None = None  # label provenance: synthetic, human_review, ...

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


# --- Settings ----------------------------------------------------------------


class Settings(BaseSettings):
    """App settings. `TRIAGE_*` env vars, plus un-prefixed provider keys."""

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

    @property
    def langfuse_enabled(self) -> bool:
        """Tracing is a no-op unless both Langfuse keys are set and non-blank."""
        return bool(self.langfuse_public_key) and bool(
            self.langfuse_secret_key and self.langfuse_secret_key.get_secret_value()
        )
