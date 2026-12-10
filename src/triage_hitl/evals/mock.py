"""`MockClassifier`: deterministic keyword triage for `triage eval --mock`. No network.

It exists to exercise the eval harness end to end, not to be accurate. It is a fair
keyword baseline: right on plainly worded tickets, wrong on many hard cases (tone,
sarcasm, mixed signals), so metrics are non-trivial. Its numbers say nothing about the
real model.
"""

from __future__ import annotations

import re
from typing import Final

from triage_hitl.agent.triage import TriageContext
from triage_hitl.models import Category, Severity, Ticket, TriageResult
from triage_hitl.observability import TraceHandle

__all__ = ["MOCK_MODEL", "MockClassifier"]

MOCK_MODEL: Final = "mock"


def _pattern(*phrases: str) -> re.Pattern[str]:
    return re.compile("|".join(rf"\b{p}" for p in phrases), re.IGNORECASE)


# Category signals, checked in order: the first match wins.
_CATEGORY_SIGNALS: Final[list[tuple[Category, re.Pattern[str]]]] = [
    (
        Category.SECURITY,
        _pattern(
            "breach",
            "exposed",
            "phishing",
            "pentest",
            "vulnerab",
            "brute",
            "taken over",
            "another company",
            "other companies",
            "unknown country",
            "soc 2",
            "gdpr",
            "encrypted",
            "publicly",
        ),
    ),
    (
        Category.DATA_LOSS,
        _pattern("deleted", "disappeared", "wiped", "corrupted", "overwritten", "set every"),
    ),
    (
        Category.FEATURE_REQUEST,
        _pattern(
            "feature request",
            "would love",
            "would be (nice|great)",
            "please add",
            "could you support",
            "any plans",
            "roadmap",
            "could exports",
            "would help",
            "any chance",
        ),
    ),
    (
        Category.BILLING,
        _pattern(
            "invoice",
            "charged",
            "charge",
            "refund",
            "billing",
            "billed",
            r"vat\b",
            "discount",
            r"plan\b",
            "price",
        ),
    ),
    (
        Category.ACCOUNT_ACCESS,
        _pattern(
            "sso",
            "saml",
            "mfa",
            "2fa",
            "two-factor",
            "sign in",
            "sign-in",
            "locked",
            "scim",
            "provision",
            "password",
            "cant get in",
        ),
    ),
    (
        Category.OUTAGE,
        _pattern(
            "50[0-9]",
            "unavailable",
            "not load",
            "will not load",
            "blank page",
            r"down\b",
            "not open",
            "returns 404",
            "nothing in the product loads",
        ),
    ),
    (
        Category.PERFORMANCE,
        _pattern(
            "slow",
            "latency",
            "crawling",
            "takes? (about )?[0-9]",
            "timing out",
            "time out",
            "times out",
            r"late\b",
        ),
    ),
    (
        Category.HOW_TO,
        _pattern(
            "how do",
            "how to",
            "how i can",
            "where (do|can|is|are)",
            "can i",
            "can we",
            "is there a way",
            "is it possible",
            "what are the steps",
            "what's the way",
            "do you offer",
        ),
    ),
]

_OTHER: Final = _pattern(
    "thank",
    "love the",
    "great",
    "hiring",
    "partnership",
    "seo",
    "survey",
    "feedback",
    "logo",
    "typo",
    "account owner",
    "call me",
)

_SCOPE: Final = _pattern(
    "all of our",
    "all our",
    "all users",
    "every user",
    "everyone",
    "nobody",
    "none of our",
    "whole",
    "other customers",
    "other companies",
    "partner",
    "forum",
    "every request",
    "every call",
    "every page",
    "for any",
    "all [0-9]+",
    "for all",
    "every (one|query)",
)
_BLOCKED: Final = _pattern(
    "blocked",
    "no workaround",
    "cannot work",
    "cannot sell",
    "cannot",
    "missing client",
    "deadline",
    "stuck",
)
_WORKAROUND: Final = _pattern(
    "workaround",
    "still usable",
    "still works",
    "still finishes",
    "for now",
    "in the meantime",
    "instead",
    "fine",
    "by hand",
    "manually",
)

_TEAM_BY_CATEGORY: Final[dict[Category, str]] = {
    Category.OUTAGE: "platform",
    Category.PERFORMANCE: "platform",
    Category.BILLING: "payments",
    Category.SECURITY: "security",
    Category.DATA_LOSS: "data",
    Category.ACCOUNT_ACCESS: "identity",
    Category.FEATURE_REQUEST: "support",
    Category.HOW_TO: "support",
    Category.OTHER: "support",
}
_DATA_AREA: Final = _pattern("export", "import", "report", "sync", "search", "analytics", "csv")
_IDENTITY_AREA: Final = _pattern("invite", "logout", "session", "role", "permission")
_PAYMENTS_AREA: Final = _pattern("invoice", "receipt")


class MockClassifier:
    """Satisfies the pipeline's `Classifier` protocol with keyword heuristics."""

    prompt_version = MOCK_MODEL

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        text = f"{ticket.subject}\n{ticket.body}"
        category = self._category(text)
        severity, confidence = self._severity(text, category)
        team = self._team(text, category)
        needs_human, reason = False, None
        if category is Category.SECURITY and severity is not Severity.SEV4:
            needs_human, reason = True, "security_or_legal"
        elif len(ticket.body) < 30:
            needs_human, reason, confidence = True, "missing_info", min(confidence, 0.45)
        applied = list(context.pre.applied_rules) if context and context.pre else []
        return TriageResult(
            ticket_id=ticket.id,
            severity=severity,
            category=category,
            team=team,
            summary=ticket.subject[:300],
            confidence=confidence,
            rationale=f"Mock keyword triage: {category.value} -> {severity.value}.",
            applied_rules=applied,
            needs_human=needs_human,
            needs_human_reason=reason,
        )

    @staticmethod
    def _category(text: str) -> Category:
        for category, pattern in _CATEGORY_SIGNALS:
            if pattern.search(text):
                return category
        if _OTHER.search(text):
            return Category.OTHER
        return Category.BUG

    @staticmethod
    def _severity(text: str, category: Category) -> tuple[Severity, float]:
        if category in {Category.HOW_TO, Category.FEATURE_REQUEST, Category.OTHER}:
            return Severity.SEV4, 0.9
        if category is Category.SECURITY and re.search(
            r"\b(soc 2|gdpr|encrypted)", text, re.IGNORECASE
        ):
            return Severity.SEV4, 0.75
        scoped = bool(_SCOPE.search(text))
        if category is Category.DATA_LOSS or (
            category in {Category.OUTAGE, Category.SECURITY} and scoped
        ):
            return Severity.SEV1, 0.9
        if _WORKAROUND.search(text):
            return Severity.SEV3, 0.8
        if scoped or _BLOCKED.search(text):
            return Severity.SEV2, 0.8
        return Severity.SEV3, 0.7

    @staticmethod
    def _team(text: str, category: Category) -> str:
        if category in _TEAM_BY_CATEGORY:
            return _TEAM_BY_CATEGORY[category]
        if _PAYMENTS_AREA.search(text):
            return "payments"
        if _IDENTITY_AREA.search(text):
            return "identity"
        if _DATA_AREA.search(text):
            return "data"
        return "platform"
