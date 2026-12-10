"""Swarm judges: N LLM judges grade each triage result; agreement stats for the report.

    judges = build_judges(3, settings, mock=False, tracer=get_tracer(settings))
    swarm = await run_swarm(items, labels, judges, concurrency=4)

Each judge sees the ticket and the system's output, never the gold label. It gives
its own severity, whether it accepts the system output, a 1-5 score and a reason.
Judges differ by persona (prompt variant) and temperature. All (ticket, judge) calls
run concurrently under one `asyncio.Semaphore`. Invalid judge output, API errors and
unexpected exceptions are recorded as invalid verdicts; only `NimConfigError` raises.

The gold labels are used afterwards, only to score: Cohen's kappa (unweighted and
quadratic-weighted) of the system, of each judge and of the majority vote against the
labels, plus judge-vs-judge agreement. `judge_disagreements` lists tickets where the
judges split or the majority disagrees with the system (input for the improver).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from functools import cache
from importlib import resources
from string import Template
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast

import openai
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from triage_hitl.agent.client import NimConfigError, make_nim_client
from triage_hitl.evals.agreement import (
    cohen_kappa,
    fleiss_kappa,
    item_agreement,
    majority_vote,
    mean_pairwise,
    pairs_without_none,
    percent_agreement,
    weighted_kappa,
)
from triage_hitl.evals.mock import MockClassifier
from triage_hitl.models import Settings, Severity, Ticket, TriageResult
from triage_hitl.observability import TraceHandle, Tracer, get_logger

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

__all__ = [
    "DEFAULT_JUDGE_CONCURRENCY",
    "JUDGE_PROMPT_VERSION",
    "MOCK_JUDGE_MODEL",
    "PERSONAS",
    "TEMPERATURES",
    "DisagreementReason",
    "Judge",
    "JudgeDisagreement",
    "JudgeItem",
    "JudgeResult",
    "JudgeSpec",
    "JudgeStats",
    "JudgeVerdict",
    "JudgeVote",
    "LlmJudge",
    "MockJudge",
    "SwarmReport",
    "TicketJudgement",
    "build_judges",
    "judge_specs",
    "parse_verdict",
    "render_judge_messages",
    "run_swarm",
    "summarize_swarm",
]

log = get_logger(__name__)

JUDGE_PROMPT_VERSION: Final = "v1"
MOCK_JUDGE_MODEL: Final = "mock-judge"
DEFAULT_JUDGE_CONCURRENCY: Final = 4  # live NIM calls take ~10 s; keep this modest
_USER_MARKER: Final = "<!-- user -->"
_REASON_MAX: Final = 500
_SEVERITIES: Final[tuple[Severity, ...]] = (
    Severity.SEV1,
    Severity.SEV2,
    Severity.SEV3,
    Severity.SEV4,
)

PERSONAS: Final[dict[str, str]] = {
    "oncall_sre": (
        "You are a senior on-call SRE. Missed outages and data loss are the errors you "
        "fear most: an under-called sev1 wakes nobody while customers are down."
    ),
    "support_lead": (
        "You are a support team lead. You weigh how many users are affected, the "
        "customer's tier, and whether a workaround exists."
    ),
    "skeptic": (
        "You are a skeptical reviewer. Customers often exaggerate. You judge the facts "
        "stated in the ticket, not its tone or urgency words, and you distrust both "
        "over- and under-calls."
    ),
}
TEMPERATURES: Final[tuple[float, ...]] = (0.0, 0.3, 0.7)


# --- Models ------------------------------------------------------------------


class JudgeSpec(BaseModel):
    name: str
    persona: str
    model: str
    temperature: float = Field(ge=0.0, le=2.0)


class JudgeItem(BaseModel):
    """What a judge sees: the ticket and the system's result. No gold label."""

    ticket: Ticket
    system: TriageResult


class JudgeVerdict(BaseModel):
    """The JSON a judge must reply with."""

    model_config = ConfigDict(extra="ignore")

    severity: Severity
    agrees_with_system: bool
    score: int = Field(ge=1, le=5)
    reason: str

    @field_validator("severity", mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("reason", mode="before")
    @classmethod
    def _clip(cls, value: Any) -> Any:
        return value.strip()[:_REASON_MAX] if isinstance(value, str) else value


class JudgeResult(BaseModel):
    """One (ticket, judge) call. `verdict` is None when the output was invalid."""

    ticket_id: str
    judge: str
    verdict: JudgeVerdict | None
    error: str | None = None
    latency_ms: int = 0

    @property
    def valid(self) -> bool:
        return self.verdict is not None


class JudgeStats(BaseModel):
    name: str
    persona: str
    model: str
    temperature: float
    valid: int
    invalid: int
    accuracy_vs_labels: float | None
    kappa_vs_labels: float | None
    weighted_kappa_vs_labels: float | None
    agrees_with_system_rate: float | None
    mean_score: float | None


class JudgeVote(BaseModel):
    judge: str
    severity: Severity | None
    agrees_with_system: bool | None
    score: int | None
    reason: str | None
    error: str | None


class TicketJudgement(BaseModel):
    """Per-ticket judge agreement."""

    ticket_id: str
    expected_severity: Severity
    system_severity: Severity
    votes: dict[str, Severity | None]
    majority_severity: Severity | None
    agreement: float | None  # share of agreeing judge pairs (Fleiss' P_i)
    unanimous: bool


DisagreementReason = Literal["judges_split", "majority_disagrees_with_system", "no_majority"]


class JudgeDisagreement(BaseModel):
    ticket_id: str
    subject: str
    reasons: list[DisagreementReason]
    expected_severity: Severity
    system_severity: Severity
    majority_severity: Severity | None
    votes: list[JudgeVote]


class SwarmReport(BaseModel):
    n_judges: int
    prompt_version: str
    concurrency: int
    judges: list[JudgeSpec]
    calls: int
    invalid_calls: int
    invalid_rate: float | None
    duration_s: float
    system_kappa_vs_labels: float | None
    system_weighted_kappa_vs_labels: float | None
    per_judge: list[JudgeStats]
    majority_accuracy_vs_labels: float | None
    majority_kappa_vs_labels: float | None
    majority_weighted_kappa_vs_labels: float | None
    no_majority_tickets: int
    mean_pairwise_judge_kappa: float | None
    mean_pairwise_judge_agreement: float | None
    fleiss_kappa: float | None
    tickets: list[TicketJudgement]
    judge_disagreements: list[JudgeDisagreement]


# --- Prompt ------------------------------------------------------------------


@cache
def _load_prompt(version: str) -> tuple[Template, Template]:
    name = f"judge_{version}.md"
    try:
        text = resources.files("triage_hitl.agent").joinpath("prompts", name).read_text("utf-8")
    except FileNotFoundError as exc:
        raise ValueError(f"unknown judge prompt version {version!r}: no {name}") from exc
    system, sep, user = text.partition(_USER_MARKER)
    if not sep:
        raise ValueError(f"{name} has no {_USER_MARKER} separator")
    return Template(system.strip()), Template(user.strip())


def render_judge_messages(
    item: JudgeItem, persona: str, version: str = JUDGE_PROMPT_VERSION
) -> list[dict[str, str]]:
    """System prompt with the persona slot filled, then the ticket and system output."""
    if persona not in PERSONAS:
        raise ValueError(f"unknown persona {persona!r}")
    system, user = _load_prompt(version)
    ticket, result = item.ticket, item.system
    values = {
        "customer_tier": ticket.customer_tier.value,
        "subject": ticket.subject,
        "body": ticket.body,
        "system_severity": result.severity.value,
        "system_category": result.category.value,
        "system_team": result.team,
        "system_confidence": f"{result.confidence:.2f}",
        "system_summary": result.summary,
        "system_rationale": result.rationale,
    }
    return [
        {"role": "system", "content": system.substitute(persona=PERSONAS[persona])},
        {"role": "user", "content": user.substitute(values)},
    ]


_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def parse_verdict(text: str | None) -> JudgeVerdict:
    """Validate a judge reply (tolerates fences and prose around one JSON object).

    Raises `json.JSONDecodeError` or `ValidationError`.
    """
    raw = (text or "").strip()
    fenced = _FENCE.match(raw)
    if fenced:
        raw = fenced.group(1).strip()
    if not raw.startswith("{"):
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            raw = raw[start : end + 1]
    return JudgeVerdict.model_validate(json.loads(raw))


# --- Judges ------------------------------------------------------------------


class Judge(Protocol):
    @property
    def spec(self) -> JudgeSpec: ...

    async def grade(self, item: JudgeItem) -> JudgeResult: ...


def judge_specs(n: int, model: str) -> list[JudgeSpec]:
    """N judges cycling through personas and temperatures (all combinations differ for N<=9)."""
    if n < 1:
        raise ValueError("need at least one judge")
    personas = list(PERSONAS)
    specs = []
    for i in range(n):
        persona = personas[i % len(personas)]
        temperature = TEMPERATURES[(i + i // len(personas)) % len(TEMPERATURES)]
        specs.append(
            JudgeSpec(
                name=f"j{i + 1}_{persona}", persona=persona, model=model, temperature=temperature
            )
        )
    return specs


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:500]


class LlmJudge:
    """A judge backed by NIM. Each call is a Langfuse generation (no-op tracer: nothing)."""

    def __init__(
        self,
        client: AsyncOpenAI | None,
        settings: Settings,
        spec: JudgeSpec,
        tracer: Tracer | None = None,
    ) -> None:
        if spec.persona not in PERSONAS:
            raise ValueError(f"unknown persona {spec.persona!r}")
        self._client = client
        self._settings = settings
        self._spec = spec
        self._tracer = tracer

    @property
    def spec(self) -> JudgeSpec:
        return self._spec

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = make_nim_client(self._settings)
        return self._client

    async def grade(self, item: JudgeItem) -> JudgeResult:
        """Never raises for model or API failures: they become an invalid result."""
        client = self._get_client()
        spec = self._spec
        messages = render_judge_messages(item, spec.persona)
        trace_cm: AbstractContextManager[TraceHandle | None]
        if self._tracer is not None:
            trace_cm = self._tracer.trace(
                "eval.judge",
                input={"ticket_id": item.ticket.id, "system_severity": item.system.severity},
                metadata={"judge": spec.name, "prompt_version": JUDGE_PROMPT_VERSION},
                tags=["eval", "judge"],
            )
        else:
            trace_cm = nullcontext(None)
        started = time.perf_counter()
        with trace_cm as trace:
            text, error = await self._call(client, messages, trace)
        latency = round((time.perf_counter() - started) * 1000)
        if error is not None:
            return JudgeResult(
                ticket_id=item.ticket.id,
                judge=spec.name,
                verdict=None,
                error=error,
                latency_ms=latency,
            )
        try:
            verdict = parse_verdict(text)
        except (ValidationError, json.JSONDecodeError) as exc:
            log.warning("invalid judge output", extra={"ticket_id": item.ticket.id})
            return JudgeResult(
                ticket_id=item.ticket.id,
                judge=spec.name,
                verdict=None,
                error=f"invalid_output: {_error(exc)}",
                latency_ms=latency,
            )
        return JudgeResult(
            ticket_id=item.ticket.id, judge=spec.name, verdict=verdict, latency_ms=latency
        )

    async def _call(
        self,
        client: AsyncOpenAI,
        messages: list[dict[str, str]],
        trace: TraceHandle | None,
    ) -> tuple[str | None, str | None]:
        """Returns (reply text, error); error is set only for API failures."""
        spec = self._spec
        gen_cm = (
            trace.generation(
                f"judge.{spec.name}",
                model=spec.model,
                input=messages,
                model_parameters={"temperature": spec.temperature},
                metadata={"persona": spec.persona},
            )
            if trace is not None
            else nullcontext(None)
        )
        with gen_cm as gen:
            try:
                completion = await client.chat.completions.create(
                    model=spec.model,
                    messages=cast("list[ChatCompletionMessageParam]", messages),
                    temperature=spec.temperature,
                    response_format={"type": "json_object"},
                )
            except openai.APIError as exc:
                if gen is not None:
                    gen.update(level="ERROR", status_message=_error(exc))
                return None, f"llm_error: {_error(exc)}"
            usage = None
            if completion.usage is not None:
                usage = {
                    "input": completion.usage.prompt_tokens,
                    "output": completion.usage.completion_tokens,
                    "total": completion.usage.total_tokens,
                }
            text = completion.choices[0].message.content if completion.choices else None
            if gen is not None:
                try:
                    parse_verdict(text)
                except (ValidationError, json.JSONDecodeError):
                    gen.update(
                        output=text, usage=usage, level="WARNING", status_message="invalid_output"
                    )
                else:
                    gen.update(output=text, usage=usage)
            return text, None


_SCOPE: Final = re.compile(r"\b(all|every|everyone|nobody|cannot|whole)\b", re.IGNORECASE)
_SOFTENER: Final = re.compile(
    r"\b(workaround|still|question|how|wondering|instead|manually)\b", re.IGNORECASE
)


def _shift(severity: Severity, by: int) -> Severity:
    rank = min(4, max(1, severity.rank + by))
    return _SEVERITIES[rank - 1]


class MockJudge:
    """Deterministic offline judge for `triage eval --mock --swarm N`. No network.

    Starts from the mock keyword classifier's own severity (computed from the ticket,
    not from the system output) and nudges it by persona: the SRE escalates when the
    text speaks of broad scope, the skeptic de-escalates on softeners, the support
    lead deviates on a stable hash of (ticket id, judge name). Like `MockClassifier`,
    it exists to exercise the harness, not to be right.
    """

    def __init__(self, spec: JudgeSpec) -> None:
        self._spec = spec
        self._base = MockClassifier()

    @property
    def spec(self) -> JudgeSpec:
        return self._spec

    async def grade(self, item: JudgeItem) -> JudgeResult:
        ticket, spec = item.ticket, self._spec
        base = (await self._base.classify(ticket)).severity
        text = f"{ticket.subject}\n{ticket.body}"
        severity = base
        if spec.persona == "oncall_sre" and _SCOPE.search(text):
            severity = _shift(base, -1)
        elif spec.persona == "skeptic" and _SOFTENER.search(text):
            severity = _shift(base, +1)
        elif spec.persona == "support_lead":
            digest = hashlib.sha256(f"{ticket.id}:{spec.name}".encode()).digest()
            if digest[0] % 5 == 0:
                severity = _shift(base, -1 if digest[1] % 2 else +1)
        gap = abs(severity.rank - item.system.severity.rank)
        verdict = JudgeVerdict(
            severity=severity,
            agrees_with_system=gap == 0,
            score=max(1, 5 - 2 * gap),
            reason=f"Mock {spec.persona}: ticket reads as {severity.value}.",
        )
        return JudgeResult(ticket_id=ticket.id, judge=spec.name, verdict=verdict)


def build_judges(
    n: int,
    settings: Settings,
    *,
    mock: bool,
    tracer: Tracer | None = None,
    client: AsyncOpenAI | None = None,
) -> list[Judge]:
    """N judges. Live judges share one NIM client (built here unless given)."""
    if mock:
        return [MockJudge(s) for s in judge_specs(n, MOCK_JUDGE_MODEL)]
    shared = client if client is not None else make_nim_client(settings)
    return [LlmJudge(shared, settings, s, tracer) for s in judge_specs(n, settings.nim_model)]


# --- Run and score -----------------------------------------------------------


async def run_swarm(
    items: Sequence[JudgeItem],
    labels: Mapping[str, Severity],
    judges: Sequence[Judge],
    concurrency: int = DEFAULT_JUDGE_CONCURRENCY,
) -> SwarmReport:
    """Every judge grades every item (at most `concurrency` calls in flight), then score.

    `labels` maps ticket id to the gold severity; judges never see it.
    """
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1")
    if not judges:
        raise ValueError("need at least one judge")
    missing = [i.ticket.id for i in items if i.ticket.id not in labels]
    if missing:
        raise ValueError(f"no label for tickets: {missing[:5]}")
    semaphore = asyncio.Semaphore(concurrency)
    started = time.perf_counter()

    async def one(item: JudgeItem, judge: Judge) -> JudgeResult:
        async with semaphore:
            try:
                return await judge.grade(item)
            except NimConfigError:
                raise
            except Exception as exc:
                log.warning(
                    "judge failed",
                    extra={"ticket_id": item.ticket.id, "error_type": type(exc).__name__},
                )
                return JudgeResult(
                    ticket_id=item.ticket.id,
                    judge=judge.spec.name,
                    verdict=None,
                    error=f"judge_error: {_error(exc)}",
                )

    results = await asyncio.gather(*(one(item, j) for item in items for j in judges))
    duration = time.perf_counter() - started
    # gather keeps order: item-major, judge-minor
    grid = [list(results[i * len(judges) : (i + 1) * len(judges)]) for i in range(len(items))]
    return summarize_swarm(
        items, labels, [j.spec for j in judges], grid, concurrency=concurrency, duration_s=duration
    )


def _severity(result: JudgeResult) -> Severity | None:
    return result.verdict.severity if result.verdict is not None else None


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def summarize_swarm(
    items: Sequence[JudgeItem],
    labels: Mapping[str, Severity],
    specs: Sequence[JudgeSpec],
    grid: Sequence[Sequence[JudgeResult]],
    *,
    concurrency: int,
    duration_s: float = 0.0,
) -> SwarmReport:
    """Agreement statistics from a results grid (`grid[item][judge]`)."""
    gold = [labels[i.ticket.id] for i in items]
    gold_opt: list[Severity | None] = list(gold)
    system = [i.system.severity for i in items]
    columns: list[list[Severity | None]] = [
        [_severity(row[j]) for row in grid] for j in range(len(specs))
    ]

    per_judge = []
    for j, spec in enumerate(specs):
        verdicts = [row[j].verdict for row in grid]
        valid = [v for v in verdicts if v is not None]
        x, y = pairs_without_none(columns[j], gold_opt)
        per_judge.append(
            JudgeStats(
                name=spec.name,
                persona=spec.persona,
                model=spec.model,
                temperature=spec.temperature,
                valid=len(valid),
                invalid=len(verdicts) - len(valid),
                accuracy_vs_labels=_round(percent_agreement(x, y)),
                kappa_vs_labels=_round(cohen_kappa(x, y)),
                weighted_kappa_vs_labels=_round(weighted_kappa(x, y, _SEVERITIES)),
                agrees_with_system_rate=_round(
                    sum(v.agrees_with_system for v in valid) / len(valid) if valid else None
                ),
                mean_score=_round(sum(v.score for v in valid) / len(valid) if valid else None),
            )
        )

    tickets: list[TicketJudgement] = []
    disagreements: list[JudgeDisagreement] = []
    majorities: list[Severity | None] = []
    for item, row, label in zip(items, grid, gold, strict=True):
        votes = [_severity(r) for r in row]
        valid_votes = [v for v in votes if v is not None]
        majority = majority_vote(votes)
        majorities.append(majority)
        split = len(set(valid_votes)) > 1
        sys_sev = item.system.severity
        tickets.append(
            TicketJudgement(
                ticket_id=item.ticket.id,
                expected_severity=label,
                system_severity=sys_sev,
                votes={r.judge: v for r, v in zip(row, votes, strict=True)},
                majority_severity=majority,
                agreement=_round(item_agreement(votes)),
                unanimous=bool(valid_votes) and not split,
            )
        )
        reasons: list[DisagreementReason] = []
        if split:
            reasons.append("judges_split")
        if majority is not None and majority != sys_sev:
            reasons.append("majority_disagrees_with_system")
        if majority is None and valid_votes:
            reasons.append("no_majority")
        if reasons:
            disagreements.append(
                JudgeDisagreement(
                    ticket_id=item.ticket.id,
                    subject=item.ticket.subject,
                    reasons=reasons,
                    expected_severity=label,
                    system_severity=sys_sev,
                    majority_severity=majority,
                    votes=[
                        JudgeVote(
                            judge=r.judge,
                            severity=r.verdict.severity if r.verdict else None,
                            agrees_with_system=r.verdict.agrees_with_system if r.verdict else None,
                            score=r.verdict.score if r.verdict else None,
                            reason=r.verdict.reason if r.verdict else None,
                            error=r.error,
                        )
                        for r in row
                    ],
                )
            )

    mx, my = pairs_without_none(majorities, gold_opt)
    calls = sum(len(row) for row in grid)
    invalid = sum(1 for row in grid for r in row if not r.valid)
    return SwarmReport(
        n_judges=len(specs),
        prompt_version=JUDGE_PROMPT_VERSION,
        concurrency=concurrency,
        judges=list(specs),
        calls=calls,
        invalid_calls=invalid,
        invalid_rate=_round(invalid / calls if calls else None),
        duration_s=round(duration_s, 3),
        system_kappa_vs_labels=_round(cohen_kappa(system, gold)),
        system_weighted_kappa_vs_labels=_round(weighted_kappa(system, gold, _SEVERITIES)),
        per_judge=per_judge,
        majority_accuracy_vs_labels=_round(percent_agreement(mx, my)),
        majority_kappa_vs_labels=_round(cohen_kappa(mx, my)),
        majority_weighted_kappa_vs_labels=_round(weighted_kappa(mx, my, _SEVERITIES)),
        no_majority_tickets=sum(m is None for m in majorities),
        mean_pairwise_judge_kappa=_round(mean_pairwise(columns, "kappa")),
        mean_pairwise_judge_agreement=_round(mean_pairwise(columns, "agreement")),
        fleiss_kappa=_round(fleiss_kappa([list(v) for v in zip(*columns, strict=True)]))
        if columns and items
        else None,
        tickets=tickets,
        judge_disagreements=disagreements,
    )
