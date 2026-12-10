"""LLM triage: one ticket in, one validated `TriageResult` out.

The model's JSON reply is validated into `LlmTriageOutput`. On invalid output the
agent retries once, sending the validation error back. If the reply is still
invalid, or the API fails after the SDK's own retries, the agent returns a
fail-safe result flagged for a human instead of raising. Only configuration
errors (`NimConfigError`) raise.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from functools import cache
from importlib import resources
from string import Template
from typing import TYPE_CHECKING, Any, Final, cast

import openai
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from triage_hitl.agent.client import make_nim_client
from triage_hitl.models import Category, Settings, Severity, Ticket, TriageResult
from triage_hitl.observability import TraceHandle, Tracer, get_logger
from triage_hitl.rules import RuleOutcome

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

__all__ = [
    "DEFAULT_TEAM",
    "INVALID_OUTPUT",
    "TEAMS",
    "LlmTriageOutput",
    "SimilarTicket",
    "TriageAgent",
    "TriageContext",
    "load_prompt",
    "parse_output",
    "parse_prompt",
    "render_messages",
]

log = get_logger(__name__)

TEAMS: Final[tuple[str, ...]] = ("platform", "payments", "identity", "data", "security", "support")
DEFAULT_TEAM: Final = "support"
INVALID_OUTPUT: Final = "invalid_output"
_USER_MARKER: Final = "<!-- user -->"
_SUMMARY_MAX: Final = 500
_TEMPERATURE: Final = 0.0
_MODEL_PARAMETERS: Final[dict[str, Any]] = {"temperature": _TEMPERATURE}


# --- Inputs ------------------------------------------------------------------


class SimilarTicket(BaseModel):
    """A past ticket similar to the one being triaged (produced by enrichment)."""

    ticket_id: str
    subject: str
    severity: Severity
    category: Category
    team: str
    resolution_summary: str | None = None
    score: float = Field(ge=0.0)


class TriageContext(BaseModel):
    """Everything the agent sees besides the ticket itself."""

    pre: RuleOutcome | None = None
    similar_tickets: list[SimilarTicket] = []


# --- Model output ------------------------------------------------------------


class LlmTriageOutput(BaseModel):
    """The fields the model decides. Code adds `ticket_id` and `applied_rules`."""

    model_config = ConfigDict(extra="ignore")

    severity: Severity
    category: Category
    team: str
    summary: str
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str
    needs_human: bool = False
    needs_human_reason: str | None = None

    @field_validator("severity", "category", "team", mode="before")
    @classmethod
    def _normalize_label(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("team")
    @classmethod
    def _known_team(cls, value: str) -> str:
        if value not in TEAMS:
            raise ValueError(f"team must be one of {', '.join(TEAMS)}")
        return value

    @field_validator("summary", mode="before")
    @classmethod
    def _clip_summary(cls, value: Any) -> Any:
        return value.strip()[:_SUMMARY_MAX] if isinstance(value, str) else value

    @model_validator(mode="after")
    def _reason_matches_flag(self) -> LlmTriageOutput:
        if not self.needs_human:
            self.needs_human_reason = None
        elif not (self.needs_human_reason and self.needs_human_reason.strip()):
            self.needs_human_reason = "unspecified"
        return self

    def to_result(self, ticket_id: str, applied_rules: Sequence[str]) -> TriageResult:
        return TriageResult(
            ticket_id=ticket_id,
            applied_rules=list(applied_rules),
            **self.model_dump(),
        )


_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def parse_output(text: str | None) -> LlmTriageOutput:
    """Validate the model reply. Tolerates code fences and prose around one JSON object.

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
    return LlmTriageOutput.model_validate(json.loads(raw))


# --- Prompt ------------------------------------------------------------------


@cache
def load_prompt(version: str) -> tuple[Template, Template]:
    """Load `prompts/triage_<version>.md` as (system, user) templates."""
    name = f"triage_{version}.md"
    try:
        text = resources.files("triage_hitl.agent").joinpath("prompts", name).read_text("utf-8")
    except FileNotFoundError as exc:
        raise ValueError(f"unknown prompt version {version!r}: no {name}") from exc
    return parse_prompt(text, name)


def parse_prompt(text: str, name: str = "prompt") -> tuple[Template, Template]:
    """Split prompt file text at the user marker into (system, user) templates."""
    system, sep, user = text.partition(_USER_MARKER)
    if not sep:
        raise ValueError(f"{name} has no {_USER_MARKER} separator")
    return Template(system.strip()), Template(user.strip())


def _format_similar(similar: Sequence[SimilarTicket]) -> str:
    if not similar:
        return "- none"
    lines = []
    for s in similar:
        line = (
            f"- [{s.ticket_id}] {s.subject} -> {s.severity.value}, {s.category.value}, "
            f"team {s.team} (similarity {s.score:.2f})"
        )
        if s.resolution_summary:
            line += f"; resolution: {s.resolution_summary}"
        lines.append(line)
    return "\n".join(lines)


def render_messages(
    ticket: Ticket,
    context: TriageContext | None,
    version: str,
    *,
    templates: tuple[Template, Template] | None = None,
) -> list[dict[str, str]]:
    """Chat messages for one ticket: the system prompt and the filled-in user prompt.

    `templates` overrides the packaged prompt file (the improver evaluates candidate
    prompt versions this way without writing them into the package).
    """
    system, user = templates if templates is not None else load_prompt(version)
    ctx = context or TriageContext()
    pre = ctx.pre
    values = {
        "customer_tier": ticket.customer_tier.value,
        "source": ticket.source,
        "rule_tags": ", ".join(pre.tags) if pre and pre.tags else "none",
        "severity_floor": pre.severity_floor.value if pre and pre.severity_floor else "none",
        "severity_cap": pre.severity_cap.value if pre and pre.severity_cap else "none",
        "similar_tickets": _format_similar(ctx.similar_tickets),
        "subject": ticket.subject,
        "body": ticket.body,
    }
    return [
        {"role": "system", "content": system.substitute()},
        {"role": "user", "content": user.substitute(values)},
    ]


# --- Agent -------------------------------------------------------------------


def _validation_feedback(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'root'}: {err['msg']}"
            for err in exc.errors(include_url=False)
        )
    else:
        details = f"not valid JSON ({exc})"
    return (
        f"Your previous reply was invalid: {details}. "
        "Reply again with only the corrected JSON object, following the schema exactly."
    )


class _Attempt(BaseModel):
    """One API call: the reply text and token usage."""

    text: str | None
    usage: dict[str, int] | None


class TriageAgent:
    """Classifies tickets with an LLM on NVIDIA NIM.

    `client=None` builds the NIM client on first use, so a missing API key raises
    `NimConfigError` when a real call is attempted, not at construction.
    """

    def __init__(
        self,
        client: AsyncOpenAI | None,
        settings: Settings,
        tracer: Tracer | None = None,
        *,
        prompt: tuple[Template, Template] | None = None,
    ) -> None:
        self._client = client
        self._settings = settings
        self._tracer = tracer
        self._prompt = prompt  # None: the packaged `triage_<prompt_version>.md`

    @property
    def prompt_version(self) -> str:
        return self._settings.prompt_version

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = make_nim_client(self._settings)
        return self._client

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        """Triage one ticket. Never raises for model or API failures; see module docs.

        With `trace`, each API call is a generation on it (`llm`, then `llm.retry`).
        Without `trace` but with a tracer, a standalone `triage.llm` trace is opened.
        """
        client = self._get_client()
        messages = render_messages(ticket, context, self.prompt_version, templates=self._prompt)
        applied = context.pre.applied_rules if context and context.pre else []

        trace_cm: AbstractContextManager[TraceHandle | None]
        if trace is None and self._tracer is not None:
            trace_cm = self._tracer.trace(
                "triage.llm",
                input={"ticket_id": ticket.id},
                metadata={"prompt_version": self.prompt_version},
            )
        else:
            trace_cm = nullcontext(trace)

        with trace_cm as handle:
            error: Exception | None = None
            for attempt in (1, 2):
                name = "llm" if attempt == 1 else "llm.retry"
                try:
                    reply = await self._call(client, messages, handle, name, ticket.id)
                except openai.APIError as exc:
                    log.error(
                        "NIM call failed",
                        extra={
                            "ticket_id": ticket.id,
                            "error_type": type(exc).__name__,
                            "attempt": attempt,
                        },
                    )
                    return self._fail_safe(
                        ticket, context, f"llm_error: {type(exc).__name__}", str(exc)
                    )
                try:
                    return parse_output(reply.text).to_result(ticket.id, applied)
                except (ValidationError, json.JSONDecodeError) as exc:
                    error = exc
                    log.warning(
                        "invalid LLM output",
                        extra={"ticket_id": ticket.id, "attempt": attempt},
                    )
                    messages = [
                        *messages,
                        {"role": "assistant", "content": reply.text or ""},
                        {"role": "user", "content": _validation_feedback(exc)},
                    ]
            return self._fail_safe(ticket, context, INVALID_OUTPUT, str(error))

    async def _call(
        self,
        client: AsyncOpenAI,
        messages: list[dict[str, str]],
        trace: TraceHandle | None,
        name: str,
        ticket_id: str,
    ) -> _Attempt:
        if trace is None:
            return await self._request(client, messages, ticket_id)
        with trace.generation(
            name,
            model=self._settings.nim_model,
            input=messages,
            model_parameters=_MODEL_PARAMETERS,
            metadata={"prompt_version": self.prompt_version},
        ) as gen:
            try:
                reply = await self._request(client, messages, ticket_id)
            except openai.APIError as exc:
                gen.update(level="ERROR", status_message=f"{type(exc).__name__}: {exc}"[:1000])
                raise
            try:
                parse_output(reply.text)
            except (ValidationError, json.JSONDecodeError):
                gen.update(
                    output=reply.text,
                    usage=reply.usage,
                    level="WARNING",
                    status_message=INVALID_OUTPUT,
                )
            else:
                gen.update(output=reply.text, usage=reply.usage)
            return reply

    async def _request(
        self, client: AsyncOpenAI, messages: list[dict[str, str]], ticket_id: str
    ) -> _Attempt:
        started = time.perf_counter()
        completion = await client.chat.completions.create(
            model=self._settings.nim_model,
            messages=cast("list[ChatCompletionMessageParam]", messages),
            temperature=_TEMPERATURE,
            response_format={"type": "json_object"},
        )
        usage = None
        if completion.usage is not None:
            usage = {
                "input": completion.usage.prompt_tokens,
                "output": completion.usage.completion_tokens,
                "total": completion.usage.total_tokens,
            }
        log.info(
            "NIM call done",
            extra={
                "ticket_id": ticket_id,
                "model": self._settings.nim_model,
                "latency_ms": round((time.perf_counter() - started) * 1000),
                "usage": usage,
            },
        )
        text = completion.choices[0].message.content if completion.choices else None
        return _Attempt(text=text, usage=usage)

    def _fail_safe(
        self,
        ticket: Ticket,
        context: TriageContext | None,
        reason: str,
        detail: str,
    ) -> TriageResult:
        pre = context.pre if context else None
        severity = pre.severity_floor if pre and pre.severity_floor else Severity.SEV2
        return TriageResult(
            ticket_id=ticket.id,
            severity=severity,
            category=Category.OTHER,
            team=DEFAULT_TEAM,
            summary=ticket.subject[:_SUMMARY_MAX],
            confidence=0.0,
            rationale=(
                f"Automatic triage failed ({reason}); severity is a fail-safe default "
                f"and a human must classify this ticket. Detail: {detail}"
            )[:2000],
            applied_rules=list(pre.applied_rules) if pre else [],
            needs_human=True,
            needs_human_reason=reason,
        )
