"""TriageAgent tests. No network: NIM is mocked at the HTTP transport.

The installed `openai` SDK sends requests through `httpx2`, which respx does not
patch, so these tests inject an `httpx2.MockTransport` into the SDK client. The
requests still go through the real SDK (URL, body, retries, error mapping).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr

from triage_hitl.agent import (
    INVALID_OUTPUT,
    TEAMS,
    NimConfigError,
    SimilarTicket,
    TriageAgent,
    TriageContext,
    load_prompt,
    make_nim_client,
    render_messages,
)
from triage_hitl.models import Category, CustomerTier, Settings, Severity, Ticket
from triage_hitl.observability import LangfuseTracer
from triage_hitl.rules import RuleOutcome

BASE_URL = "https://nim.test/v1"
CHAT_URL = f"{BASE_URL}/chat/completions"

GOOD = {
    "severity": "sev1",
    "category": "outage",
    "team": "platform",
    "summary": "All API calls return 500 for every user.",
    "confidence": 0.93,
    "rationale": "Total API outage affecting all users.",
    "needs_human": False,
    "needs_human_reason": None,
}


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"nim_base_url": BASE_URL, "nim_model": "test/model"}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def make_ticket(subject: str = "API down", body: str = "Every call returns 500.") -> Ticket:
    return Ticket(
        id="T-1",
        customer_id="C-1",
        customer_tier=CustomerTier.ENTERPRISE,
        subject=subject,
        body=body,
    )


def completion(content: str | None, prompt: int = 120, out: int = 40) -> dict[str, Any]:
    return {
        "id": "cmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "test/model",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": prompt, "completion_tokens": out, "total_tokens": prompt + out},
    }


class FakeNim:
    """Serves queued responses for POST /chat/completions and records requests."""

    def __init__(self, *responses: httpx2.Response) -> None:
        self.queue = list(responses)
        self.requests: list[dict[str, Any]] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert str(request.url) == CHAT_URL
        self.requests.append(json.loads(request.content))
        return self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]

    def client(self, max_retries: int = 0) -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="test-key",
            base_url=BASE_URL,
            max_retries=max_retries,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler)),
        )


def ok(content: str | None) -> httpx2.Response:
    return httpx2.Response(200, json=completion(content))


def agent_for(nim: FakeNim, **kwargs: Any) -> TriageAgent:
    return TriageAgent(nim.client(**kwargs), settings())


# --- Happy path --------------------------------------------------------------


async def test_valid_output_becomes_triage_result() -> None:
    nim = FakeNim(ok(json.dumps(GOOD)))
    pre = RuleOutcome(applied_rules=["enterprise_floor"], severity_floor=Severity.SEV2)

    result = await agent_for(nim).classify(make_ticket(), TriageContext(pre=pre))

    assert result.ticket_id == "T-1"
    assert result.severity is Severity.SEV1
    assert result.category is Category.OUTAGE
    assert result.team == "platform"
    assert result.confidence == pytest.approx(0.93)
    assert result.applied_rules == ["enterprise_floor"]
    assert result.needs_human is False
    assert result.needs_human_reason is None
    assert len(nim.requests) == 1
    body = nim.requests[0]
    assert body["model"] == "test/model"
    assert body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


async def test_output_in_code_fences_parses() -> None:
    fenced = f"Here you go:\n```json\n{json.dumps(GOOD, indent=2)}\n```"
    nim = FakeNim(ok(fenced))

    result = await agent_for(nim).classify(make_ticket())

    assert result.severity is Severity.SEV1
    assert len(nim.requests) == 1


async def test_labels_are_normalized_and_extra_keys_ignored() -> None:
    reply = {**GOOD, "severity": "SEV2", "team": " Platform ", "extra": 1}
    nim = FakeNim(ok(json.dumps(reply)))

    result = await agent_for(nim).classify(make_ticket())

    assert result.severity is Severity.SEV2
    assert result.team == "platform"


async def test_needs_human_without_reason_gets_placeholder() -> None:
    reply = {**GOOD, "needs_human": True, "needs_human_reason": None}
    nim = FakeNim(ok(json.dumps(reply)))

    result = await agent_for(nim).classify(make_ticket())

    assert result.needs_human is True
    assert result.needs_human_reason == "unspecified"


# --- Retry and fail-safe -----------------------------------------------------


async def test_bad_then_good_retries_once_with_error() -> None:
    bad = {**GOOD, "severity": "critical"}
    nim = FakeNim(ok(json.dumps(bad)), ok(json.dumps(GOOD)))

    result = await agent_for(nim).classify(make_ticket())

    assert result.severity is Severity.SEV1
    assert result.needs_human is False
    assert len(nim.requests) == 2
    retry_messages = nim.requests[1]["messages"]
    assert [m["role"] for m in retry_messages] == ["system", "user", "assistant", "user"]
    assert retry_messages[2]["content"] == json.dumps(bad)
    feedback = retry_messages[3]["content"]
    assert "invalid" in feedback
    assert "severity" in feedback


async def test_unknown_team_triggers_retry() -> None:
    nim = FakeNim(ok(json.dumps({**GOOD, "team": "marketing"})), ok(json.dumps(GOOD)))

    result = await agent_for(nim).classify(make_ticket())

    assert result.team == "platform"
    assert "team" in nim.requests[1]["messages"][3]["content"]


async def test_bad_twice_returns_fail_safe_with_floor() -> None:
    nim = FakeNim(ok("not json at all"), ok('{"severity": "sev1"}'))
    pre = RuleOutcome(severity_floor=Severity.SEV1, applied_rules=["outage_keywords"])

    result = await agent_for(nim).classify(make_ticket(), TriageContext(pre=pre))

    assert len(nim.requests) == 2
    assert result.needs_human is True
    assert result.needs_human_reason == INVALID_OUTPUT
    assert result.severity is Severity.SEV1
    assert result.category is Category.OTHER
    assert result.team == "support"
    assert result.confidence == 0.0
    assert result.summary == "API down"
    assert result.applied_rules == ["outage_keywords"]
    assert "invalid_output" in result.rationale


async def test_bad_twice_without_floor_defaults_to_sev2() -> None:
    nim = FakeNim(ok(None), ok(""))

    result = await agent_for(nim).classify(make_ticket(subject="x" * 800))

    assert result.severity is Severity.SEV2
    assert result.needs_human_reason == INVALID_OUTPUT
    assert len(result.summary) == 500


async def test_persistent_http_500_returns_llm_error() -> None:
    nim = FakeNim(httpx2.Response(500, json={"error": {"message": "boom"}}))

    result = await agent_for(nim, max_retries=1).classify(make_ticket())

    assert len(nim.requests) == 2  # the SDK retried once
    assert result.needs_human is True
    assert result.needs_human_reason == "llm_error: InternalServerError"
    assert result.severity is Severity.SEV2
    assert result.confidence == 0.0


async def test_connection_error_returns_llm_error() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    client = AsyncOpenAI(
        api_key="k",
        base_url=BASE_URL,
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)),
    )

    result = await TriageAgent(client, settings()).classify(make_ticket())

    assert result.needs_human_reason == "llm_error: APIConnectionError"


# --- Config ------------------------------------------------------------------


def test_missing_api_key_raises_config_error() -> None:
    with pytest.raises(NimConfigError, match="NVIDIA_API_KEY"):
        make_nim_client(settings(NVIDIA_API_KEY=None))
    with pytest.raises(NimConfigError):
        make_nim_client(settings(NVIDIA_API_KEY="  "))


async def test_agent_without_client_raises_config_error_on_call() -> None:
    agent = TriageAgent(None, settings(NVIDIA_API_KEY=None))  # construction is fine

    with pytest.raises(NimConfigError):
        await agent.classify(make_ticket())


def test_make_nim_client_uses_settings() -> None:
    client = make_nim_client(settings(NVIDIA_API_KEY=SecretStr("nvapi-test")))

    assert str(client.base_url).rstrip("/") == BASE_URL
    assert client.max_retries == 2
    assert client.timeout == 30.0


# --- Prompt ------------------------------------------------------------------


def test_prompt_renders_tier_tags_and_similar_tickets() -> None:
    context = TriageContext(
        pre=RuleOutcome(
            tags=["enterprise", "outage_keyword"],
            severity_floor=Severity.SEV2,
            severity_cap=Severity.SEV1,
        ),
        similar_tickets=[
            SimilarTicket(
                ticket_id="OLD-7",
                subject="Checkout 502s",
                severity=Severity.SEV1,
                category=Category.OUTAGE,
                team="platform",
                resolution_summary="Rolled back deploy",
                score=0.82,
            )
        ],
    )

    system, user = render_messages(make_ticket(body="Costs $5 {braces}"), context, "v1")

    assert "sev1" in system["content"]
    content = user["content"]
    assert "Customer tier: enterprise" in content
    assert "Tags: enterprise, outage_keyword" in content
    assert "Severity floor: sev2" in content
    assert "Severity cap: sev1" in content
    assert "[OLD-7] Checkout 502s -> sev1, outage, team platform (similarity 0.82)" in content
    assert "Rolled back deploy" in content
    assert "Costs $5 {braces}" in content


def test_prompt_without_context_says_none() -> None:
    _, user = render_messages(make_ticket(), None, "v1")

    assert "Tags: none" in user["content"]
    assert "Severity floor: none" in user["content"]
    assert "Similar past tickets:\n- none" in user["content"]


def test_prompt_lists_every_team_and_category() -> None:
    system, _ = load_prompt("v1")
    text = system.template
    for team in TEAMS:
        assert f"`{team}`" in text
    for category in Category:
        assert f"`{category.value}`" in text


def test_unknown_prompt_version_is_rejected() -> None:
    with pytest.raises(ValueError, match="v999"):
        load_prompt("v999")


# --- Tracing -----------------------------------------------------------------


class FakeObservation:
    def __init__(self, kind: str, kwargs: dict[str, Any]) -> None:
        self.kind = kind
        self.kwargs = kwargs
        self.id = kind
        self.children: list[FakeObservation] = []
        self.updates: list[dict[str, Any]] = []
        self.ended: dict[str, Any] | None = None

    def _child(self, kind: str) -> Callable[..., FakeObservation]:
        def make(**kwargs: Any) -> FakeObservation:
            child = FakeObservation(kind, kwargs)
            self.children.append(child)
            return child

        return make

    def __getattr__(self, name: str) -> Any:
        if name in ("span", "generation"):
            return self._child(name)
        raise AttributeError(name)

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def end(self, **kwargs: Any) -> None:
        self.ended = kwargs


class FakeLangfuse:
    def __init__(self) -> None:
        self.traces: list[FakeObservation] = []

    def trace(self, **kwargs: Any) -> FakeObservation:
        t = FakeObservation("trace", kwargs)
        self.traces.append(t)
        return t

    def flush(self) -> None:
        return None


async def test_trace_generation_records_model_input_output_and_usage() -> None:
    nim = FakeNim(ok(json.dumps(GOOD)))
    lf = FakeLangfuse()
    agent = agent_for(nim)

    with LangfuseTracer(lf).trace("triage") as trace:
        await agent.classify(make_ticket(), trace=trace)

    (gen,) = lf.traces[0].children
    assert gen.kind == "generation"
    assert gen.kwargs["name"] == "llm"
    assert gen.kwargs["model"] == "test/model"
    assert gen.kwargs["model_parameters"] == {"temperature": 0.0}
    assert gen.kwargs["metadata"] == {"prompt_version": "v1"}
    assert [m["role"] for m in gen.kwargs["input"]] == ["system", "user"]
    (update,) = gen.updates
    assert update["output"] == json.dumps(GOOD)
    assert update["usage"] == {"input": 120, "output": 40, "total": 160}
    assert gen.ended == {}


async def test_trace_records_retry_and_api_error() -> None:
    nim = FakeNim(ok("nope"), httpx2.Response(503, json={"error": {"message": "down"}}))
    lf = FakeLangfuse()

    with LangfuseTracer(lf).trace("triage") as trace:
        result = await agent_for(nim).classify(make_ticket(), trace=trace)

    assert result.needs_human_reason == "llm_error: InternalServerError"
    first, retry = lf.traces[0].children
    assert first.kwargs["name"] == "llm"
    assert first.updates[0]["level"] == "WARNING"
    assert retry.kwargs["name"] == "llm.retry"
    assert retry.ended is not None
    assert retry.ended["level"] == "ERROR"


async def test_tracer_without_trace_opens_standalone_trace() -> None:
    nim = FakeNim(ok(json.dumps(GOOD)))
    lf = FakeLangfuse()
    agent = TriageAgent(nim.client(), settings(), tracer=LangfuseTracer(lf))

    await agent.classify(make_ticket())

    (trace,) = lf.traces
    assert trace.kwargs["name"] == "triage.llm"
    assert trace.children[0].kwargs["name"] == "llm"
