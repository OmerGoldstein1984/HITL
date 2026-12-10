from dataclasses import dataclass, field
from pathlib import Path

import pytest

from triage_hitl.models import (
    Category,
    CustomerTier,
    HitlTrigger,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)
from triage_hitl.rules import FLOOR_OVER_CAP, RuleConfigError, RuleEngine, RuleOutcome


def make_ticket(
    subject: str = "Question",
    body: str = "Hello there.",
    tier: CustomerTier = CustomerTier.PRO,
) -> Ticket:
    return Ticket(id="T-1", customer_id="C-1", customer_tier=tier, subject=subject, body=body)


def make_result(
    severity: Severity = Severity.SEV3,
    category: Category = Category.BUG,
    applied_rules: list[str] | None = None,
) -> TriageResult:
    return TriageResult(
        ticket_id="T-1",
        severity=severity,
        category=category,
        team="core",
        summary="s",
        confidence=0.9,
        rationale="r",
        applied_rules=applied_rules or [],
    )


@pytest.fixture(scope="module")
def engine() -> RuleEngine:
    return RuleEngine.default()


# --- Default pre rules ---------------------------------------------------------


@dataclass
class PreCase:
    name: str
    subject: str
    body: str = ""
    tier: CustomerTier = CustomerTier.PRO
    floor: Severity | None = None
    cap: Severity | None = None
    rules: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


PRE_CASES = [
    PreCase("outage down", "Site is down", floor=Severity.SEV1, rules=["outage-keywords"]),
    PreCase("outage word", "Major outage in EU", floor=Severity.SEV1, rules=["outage-keywords"]),
    PreCase(
        "500 errors",
        "Checkout",
        "We get 500 errors",
        floor=Severity.SEV1,
        rules=["outage-keywords"],
    ),
    PreCase("500 error", "API returns 500 error", floor=Severity.SEV1, rules=["outage-keywords"]),
    PreCase("cannot log in", "Cannot log in", floor=Severity.SEV1, rules=["outage-keywords"]),
    PreCase("can't log in", "x", "We can't log in", floor=Severity.SEV1, rules=["outage-keywords"]),
    PreCase(
        "curly apostrophe",
        "x",
        "We can\u2019t log in",
        floor=Severity.SEV1,
        rules=["outage-keywords"],
    ),
    PreCase("data not loading", "Data not loading", floor=Severity.SEV1, rules=["outage-keywords"]),
    PreCase(
        "unreachable", "x", "site   unreachable", floor=Severity.SEV1, rules=["outage-keywords"]
    ),
    PreCase(
        "enterprise tier",
        "Question about invoices",
        tier=CustomerTier.ENTERPRISE,
        floor=Severity.SEV3,
        rules=["enterprise-tier"],
        tags=["enterprise"],
    ),
    PreCase(
        "password reset",
        "Password reset",
        cap=Severity.SEV4,
        rules=["noise-patterns"],
        tags=["noise"],
    ),
    PreCase(
        "how do i",
        "How do I export CSV?",
        cap=Severity.SEV4,
        rules=["noise-patterns"],
        tags=["noise"],
    ),
    PreCase(
        "how to",
        "x",
        "how to add a user",
        cap=Severity.SEV4,
        rules=["noise-patterns"],
        tags=["noise"],
    ),
    PreCase(
        "feature request",
        "Feature request: dark mode",
        cap=Severity.SEV4,
        rules=["noise-patterns"],
        tags=["noise"],
    ),
    PreCase("download is not down", "Download link broken"),
    PreCase("downtime is not down", "Planned downtime question"),
    PreCase("nothing fires", "Billing address change"),
]


@pytest.mark.parametrize("case", PRE_CASES, ids=lambda c: c.name)
def test_default_pre_rules(engine: RuleEngine, case: PreCase) -> None:
    out = engine.pre(make_ticket(case.subject, case.body, case.tier))
    assert out.severity_floor == case.floor
    assert out.severity_cap == case.cap
    assert out.force_severity is None
    assert out.applied_rules == case.rules
    assert out.tags == case.tags
    assert out.require_human == []


def test_most_severe_floor_wins(engine: RuleEngine) -> None:
    out = engine.pre(make_ticket("Site is down", tier=CustomerTier.ENTERPRISE))
    assert out.severity_floor == Severity.SEV1
    assert out.applied_rules == ["outage-keywords", "enterprise-tier"]


# --- Default post rules --------------------------------------------------------


@dataclass
class PostCase:
    name: str
    subject: str
    tier: CustomerTier = CustomerTier.PRO
    severity: Severity = Severity.SEV3
    rule: str | None = None
    reason_contains: str | None = None
    tags: list[str] = field(default_factory=list)


POST_CASES = [
    PostCase(
        "enterprise sev1",
        "Checkout broken",
        tier=CustomerTier.ENTERPRISE,
        severity=Severity.SEV1,
        rule="enterprise-sev1-confirm",
        reason_contains="Enterprise SEV1",
    ),
    PostCase(
        "enterprise sev2 no",
        "Checkout broken",
        tier=CustomerTier.ENTERPRISE,
        severity=Severity.SEV2,
    ),
    PostCase("pro sev1 no", "Checkout broken", severity=Severity.SEV1),
    PostCase("breach", "Possible breach", rule="security-keywords", tags=["security"]),
    PostCase("leaked", "Keys leaked on GitHub", rule="security-keywords", tags=["security"]),
    PostCase(
        "unauthorized", "Unauthorized access to admin", rule="security-keywords", tags=["security"]
    ),
    PostCase("vulnerability", "XSS vulnerability", rule="security-keywords", tags=["security"]),
    PostCase("deleted data", "Your job deleted data", rule="data-loss-legal"),
    PostCase("data loss", "Data loss after migration", rule="data-loss-legal"),
    PostCase("gdpr", "GDPR request", rule="data-loss-legal"),
    PostCase("lawyer", "Our lawyer will contact you", rule="data-loss-legal"),
    PostCase("lawsuit", "Considering a lawsuit", rule="data-loss-legal"),
]


@pytest.mark.parametrize("case", POST_CASES, ids=lambda c: c.name)
def test_default_post_rules(engine: RuleEngine, case: PostCase) -> None:
    ticket = make_ticket(case.subject, tier=case.tier)
    pre = engine.pre(ticket)
    out = engine.post(ticket, make_result(case.severity), pre)
    post_only = [r for r in out.applied_rules if r not in pre.applied_rules]
    if case.rule is None:
        assert post_only == []
        assert out.require_human == []
        return
    assert post_only == [case.rule]
    assert len(out.require_human) == 1
    hit = out.require_human[0]
    assert hit.trigger == HitlTrigger.RULE
    assert hit.reason
    if case.reason_contains:
        assert case.reason_contains in hit.reason
    for tag in case.tags:
        assert tag in out.tags


def test_post_carries_pre_outcome(engine: RuleEngine) -> None:
    ticket = make_ticket("Site is down, possible breach", tier=CustomerTier.ENTERPRISE)
    pre = engine.pre(ticket)
    out = engine.post(ticket, make_result(Severity.SEV1), pre)
    assert out.severity_floor == Severity.SEV1
    assert out.applied_rules == [
        "outage-keywords",
        "enterprise-tier",
        "enterprise-sev1-confirm",
        "security-keywords",
    ]
    assert out.tags == ["enterprise", "security"]
    assert [h.trigger for h in out.require_human] == [HitlTrigger.RULE, HitlTrigger.RULE]


def test_post_rules_see_severity_after_pre_floor(engine: RuleEngine) -> None:
    """AI says SEV2, the outage floor raises it to SEV1: the enterprise confirm rule
    must still fire, because it guards the final severity, not the raw AI answer."""
    ticket = make_ticket("Site down", "Everything returns 500 errors.", CustomerTier.ENTERPRISE)
    pre = engine.pre(ticket)
    assert pre.severity_floor == Severity.SEV1
    out = engine.post(ticket, make_result(Severity.SEV2), pre)
    assert "enterprise-sev1-confirm" in out.applied_rules
    assert [h.trigger for h in out.require_human] == [HitlTrigger.RULE]


def test_post_rules_see_severity_after_pre_cap(tmp_path: Path) -> None:
    """A pre cap lowers SEV1 to SEV4, so a post rule matching SEV1 must not fire."""
    engine = RuleEngine.from_yaml(
        write(
            tmp_path,
            """
rules:
  - id: noise
    stage: pre
    description: cap
    when: {keywords_any: [how do i]}
    then: {severity_cap: sev4}
  - id: sev1-confirm
    stage: post
    description: confirm sev1
    when: {severity: sev1}
    then: {require_human: confirm}
""",
        )
    )
    ticket = make_ticket("How do I export?")
    out = engine.post(ticket, make_result(Severity.SEV1), engine.pre(ticket))
    assert "sev1-confirm" not in out.applied_rules
    assert out.require_human == []


# --- apply() -------------------------------------------------------------------


def test_floor_beats_noise_cap(engine: RuleEngine) -> None:
    ticket = make_ticket("Site is down", "How do I fix this?")
    pre = engine.pre(ticket)
    assert pre.severity_floor == Severity.SEV1
    assert pre.severity_cap == Severity.SEV4
    result = make_result(Severity.SEV4)
    final = engine.apply(result, pre, engine.post(ticket, result, pre))
    assert final.severity == Severity.SEV1
    assert FLOOR_OVER_CAP in final.applied_rules


@pytest.mark.parametrize(
    ("ai", "floor", "cap", "force", "expected"),
    [
        (Severity.SEV4, Severity.SEV1, None, None, Severity.SEV1),
        (Severity.SEV1, Severity.SEV3, None, None, Severity.SEV1),
        (Severity.SEV1, None, Severity.SEV4, None, Severity.SEV4),
        (Severity.SEV4, None, Severity.SEV2, None, Severity.SEV4),
        (Severity.SEV1, Severity.SEV3, Severity.SEV4, None, Severity.SEV3),
        (Severity.SEV4, Severity.SEV1, Severity.SEV4, Severity.SEV2, Severity.SEV2),
        (Severity.SEV3, None, None, None, Severity.SEV3),
    ],
)
def test_apply_clamps(
    ai: Severity,
    floor: Severity | None,
    cap: Severity | None,
    force: Severity | None,
    expected: Severity,
) -> None:
    engine = RuleEngine([])
    pre = RuleOutcome(
        severity_floor=floor, severity_cap=cap, force_severity=force, applied_rules=["p"]
    )
    result = make_result(ai, applied_rules=["earlier"])
    final = engine.apply(result, pre, RuleOutcome(applied_rules=["p", "q"]))
    assert final.severity == expected
    assert final.applied_rules[:3] == ["earlier", "p", "q"]
    assert result.severity == ai  # input untouched
    assert result.applied_rules == ["earlier"]


def test_apply_merges_floor_from_post() -> None:
    engine = RuleEngine([])
    final = engine.apply(
        make_result(Severity.SEV4),
        RuleOutcome(severity_floor=Severity.SEV3),
        RuleOutcome(severity_floor=Severity.SEV2),
    )
    assert final.severity == Severity.SEV2


# --- Custom YAML ---------------------------------------------------------------


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "rules.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_force_severity_and_category_condition(tmp_path: Path) -> None:
    engine = RuleEngine.from_yaml(
        write(
            tmp_path,
            """
rules:
  - id: billing-force
    stage: post
    description: billing is never above sev3
    when: {category: billing, severity: [sev1, sev2]}
    then: {force_severity: sev3, tag: billing}
""",
        )
    )
    ticket = make_ticket()
    pre = engine.pre(ticket)
    out = engine.post(ticket, make_result(Severity.SEV1, Category.BILLING), pre)
    assert out.force_severity == Severity.SEV3
    assert out.tags == ["billing"]
    final = engine.apply(make_result(Severity.SEV1, Category.BILLING), pre, out)
    assert final.severity == Severity.SEV3
    miss = engine.post(ticket, make_result(Severity.SEV1, Category.BUG), pre)
    assert miss.applied_rules == []


def test_require_human_dedupes_same_reason() -> None:
    out = RuleOutcome(require_human=[TriggerHit(trigger=HitlTrigger.RULE, reason="x")]).merge(
        RuleOutcome(require_human=[TriggerHit(trigger=HitlTrigger.RULE, reason="x")])
    )
    assert len(out.require_human) == 1


BAD_YAML = [
    (
        "bad severity",
        """
rules:
  - id: bad-sev
    stage: pre
    description: d
    when: {keywords_any: [x]}
    then: {severity_floor: sev9}
""",
        "bad-sev",
    ),
    (
        "missing then",
        """
rules:
  - id: no-then
    stage: pre
    description: d
    when: {keywords_any: [x]}
""",
        "no-then",
    ),
    (
        "unknown key",
        """
rules:
  - id: extra-key
    stage: pre
    description: d
    when: {keywords_any: [x], mood: angry}
    then: {tag: t}
""",
        "extra-key",
    ),
    (
        "severity condition in pre",
        """
rules:
  - id: pre-sev
    stage: pre
    description: d
    when: {severity: sev1}
    then: {tag: t}
""",
        "pre-sev",
    ),
    (
        "empty then",
        """
rules:
  - id: empty-then
    stage: pre
    description: d
    when: {keywords_any: [x]}
    then: {}
""",
        "empty-then",
    ),
    (
        "no id uses index",
        """
rules:
  - id: ok
    stage: pre
    description: d
    when: {keywords_any: [x]}
    then: {tag: t}
  - stage: pre
    description: d
    when: {keywords_any: [x]}
    then: {tag: t}
""",
        "#1",
    ),
    (
        "duplicate id",
        """
rules:
  - id: dup
    stage: pre
    description: d
    when: {keywords_any: [x]}
    then: {tag: t}
  - id: dup
    stage: pre
    description: d
    when: {keywords_any: [y]}
    then: {tag: t}
""",
        "dup",
    ),
    ("not yaml", "rules: [unclosed", "rules.yaml"),
    ("no rules list", "something: else", "rules"),
]


@pytest.mark.parametrize(("name", "text", "needle"), BAD_YAML, ids=[b[0] for b in BAD_YAML])
def test_invalid_yaml_raises(tmp_path: Path, name: str, text: str, needle: str) -> None:
    with pytest.raises(RuleConfigError, match=needle):
        RuleEngine.from_yaml(write(tmp_path, text))


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(RuleConfigError, match=r"nope\.yaml"):
        RuleEngine.from_yaml(tmp_path / "nope.yaml")
