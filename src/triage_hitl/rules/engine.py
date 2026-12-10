"""Deterministic YAML rule engine.

Pipeline use (T6):

    pre = engine.pre(ticket)                 # before the LLM
    result = agent.triage(ticket, ...)       # AI output
    post = engine.post(ticket, result, pre)  # cumulative: pre + post rules
    final = engine.apply(result, pre, post)  # severity clamped, applied_rules merged

`post.require_human` feeds the HITL gate's RULE trigger, and `post.severity_floor`
feeds its DISAGREEMENT trigger (floor vs AI severity gap, computed by the gate).

Severity clamping order in `apply`: force > floor > cap. A floor more severe than a cap
wins, and `FLOOR_OVER_CAP` is added to `applied_rules` so the conflict is visible.
"""

from __future__ import annotations

import re
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
from typing import Any, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from triage_hitl.models import (
    Category,
    CustomerTier,
    HitlTrigger,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)

__all__ = [
    "FLOOR_OVER_CAP",
    "Rule",
    "RuleAction",
    "RuleCondition",
    "RuleConfigError",
    "RuleEngine",
    "RuleOutcome",
    "RuleStage",
]

FLOOR_OVER_CAP = "conflict:floor_over_cap"
"""Marker added to `applied_rules` when a severity floor overrides a conflicting cap."""


class RuleConfigError(ValueError):
    """The rules file is unreadable, not YAML, or fails schema validation."""


class RuleStage(StrEnum):
    PRE = "pre"  # sees the ticket only
    POST = "post"  # sees the ticket and the AI result


# --- Outcome -----------------------------------------------------------------


def _most_severe(a: Severity | None, b: Severity | None) -> Severity | None:
    if a is None or b is None:
        return a or b
    return a if a.rank <= b.rank else b


def _union(a: list[str], b: list[str]) -> list[str]:
    return list(dict.fromkeys([*a, *b]))


class RuleOutcome(BaseModel):
    """What the rules decided. Severity fields: when several rules set one, the most
    severe value wins (for caps that is the least restrictive, the safe choice)."""

    severity_floor: Severity | None = None
    severity_cap: Severity | None = None
    force_severity: Severity | None = None
    require_human: list[TriggerHit] = []
    applied_rules: list[str] = []
    tags: list[str] = []

    def merge(self, other: RuleOutcome) -> RuleOutcome:
        """Combine two outcomes. Order-preserving and idempotent (merging twice is safe)."""
        reasons = {h.reason for h in self.require_human}
        return RuleOutcome(
            severity_floor=_most_severe(self.severity_floor, other.severity_floor),
            severity_cap=_most_severe(self.severity_cap, other.severity_cap),
            force_severity=_most_severe(self.force_severity, other.force_severity),
            require_human=[
                *self.require_human,
                *(h for h in other.require_human if h.reason not in reasons),
            ],
            applied_rules=_union(self.applied_rules, other.applied_rules),
            tags=_union(self.tags, other.tags),
        )


# --- Rule schema -------------------------------------------------------------


def _as_list(value: Any) -> Any:
    """Let YAML give a single value or a list for list-typed conditions."""
    return [value] if isinstance(value, str) else value


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in keyword.split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", re.IGNORECASE)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RuleCondition(_Strict):
    """All given conditions must hold (AND). Each list condition matches any item (OR)."""

    keywords_any: list[str] | None = None  # case-insensitive, word-boundary, subject + body
    customer_tier: list[CustomerTier] | None = None
    severity: list[Severity] | None = None  # severity after pre clamps, post stage only
    category: list[Category] | None = None  # AI category, post stage only

    _patterns: list[re.Pattern[str]] = PrivateAttr(default_factory=list)

    @field_validator("keywords_any", "customer_tier", "severity", "category", mode="before")
    @classmethod
    def _wrap_scalar(cls, value: Any) -> Any:
        return _as_list(value)

    @field_validator("keywords_any")
    @classmethod
    def _non_blank(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (not value or any(not k.strip() for k in value)):
            raise ValueError("keywords_any must be a non-empty list of non-blank strings")
        return value

    @model_validator(mode="after")
    def _compile(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("'when' needs at least one condition")
        self._patterns = [_keyword_pattern(k) for k in self.keywords_any or []]
        return self

    def matches(self, ticket: Ticket, result: TriageResult | None) -> bool:
        if self._patterns:
            text = f"{ticket.subject}\n{ticket.body}".replace("\u2019", "'")
            if not any(p.search(text) for p in self._patterns):
                return False
        if self.customer_tier is not None and ticket.customer_tier not in self.customer_tier:
            return False
        if self.severity is not None and (result is None or result.severity not in self.severity):
            return False
        return self.category is None or (result is not None and result.category in self.category)


class RuleAction(_Strict):
    severity_floor: Severity | None = None
    severity_cap: Severity | None = None
    force_severity: Severity | None = None
    require_human: str | None = None  # reason shown to the reviewer
    tag: str | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("'then' needs at least one action")
        return self


class Rule(_Strict):
    id: str
    stage: RuleStage
    description: str
    when: RuleCondition
    then: RuleAction

    @model_validator(mode="after")
    def _stage_fields(self) -> Self:
        if self.stage is RuleStage.PRE and (
            self.when.severity is not None or self.when.category is not None
        ):
            raise ValueError("pre rules cannot use 'severity' or 'category' (AI output)")
        return self

    def outcome(self) -> RuleOutcome:
        act = self.then
        return RuleOutcome(
            severity_floor=act.severity_floor,
            severity_cap=act.severity_cap,
            force_severity=act.force_severity,
            require_human=(
                [TriggerHit(trigger=HitlTrigger.RULE, reason=act.require_human)]
                if act.require_human
                else []
            ),
            applied_rules=[self.id],
            tags=[act.tag] if act.tag else [],
        )


# --- Engine ------------------------------------------------------------------


def _parse(text: str, source: str) -> list[Rule]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RuleConfigError(f"{source}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise RuleConfigError(f"{source}: expected a top-level 'rules' list")

    rules: list[Rule] = []
    seen: set[str] = set()
    for index, raw in enumerate(data["rules"]):
        label = (
            f"rule '{raw['id']}'"
            if isinstance(raw, dict) and isinstance(raw.get("id"), str)
            else f"rule #{index}"
        )
        try:
            rule = Rule.model_validate(raw)
        except ValidationError as exc:
            raise RuleConfigError(f"{source}: {label} is invalid:\n{exc}") from exc
        if rule.id in seen:
            raise RuleConfigError(f"{source}: duplicate rule id '{rule.id}'")
        seen.add(rule.id)
        rules.append(rule)
    return rules


class RuleEngine:
    """Evaluates rules in file order. Pure: no I/O after loading."""

    def __init__(self, rules: list[Rule]) -> None:
        self._rules = list(rules)

    @property
    def rules(self) -> list[Rule]:
        return list(self._rules)

    @classmethod
    def from_yaml(cls, path: str | Path) -> RuleEngine:
        path = Path(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuleConfigError(f"{path}: cannot read rules file: {exc}") from exc
        return cls(_parse(text, str(path)))

    @classmethod
    def default(cls) -> RuleEngine:
        """The packaged `rules.yaml`."""
        text = files("triage_hitl.rules").joinpath("rules.yaml").read_text(encoding="utf-8")
        return cls(_parse(text, "triage_hitl/rules/rules.yaml"))

    def _run(self, stage: RuleStage, ticket: Ticket, result: TriageResult | None) -> RuleOutcome:
        outcome = RuleOutcome()
        for rule in self._rules:
            if rule.stage is stage and rule.when.matches(ticket, result):
                outcome = outcome.merge(rule.outcome())
        return outcome

    def pre(self, ticket: Ticket) -> RuleOutcome:
        """Rules that see only the ticket (before the LLM)."""
        return self._run(RuleStage.PRE, ticket, None)

    def post(self, ticket: Ticket, result: TriageResult, pre: RuleOutcome) -> RuleOutcome:
        """Rules that see the AI result. Returns the cumulative outcome: `pre` merged
        with every post rule that fired.

        Post rules match on the severity after pre rules clamp it, not the raw AI
        answer: AI SEV2 raised to SEV1 by a pre floor must still hit a rule that
        guards SEV1 (e.g. `enterprise-sev1-confirm`, which blocks paging).
        """
        clamped = self.apply(result, pre, RuleOutcome())
        return pre.merge(self._run(RuleStage.POST, ticket, clamped))

    def apply(self, result: TriageResult, pre: RuleOutcome, post: RuleOutcome) -> TriageResult:
        """Return a copy of `result` with severity clamped and `applied_rules` merged.

        Order: force wins outright; otherwise the cap lowers severity, then the floor
        raises it, so a floor beats a conflicting cap (recorded as `FLOOR_OVER_CAP`).
        """
        rules = pre.merge(post)
        applied = _union(result.applied_rules, rules.applied_rules)
        floor, cap = rules.severity_floor, rules.severity_cap

        if rules.force_severity is not None:
            severity = rules.force_severity
        else:
            severity = result.severity
            if cap is not None and severity.rank < cap.rank:
                severity = cap
            if floor is not None and severity.rank > floor.rank:
                severity = floor
            if floor is not None and cap is not None and floor.rank < cap.rank:
                applied = _union(applied, [FLOOR_OVER_CAP])

        return result.model_copy(update={"severity": severity, "applied_rules": applied})
