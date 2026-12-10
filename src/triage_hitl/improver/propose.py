"""Proposals: ask the LLM for prompt edits and rule patches, then measure each one.

    proposer = LlmProposer(None, settings, tracer)      # or MockProposer()
    eval_fn = make_eval_fn(records, settings, mock=False)
    records = await generate_proposals(
        summary, proposer=proposer, eval_fn=eval_fn,
        rules_path=rules_path, prompts_dir=prompts_dir, prompt_version="v1",
    )

Two proposal kinds:

- `prompt_edit`: the full text of a new prompt version file (`triage_v2.md`, ...).
- `rule_change`: one add / modify / remove patch for `rules.yaml`.

Every reply item is parsed on its own; an unparseable reply or item becomes a
`rejected` record with the parse error, never an exception. Rule patches are loaded
through `RuleEngine` before they are evaluated. Each valid proposal is evaluated alone
against the baseline (current rules and prompt) on the labeled dataset, and is
`accepted` only if it raises the target metric and does not lower SEV1 recall.

Nothing here writes a source file: candidates are evaluated in memory. Writing is
`commands.improve(..., apply=<id>)`, after a human picked the proposal.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from importlib import resources
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast

import openai
import yaml
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from triage_hitl.agent.client import make_nim_client
from triage_hitl.agent.triage import TriageAgent, parse_prompt
from triage_hitl.evals.metrics import EvalMetrics
from triage_hitl.evals.runner import build_eval_pipeline, run_eval
from triage_hitl.improver.analyze import FailureSummary, format_metrics, format_summary, headline
from triage_hitl.models import EvalRecord, Settings, utcnow
from triage_hitl.observability import TraceHandle, Tracer, get_logger
from triage_hitl.rules.engine import Rule, RuleConfigError, RuleEngine

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

__all__ = [
    "IMPROVER_PROMPT_VERSION",
    "TARGET_METRICS",
    "Candidate",
    "EvalFn",
    "LlmProposer",
    "MockProposer",
    "PatchError",
    "PromptCandidate",
    "ProposalRecord",
    "ProposeRequest",
    "Proposer",
    "ProposerError",
    "RulePatch",
    "apply_rule_patch",
    "decide",
    "generate_proposals",
    "make_eval_fn",
    "parse_reply",
    "render_improver_messages",
    "rules_engine_from_text",
    "unified_diff",
    "validate_prompt",
]

log = get_logger(__name__)

IMPROVER_PROMPT_VERSION: Final = "v1"
DEFAULT_TARGET: Final = "severity_accuracy"
GUARD_METRIC: Final = "sev1_recall"
DEFAULT_MAX_PROPOSALS: Final = 5
_EPS: Final = 1e-9
_USER_MARKER: Final = "<!-- user -->"
_TEMPERATURE: Final = 0.0

# Higher is better for all of these; `hitl_rate` is not a valid target.
TARGET_METRICS: Final[tuple[str, ...]] = (
    "severity_accuracy",
    "category_accuracy",
    "team_accuracy",
    "sev1_recall",
    "sev4_precision",
)

# Placeholders a triage prompt's user part may use (see `agent.triage.render_messages`).
PROMPT_PLACEHOLDERS: Final[tuple[str, ...]] = (
    "customer_tier",
    "source",
    "rule_tags",
    "severity_floor",
    "severity_cap",
    "similar_tickets",
    "subject",
    "body",
)
_VERSION_RE: Final = re.compile(r"^v[0-9]+$")


class PatchError(ValueError):
    """A rule patch or prompt candidate is invalid."""


class ProposerError(RuntimeError):
    """The proposer could not produce a reply (API failure)."""


# --- Reply schema ------------------------------------------------------------


class RulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["add", "modify", "remove"]
    rule_id: str = Field(min_length=1)
    rule: dict[str, Any] | None = None


class _RuleItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["rule_change"]
    rationale: str = Field(min_length=1)
    addresses: list[str] = []
    rule_patch: RulePatch


class _PromptItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["prompt_edit"]
    rationale: str = Field(min_length=1)
    addresses: list[str] = []
    prompt_version: str
    prompt_content: str = Field(min_length=1)


@dataclass(frozen=True)
class _Invalid:
    error: str
    raw: str


_Item = _RuleItem | _PromptItem | _Invalid

_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def _error(exc: BaseException) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'root'}: {e['msg']}"
            for e in exc.errors(include_url=False)
        )[:500]
    return f"{type(exc).__name__}: {exc}"[:500]


def parse_reply(text: str | None) -> list[_Item]:
    """Parse the model reply. Never raises: bad parts become `_Invalid` items."""
    raw = (text or "").strip()
    fenced = _FENCE.match(raw)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return [_Invalid(f"reply is not JSON: {exc}", raw[:2000])]
    if not isinstance(data, dict) or not isinstance(data.get("proposals"), list):
        return [_Invalid("reply has no 'proposals' list", raw[:2000])]
    items: list[_Item] = []
    for entry in data["proposals"]:
        dumped = json.dumps(entry, ensure_ascii=False)[:2000]
        kind = entry.get("kind") if isinstance(entry, dict) else None
        model: type[_RuleItem] | type[_PromptItem] | None = None
        if kind == "rule_change":
            model = _RuleItem
        elif kind == "prompt_edit":
            model = _PromptItem
        if model is None:
            items.append(_Invalid(f"unknown proposal kind {kind!r}", dumped))
            continue
        try:
            items.append(model.model_validate(entry))
        except ValidationError as exc:
            items.append(_Invalid(f"invalid {kind} proposal: {_error(exc)}", dumped))
    if not items:
        return [_Invalid("reply has an empty 'proposals' list", raw[:2000])]
    return items


# --- Rule patches ------------------------------------------------------------


def rules_engine_from_text(text: str, source: str = "candidate rules.yaml") -> RuleEngine:
    """Load rules from text through `RuleEngine` (the same validation as the real file)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "rules.yaml"
        path.write_text(text, encoding="utf-8")
        try:
            return RuleEngine.from_yaml(path)
        except RuleConfigError as exc:
            raise RuleConfigError(str(exc).replace(str(path), source)) from exc


_ITEM_RE: Final = re.compile(r"^(?P<indent>\s*)- id:\s*['\"]?(?P<id>[^'\"\s#]+)")


class _IndentDumper(yaml.SafeDumper):
    """Indent block sequences under their key, like the hand-written rules.yaml."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        super().increase_indent(flow, False)


_SCALAR_OK: Final = ("customer_tier", "severity", "category")


def _dump_rule(rule: Rule, indent: str) -> list[str]:
    data = rule.model_dump(mode="json", exclude_none=True)
    when = data["when"]
    for key in _SCALAR_OK:  # the engine accepts a scalar for these; keep one-item lists short
        if isinstance(when.get(key), list) and len(when[key]) == 1:
            when[key] = when[key][0]
    text = yaml.dump(
        data,
        Dumper=_IndentDumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=100,
    )
    lines = text.splitlines()
    return [f"{indent}- {lines[0]}\n", *(f"{indent}  {line}\n" for line in lines[1:])]


def _blocks(lines: list[str]) -> dict[str, tuple[int, int, str]]:
    """Rule id -> (first line, end line exclusive, indent), trailing blanks/comments cut."""
    starts = []
    for i, line in enumerate(lines):
        m = _ITEM_RE.match(line)
        if m:
            starts.append((i, m.group("id"), m.group("indent")))
    out: dict[str, tuple[int, int, str]] = {}
    for n, (start, rule_id, indent) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        while end > start + 1 and (
            not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
        ):
            end -= 1
        out[rule_id] = (start, end, indent)
    return out


def apply_rule_patch(rules_text: str, patch: RulePatch) -> str:
    """Return the patched `rules.yaml` text, keeping comments and layout where possible.

    Raises `PatchError` if the patch does not fit the file, or the result fails
    `RuleEngine` validation.
    """
    try:
        current = rules_engine_from_text(rules_text, "current rules.yaml")
    except RuleConfigError as exc:
        raise PatchError(f"current rules are invalid: {exc}") from exc
    ids = [r.id for r in current.rules]

    new_rule: Rule | None = None
    if patch.op in {"add", "modify"}:
        if patch.rule is None:
            raise PatchError(f"{patch.op} needs a 'rule' object")
        data = dict(patch.rule)
        data.setdefault("id", patch.rule_id)
        if data["id"] != patch.rule_id:
            raise PatchError(f"rule id {data['id']!r} does not match rule_id {patch.rule_id!r}")
        try:
            new_rule = Rule.model_validate(data)
        except ValidationError as exc:
            raise PatchError(f"invalid rule: {_error(exc)}") from exc
    if patch.op == "add" and patch.rule_id in ids:
        raise PatchError(f"rule {patch.rule_id!r} already exists")
    if patch.op in {"modify", "remove"} and patch.rule_id not in ids:
        raise PatchError(f"rule {patch.rule_id!r} does not exist")

    lines = rules_text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    blocks = _blocks(lines)
    if sorted(blocks) != sorted(ids):  # unusual layout: re-dump the whole file
        rules = [r for r in current.rules if r.id != patch.rule_id or patch.op == "modify"]
        out_rules = [new_rule if r.id == patch.rule_id and new_rule else r for r in rules]
        if patch.op == "add" and new_rule is not None:
            out_rules.append(new_rule)
        body = [line for r in out_rules for line in _dump_rule(r, "  ")]
        new_text = "rules:\n" + "".join(body)
    elif patch.op == "add":
        assert new_rule is not None
        indent = next(iter(blocks.values()))[2] if blocks else "  "
        new_text = "".join([*lines, "\n", *_dump_rule(new_rule, indent)])
    else:
        start, end, indent = blocks[patch.rule_id]
        if patch.op == "modify":
            assert new_rule is not None
            lines[start:end] = _dump_rule(new_rule, indent)
        else:
            if end < len(lines) and not lines[end].strip():
                end += 1  # drop the blank line after the removed rule too
            del lines[start:end]
        new_text = "".join(lines)

    try:
        rules_engine_from_text(new_text, "patched rules.yaml")
    except RuleConfigError as exc:
        raise PatchError(f"patched rules are invalid: {exc}") from exc
    return new_text


# --- Prompt candidates -------------------------------------------------------


@dataclass(frozen=True)
class PromptCandidate:
    version: str
    content: str


def validate_prompt(version: str, content: str, prompts_dir: Path, current: str) -> None:
    """Raise `PatchError` unless `content` is a usable new triage prompt version."""
    if not _VERSION_RE.match(version):
        raise PatchError(f"prompt_version must look like v2, got {version!r}")
    if version == current or (prompts_dir / f"triage_{version}.md").exists():
        raise PatchError(f"prompt version {version!r} already exists")
    try:
        system, user = parse_prompt(content, f"triage_{version}.md")
        system.substitute()
        user.substitute(dict.fromkeys(PROMPT_PLACEHOLDERS, "x"))
    except (ValueError, KeyError) as exc:
        raise PatchError(f"prompt does not render: {_error(exc)}") from exc
    missing = {"subject", "body"} - set(user.get_identifiers())
    if missing:
        raise PatchError(f"prompt user part lacks placeholders: {', '.join(sorted(missing))}")


# --- Evaluation --------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """What to evaluate: the full rules text, and optionally a prompt version."""

    rules_text: str
    prompt: PromptCandidate | None = None


EvalFn = Callable[[Candidate], Awaitable[EvalMetrics]]


def make_eval_fn(
    records: Sequence[EvalRecord],
    settings: Settings,
    *,
    mock: bool,
    concurrency: int = 4,
) -> EvalFn:
    """Evaluate a candidate with `evals.runner` (no DB writes, nothing queued).

    With `mock=True` the keyword `MockClassifier` is used: it ignores the prompt, so
    prompt candidates measure the same as the baseline.
    """

    async def evaluate(candidate: Candidate) -> EvalMetrics:
        pipeline = build_eval_pipeline(settings, mock=mock)
        pipeline.rules = rules_engine_from_text(candidate.rules_text)
        if candidate.prompt is not None and not mock:
            prompt = candidate.prompt
            pipeline.agent = TriageAgent(
                None,
                settings.model_copy(update={"prompt_version": prompt.version}),
                pipeline.tracer,
                prompt=parse_prompt(prompt.content, f"triage_{prompt.version}.md"),
            )
        report = await run_eval(records, pipeline, concurrency, mock=mock)
        return report.metrics

    return evaluate


def decide(
    before: dict[str, float | None],
    after: dict[str, float | None],
    target: str = DEFAULT_TARGET,
) -> tuple[Literal["accepted", "rejected"], str]:
    """Accept only if `target` rises and SEV1 recall does not fall."""
    b_guard, a_guard = before.get(GUARD_METRIC), after.get(GUARD_METRIC)
    if b_guard is not None and (a_guard is None or a_guard < b_guard - _EPS):
        shown = "n/a" if a_guard is None else f"{a_guard:.3f}"
        return "rejected", f"lowers {GUARD_METRIC} {b_guard:.3f} -> {shown}"
    b, a = before.get(target), after.get(target)
    if b is None or a is None:
        return "rejected", f"{target} could not be computed"
    if a <= b + _EPS:
        return "rejected", f"does not improve {target} ({b:.3f} -> {a:.3f})"
    guard = (
        f"{b_guard:.3f} -> {a_guard:.3f}" if b_guard is not None and a_guard is not None else "n/a"
    )
    return "accepted", f"improves {target} {b:.3f} -> {a:.3f}; {GUARD_METRIC} {guard}"


# --- Records -----------------------------------------------------------------


ProposalKind = Literal["rule_change", "prompt_edit", "invalid"]


class ProposalRecord(BaseModel):
    """One proposal as written to `reports/proposals/<id>.json`."""

    id: str
    kind: ProposalKind
    target: str | None
    status: Literal["accepted", "rejected"]
    reason: str
    rationale: str
    addresses: list[str] = []
    diff: str
    target_metric: str
    before: dict[str, float | None]
    after: dict[str, float | None] | None
    base_sha256: str | None  # hash of the target file the diff is against
    new_content: str | None
    rule_patch: RulePatch | None = None
    prompt_version: str | None = None
    report_run_id: str
    mock: bool
    created_at: datetime
    applied_at: datetime | None = None
    raw: str | None = None  # the offending reply part, for invalid proposals


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def unified_diff(old: str, new: str, old_name: str, new_name: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{old_name}",
            tofile=f"b/{new_name}",
        )
    )


# --- Proposers ---------------------------------------------------------------


@dataclass(frozen=True)
class ProposeRequest:
    summary: FailureSummary
    rules_text: str
    prompt_text: str
    prompt_version: str
    max_proposals: int = DEFAULT_MAX_PROPOSALS


class Proposer(Protocol):
    async def propose(self, request: ProposeRequest) -> str:
        """Return the raw JSON reply text. Raise `ProposerError` on API failure."""
        ...


@cache
def _load_improver_prompt(version: str) -> tuple[Template, Template]:
    name = f"improver_{version}.md"
    text = resources.files("triage_hitl.agent").joinpath("prompts", name).read_text("utf-8")
    system, sep, user = text.partition(_USER_MARKER)
    if not sep:
        raise ValueError(f"{name} has no {_USER_MARKER} separator")
    return Template(system.strip()), Template(user.strip())


def render_improver_messages(request: ProposeRequest) -> list[dict[str, str]]:
    system, user = _load_improver_prompt(IMPROVER_PROMPT_VERSION)
    values = {
        "max_proposals": str(request.max_proposals),
        "prompt_version": request.prompt_version,
        "metrics": format_metrics(request.summary.metrics),
        "failure_summary": format_summary(request.summary),
        "rules_yaml": request.rules_text.strip(),
        "prompt_text": request.prompt_text.strip(),
    }
    return [
        {"role": "system", "content": system.substitute(values)},
        {"role": "user", "content": user.substitute(values)},
    ]


class LlmProposer:
    """Proposals from NIM (JSON mode, temperature 0). One trace per call."""

    def __init__(
        self,
        client: AsyncOpenAI | None,
        settings: Settings,
        tracer: Tracer | None = None,
    ) -> None:
        self._client = client
        self._settings = settings
        self._tracer = tracer

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = make_nim_client(self._settings)
        return self._client

    async def propose(self, request: ProposeRequest) -> str:
        client = self._get_client()
        model = self._settings.nim_model
        messages = render_improver_messages(request)
        trace_cm: AbstractContextManager[TraceHandle | None] = (
            self._tracer.trace(
                "improver.propose",
                input={
                    "report_run_id": request.summary.report_run_id,
                    "clusters": len(request.summary.clusters),
                },
                metadata={
                    "prompt_version": IMPROVER_PROMPT_VERSION,
                    "triage_prompt_version": request.prompt_version,
                },
                tags=["improver"],
            )
            if self._tracer is not None
            else nullcontext(None)
        )
        with trace_cm as trace:
            gen_cm = (
                trace.generation(
                    "llm",
                    model=model,
                    input=messages,
                    model_parameters={"temperature": _TEMPERATURE},
                    metadata={"prompt_version": IMPROVER_PROMPT_VERSION},
                )
                if trace is not None
                else nullcontext(None)
            )
            with gen_cm as gen:
                try:
                    completion = await client.chat.completions.create(
                        model=model,
                        messages=cast("list[ChatCompletionMessageParam]", messages),
                        temperature=_TEMPERATURE,
                        response_format={"type": "json_object"},
                    )
                except openai.APIError as exc:
                    if gen is not None:
                        gen.update(level="ERROR", status_message=_error(exc))
                    raise ProposerError(f"llm_error: {_error(exc)}") from exc
                usage = None
                if completion.usage is not None:
                    usage = {
                        "input": completion.usage.prompt_tokens,
                        "output": completion.usage.completion_tokens,
                        "total": completion.usage.total_tokens,
                    }
                text = completion.choices[0].message.content if completion.choices else None
                if gen is not None:
                    gen.update(output=text, usage=usage)
        return text or ""


_MOCK_OUTAGE_PHRASES: Final[tuple[str, ...]] = (
    "is down",
    "are down",
    "went down",
    "down for everyone",
    "down for all",
)
_MOCK_PROMPT_SECTION: Final = """## Customer tier and phrasing

Customer tier alone never raises severity: an enterprise question is still `sev4`.
Judge the impact, not the wording: "how do I get the API working again?" with every
call timing out is an outage, and "sales are down" is not.
"""


class MockProposer:
    """Deterministic offline proposer for `triage improve --mock`. No network.

    Proposes fixes for the clusters it recognizes in the summary (known T10 findings),
    plus one change that lowers SEV1 recall and one prompt edit, so a demo shows both
    accepted and rejected proposals. Replies in the same JSON as the LLM.
    """

    async def propose(self, request: ProposeRequest) -> str:
        rules = {
            r.id: r.model_dump(mode="json", exclude_none=True)
            for r in rules_engine_from_text(request.rules_text).rules
        }
        keys = {c.key for c in request.summary.clusters}
        proposals: list[dict[str, Any]] = []

        tier = rules.get("enterprise-tier")
        if tier is not None and "severity_floor" in tier["then"]:
            then = {k: v for k, v in tier["then"].items() if k != "severity_floor"}
            if not then:
                then = {"tag": "enterprise"}
            proposals.append(
                {
                    "kind": "rule_change",
                    "rationale": (
                        "The enterprise SEV3 floor turns enterprise questions and requests "
                        "(labeled sev4) into sev3. Keep the enterprise tag for routing but "
                        "drop the floor; the AI still sees the tier."
                    ),
                    "addresses": sorted(k for k in keys if k == "rule:enterprise-tier"),
                    "rule_patch": {
                        "op": "modify",
                        "rule_id": "enterprise-tier",
                        "rule": {
                            **tier,
                            "description": "Tag enterprise tickets for routing; no severity floor.",
                            "then": then,
                        },
                    },
                }
            )

        outage = rules.get("outage-keywords")
        if outage is not None:
            words = list(outage["when"].get("keywords_any", []))
            if "down" in words:
                fixed = [w for w in words if w != "down"]
                fixed += [p for p in _MOCK_OUTAGE_PHRASES if p not in fixed]
                proposals.append(
                    {
                        "kind": "rule_change",
                        "rationale": (
                            "The bare keyword 'down' floors tickets like 'Sales are down' "
                            "and 'Is the site down? ... everything else works' to sev1. "
                            "Match outage phrasings ('is down', 'went down') instead."
                        ),
                        "addresses": sorted(k for k in keys if k == "rule:outage-keywords"),
                        "rule_patch": {
                            "op": "modify",
                            "rule_id": "outage-keywords",
                            "rule": {**outage, "when": {**outage["when"], "keywords_any": fixed}},
                        },
                    }
                )

        if "widespread-failure" not in rules:
            proposals.append(
                {
                    "kind": "rule_change",
                    "rationale": (
                        "The noise cap (how do i) wins over real outages phrased as "
                        "questions, e.g. 'how do I get the API working again?' while every "
                        "call times out. A floor for widespread-failure wording beats the cap."
                    ),
                    "addresses": sorted(k for k in keys if k.startswith("severity:sev1->")),
                    "rule_patch": {
                        "op": "add",
                        "rule_id": "widespread-failure",
                        "rule": {
                            "id": "widespread-failure",
                            "stage": "pre",
                            "description": (
                                "Every call or request failing is an outage, even when "
                                "phrased as a question."
                            ),
                            "when": {
                                "keywords_any": [
                                    "every call",
                                    "every request",
                                    "every one of our services",
                                ]
                            },
                            "then": {"severity_floor": "sev1", "tag": "widespread"},
                        },
                    },
                }
            )

        if "free-tier-cap" not in rules:
            # Deliberately unsafe: it trades SEV1 recall for fewer free-tier pages.
            proposals.append(
                {
                    "kind": "rule_change",
                    "rationale": (
                        "Free-tier tickets are often over-escalated; cap them at sev2 so "
                        "they never page. Risk: a real free-tier outage is no longer sev1."
                    ),
                    "addresses": sorted(k for k in keys if k == "tier:free"),
                    "rule_patch": {
                        "op": "add",
                        "rule_id": "free-tier-cap",
                        "rule": {
                            "id": "free-tier-cap",
                            "stage": "pre",
                            "description": "Free-tier tickets never page.",
                            "when": {"customer_tier": "free"},
                            "then": {"severity_cap": "sev2", "tag": "free"},
                        },
                    },
                }
            )

        system, sep, user = request.prompt_text.partition(_USER_MARKER)
        if sep:
            next_version = f"v{_version_number(request.prompt_version) + 1}"
            content = f"{system.rstrip()}\n\n{_MOCK_PROMPT_SECTION}\n{sep}{user}"
            proposals.append(
                {
                    "kind": "prompt_edit",
                    "rationale": (
                        "Tell the model that tier does not set severity and that impact "
                        "beats phrasing (enterprise sev4 and question-phrased outages)."
                    ),
                    "addresses": sorted(
                        k for k in keys if k in {"tier:enterprise", "severity:sev1->sev4"}
                    ),
                    "prompt_version": next_version,
                    "prompt_content": content,
                }
            )
        return json.dumps({"proposals": proposals[: request.max_proposals]}, indent=2)


def _version_number(version: str) -> int:
    m = re.match(r"^v([0-9]+)$", version)
    return int(m.group(1)) if m else 1


# --- Orchestration -----------------------------------------------------------


def _short(kind: str) -> str:
    return {"rule_change": "rule", "prompt_edit": "prompt"}.get(kind, "invalid")


async def generate_proposals(
    summary: FailureSummary,
    *,
    proposer: Proposer,
    eval_fn: EvalFn,
    rules_path: Path,
    prompts_dir: Path,
    prompt_version: str,
    target_metric: str = DEFAULT_TARGET,
    max_proposals: int = DEFAULT_MAX_PROPOSALS,
    mock: bool = False,
) -> list[ProposalRecord]:
    """Ask for proposals, validate and evaluate each one. Writes no files."""
    if target_metric not in TARGET_METRICS:
        raise ValueError(f"target metric must be one of {', '.join(TARGET_METRICS)}")
    rules_text = rules_path.read_text(encoding="utf-8")
    prompt_file = prompts_dir / f"triage_{prompt_version}.md"
    prompt_text = prompt_file.read_text(encoding="utf-8")
    created = utcnow()

    baseline = headline(await eval_fn(Candidate(rules_text=rules_text)))

    def record(**kwargs: Any) -> ProposalRecord:
        return ProposalRecord(
            target_metric=target_metric,
            before=baseline,
            report_run_id=summary.report_run_id,
            mock=mock,
            created_at=created,
            **kwargs,
        )

    request = ProposeRequest(summary, rules_text, prompt_text, prompt_version, max_proposals)
    try:
        items = parse_reply(await proposer.propose(request))
    except ProposerError as exc:
        items = [_Invalid(f"proposer failed: {exc}", "")]

    out: dict[str, ProposalRecord] = {}
    for item in items:
        if isinstance(item, _Invalid):
            rec = record(
                id=f"invalid-{sha256_text(item.error + item.raw)[:8]}",
                kind="invalid",
                target=None,
                status="rejected",
                reason=f"invalid proposal: {item.error}",
                rationale="",
                diff="",
                after=None,
                base_sha256=None,
                new_content=None,
                raw=item.raw,
            )
            out.setdefault(rec.id, rec)
            continue

        candidate: Candidate
        common: dict[str, Any]
        try:
            if isinstance(item, _RuleItem):
                new_text = apply_rule_patch(rules_text, item.rule_patch)
                candidate = Candidate(rules_text=new_text)
                common = {
                    "target": str(rules_path),
                    "diff": unified_diff(rules_text, new_text, rules_path.name, rules_path.name),
                    "base_sha256": sha256_text(rules_text),
                    "new_content": new_text,
                    "rule_patch": item.rule_patch,
                }
            else:
                validate_prompt(
                    item.prompt_version, item.prompt_content, prompts_dir, prompt_version
                )
                new_name = f"triage_{item.prompt_version}.md"
                candidate = Candidate(
                    rules_text=rules_text,
                    prompt=PromptCandidate(item.prompt_version, item.prompt_content),
                )
                common = {
                    "target": str(prompts_dir / new_name),
                    "diff": unified_diff(
                        prompt_text, item.prompt_content, prompt_file.name, new_name
                    ),
                    "base_sha256": None,
                    "new_content": item.prompt_content,
                    "prompt_version": item.prompt_version,
                }
        except PatchError as exc:
            patch_dump = item.model_dump_json()
            rec = record(
                id=f"{_short(item.kind)}-{sha256_text(patch_dump)[:8]}",
                kind=item.kind,
                target=None,
                status="rejected",
                reason=f"invalid proposal: {exc}",
                rationale=item.rationale,
                addresses=item.addresses,
                diff="",
                after=None,
                base_sha256=None,
                new_content=None,
                rule_patch=item.rule_patch if isinstance(item, _RuleItem) else None,
                prompt_version=item.prompt_version if isinstance(item, _PromptItem) else None,
                raw=patch_dump[:2000],
            )
            out.setdefault(rec.id, rec)
            continue

        pid = f"{_short(item.kind)}-{sha256_text(common['new_content'])[:8]}"
        if pid in out:
            continue
        after = headline(await eval_fn(candidate))
        status, reason = decide(baseline, after, target_metric)
        if mock and isinstance(item, _PromptItem):
            reason += " (mock eval: the keyword classifier ignores the prompt)"
        out[pid] = record(
            id=pid,
            kind=item.kind,
            status=status,
            reason=reason,
            rationale=item.rationale,
            addresses=item.addresses,
            after=after,
            **common,
        )
        log.info("proposal evaluated", extra={"proposal_id": pid, "status": status})
    return list(out.values())
