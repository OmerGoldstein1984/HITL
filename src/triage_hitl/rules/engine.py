"""Deterministic guardrails from rules.yaml: floors, caps, forced severity, and mandatory review."""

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


class RuleConfigError(ValueError):
    """The rules file is unreadable, not YAML, or fails schema validation."""


class RuleStage(StrEnum):
    PRE = "pre"
    POST = "post"


def _most_severe(a: Severity | None, b: Severity | None) -> Severity | None:
    if a is None or b is None:
        return a or b
    return a if a.rank <= b.rank else b


def _union(a: list[str], b: list[str]) -> list[str]:
    return list(dict.fromkeys([*a, *b]))


class RuleOutcome(BaseModel):
    """Combined effect of matched rules: severity floor/cap/force, review reasons, tags."""

    severity_floor: Severity | None = None
    severity_cap: Severity | None = None
    force_severity: Severity | None = None
    require_human: list[TriggerHit] = []
    applied_rules: list[str] = []
    tags: list[str] = []

    def merge(self, other: RuleOutcome) -> RuleOutcome:
        """Combine two outcomes."""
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


def _as_list(value: Any) -> Any:
    return [value] if isinstance(value, str) else value


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in keyword.split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", re.IGNORECASE)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RuleCondition(_Strict):
    """All given conditions must hold (AND)."""

    keywords_any: list[str] | None = None
    customer_tier: list[CustomerTier] | None = None
    severity: list[Severity] | None = None
    category: list[Category] | None = None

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
    """What a matched rule does (floor, cap, force severity, require a human, tag)."""

    severity_floor: Severity | None = None
    severity_cap: Severity | None = None
    force_severity: Severity | None = None
    require_human: str | None = None
    tag: str | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("'then' needs at least one action")
        return self


class Rule(_Strict):
    """One YAML rule: id, stage (pre/post), when-conditions, then-actions."""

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
    """Evaluates rules in file order."""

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
        """Rules on the raw ticket, before the LLM (e.g. outage keywords => floor SEV1)."""
        return self._run(RuleStage.PRE, ticket, None)

    def post(self, ticket: Ticket, result: TriageResult, pre: RuleOutcome) -> RuleOutcome:
        """Rules that also see the AI result (e.g. enterprise SEV1 => human confirms)."""
        clamped = self.apply(result, pre, RuleOutcome())
        return pre.merge(self._run(RuleStage.POST, ticket, clamped))

    def apply(self, result: TriageResult, pre: RuleOutcome, post: RuleOutcome) -> TriageResult:
        """Clamp the AI severity into the rules' floor/cap; a floor wins over a cap."""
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
