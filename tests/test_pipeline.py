"""TriagePipeline with a fake agent and a recording tracer. No network."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from triage_hitl.agent import SimilarTicket, TriageContext
from triage_hitl.models import (
    Category,
    CustomerTier,
    HitlTrigger,
    Settings,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
)
from triage_hitl.observability import LangfuseTracer, NoopTracer, TraceHandle
from triage_hitl.pipeline import (
    PipelineOutcome,
    TicketIn,
    TriagePipeline,
    build_pipeline,
    page_blockers,
)
from triage_hitl.rules import FLOOR_OVER_CAP, RuleEngine, RuleOutcome

# --- Fakes -------------------------------------------------------------------


class FakeAgent:
    """Returns a fixed AI answer; records the context it was given."""

    def __init__(
        self,
        severity: Severity = Severity.SEV3,
        *,
        confidence: float = 0.95,
        category: Category = Category.BUG,
        needs_human: bool = False,
        delay_s: float = 0.0,
    ) -> None:
        self.severity = severity
        self.confidence = confidence
        self.category = category
        self.needs_human = needs_human
        self.delay_s = delay_s
        self.contexts: list[TriageContext | None] = []

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        self.contexts.append(context)
        if trace is not None:
            with trace.generation("llm", model="fake", input=ticket.subject) as gen:
                gen.update(output="{}")
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return TriageResult(
            ticket_id=ticket.id,
            severity=self.severity,
            category=self.category,
            team="platform",
            summary=ticket.subject,
            confidence=self.confidence,
            rationale="fake",
            applied_rules=list(context.pre.applied_rules) if context and context.pre else [],
            needs_human=self.needs_human,
            needs_human_reason="unsure" if self.needs_human else None,
        )


class FakeObs:
    def __init__(self, name: str | None) -> None:
        self.name = name
        self.id = f"id-{name}"
        self.children: list[FakeObs] = []
        self.updates: list[dict[str, Any]] = []

    def span(self, **kw: Any) -> FakeObs:
        child = FakeObs(kw.get("name"))
        self.children.append(child)
        return child

    generation = span

    def update(self, **kw: Any) -> None:
        self.updates.append(kw)

    def end(self, **kw: Any) -> None:
        return None


class FakeLangfuse:
    def __init__(self) -> None:
        self.traces: list[FakeObs] = []

    def trace(self, **kw: Any) -> FakeObs:
        obs = FakeObs(kw.get("name"))
        self.traces.append(obs)
        return obs

    def flush(self) -> None:
        return None


class FakeEnricher:
    def __init__(self, similar: list[SimilarTicket]) -> None:
        self._similar = similar

    def similar(self, ticket: Ticket, k: int = 3, min_score: float = 0.1) -> list[SimilarTicket]:
        return self._similar[:k]


def settings(tmp_path: Path | None = None) -> Settings:
    values: dict[str, Any] = {}
    if tmp_path is not None:
        values["db_path"] = tmp_path / "t.db"
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def ticket(
    subject: str = "Export is slow",
    body: str = "CSV export takes a while.",
    tier: CustomerTier = CustomerTier.PRO,
) -> Ticket:
    return Ticket(id="T-1", customer_id="C-1", customer_tier=tier, subject=subject, body=body)


def pipeline(agent: FakeAgent, **kw: Any) -> TriagePipeline:
    args: dict[str, Any] = {
        "agent": agent,
        "rules": RuleEngine.default(),
        "enricher": None,
        "store_engine": None,
        "tracer": NoopTracer(),
        "settings": settings(),
    }
    args.update(kw)
    return TriagePipeline(**args)


async def run(p: TriagePipeline, t: Ticket | None = None) -> PipelineOutcome:
    return await p.process(t or ticket())


# --- Rules -------------------------------------------------------------------


async def test_floor_raises_severity() -> None:
    out = await run(pipeline(FakeAgent(Severity.SEV3)), ticket("API is down", "Site is down."))
    assert out.raw_ai_severity is Severity.SEV3
    assert out.result.severity is Severity.SEV1
    assert "outage-keywords" in out.result.applied_rules
    assert out.pre.severity_floor is Severity.SEV1


async def test_cap_lowers_severity() -> None:
    out = await run(
        pipeline(FakeAgent(Severity.SEV2)), ticket("How do I export?", "How do I export CSV?")
    )
    assert out.result.severity is Severity.SEV4
    assert "noise-patterns" in out.result.applied_rules


async def test_floor_beats_cap_and_is_recorded() -> None:
    out = await run(
        pipeline(FakeAgent(Severity.SEV4)),
        ticket("How do I log in? Site is down", "site down"),
    )
    assert out.result.severity is Severity.SEV1
    assert FLOOR_OVER_CAP in out.result.applied_rules


async def test_force_wins() -> None:
    engine = RuleEngine.default()
    forced = RuleOutcome(force_severity=Severity.SEV4, applied_rules=["force-x"])
    engine.pre = lambda t: forced  # type: ignore[method-assign]
    out = await run(pipeline(FakeAgent(Severity.SEV1), rules=engine))
    assert out.result.severity is Severity.SEV4
    assert "force-x" in out.result.applied_rules


async def test_agent_gets_pre_outcome_and_similar_tickets() -> None:
    sim = SimilarTicket(
        ticket_id="H-1",
        subject="old",
        severity=Severity.SEV2,
        category=Category.BUG,
        team="platform",
        score=0.5,
    )
    agent = FakeAgent()
    out = await run(pipeline(agent, enricher=FakeEnricher([sim])))
    ctx = agent.contexts[0]
    assert ctx is not None and ctx.similar_tickets == [sim] and ctx.pre == out.pre
    assert out.similar_tickets == [sim]


# --- Hooks and paging --------------------------------------------------------


class RecordingHook:
    def __init__(self, hits: list[TriggerHit]) -> None:
        self.hits = hits
        self.calls: list[tuple[TriageResult, TriageResult]] = []

    async def __call__(
        self,
        ticket: Ticket,
        result: TriageResult,
        pre: RuleOutcome,
        post: RuleOutcome,
        trace: TraceHandle,
        *,
        raw: TriageResult,
    ) -> list[TriggerHit]:
        self.calls.append((result, raw))
        return self.hits


LOW = TriggerHit(trigger=HitlTrigger.LOW_CONFIDENCE, reason="low")
DIS = TriggerHit(trigger=HitlTrigger.DISAGREEMENT, reason="gap")


async def test_hooks_triggers_collected_and_see_final_and_raw() -> None:
    h1, h2 = RecordingHook([LOW]), RecordingHook([DIS])
    p = pipeline(FakeAgent(Severity.SEV3), hooks=[h1])
    p.on_result(h2)
    out = await run(p, ticket("API is down", "down"))
    assert out.triggers == [LOW, DIS]
    final, raw = h1.calls[0]
    assert final.severity is Severity.SEV1 and raw.severity is Severity.SEV3
    assert out.paged is False


async def test_failing_hook_becomes_rule_trigger_and_blocks_paging() -> None:
    async def boom(*args: Any, **kwargs: Any) -> list[TriggerHit]:
        raise RuntimeError("gate down")

    out = await run(pipeline(FakeAgent(Severity.SEV1), hooks=[boom]))
    assert [t.trigger for t in out.triggers] == [HitlTrigger.RULE]
    assert "RuntimeError" in out.triggers[0].reason
    assert out.paged is False


@pytest.mark.parametrize("severity", [Severity.SEV1, Severity.SEV2])
async def test_pages_sev1_sev2_without_triggers(
    severity: Severity, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    out = await run(pipeline(FakeAgent(severity)))
    assert out.paged is True
    page = [r for r in caplog.records if r.getMessage() == "page.simulated"]
    assert len(page) == 1
    assert page[0].__dict__["ticket_id"] == "T-1"
    assert page[0].__dict__["severity"] == severity.value
    assert page[0].__dict__["team"] == "platform"


async def test_no_page_for_sev3() -> None:
    assert (await run(pipeline(FakeAgent(Severity.SEV3)))).paged is False


async def test_no_page_when_triggers() -> None:
    out = await run(pipeline(FakeAgent(Severity.SEV1), hooks=[RecordingHook([LOW])]))
    assert out.paged is False


@pytest.mark.parametrize(
    ("agent", "subject", "blocker"),
    [
        (FakeAgent(Severity.SEV1, confidence=0.75), "Export broken", "low_confidence"),
        (FakeAgent(Severity.SEV2, confidence=0.5), "Export broken", "low_confidence"),
        (FakeAgent(Severity.SEV1, needs_human=True), "Export broken", "ai_needs_human"),
        (FakeAgent(Severity.SEV1), "Possible breach", "rule_requires_human"),
    ],
)
async def test_never_pages_when_a_human_is_needed_even_without_gate(
    agent: FakeAgent, subject: str, blocker: str
) -> None:
    p = pipeline(agent)
    out = await run(p, ticket(subject, "details"))
    assert out.paged is False
    assert blocker in page_blockers(out.result, out.post, out.triggers, p.settings)


async def test_enterprise_sev1_from_floor_needs_human_and_does_not_page() -> None:
    """AI SEV2 + outage floor -> final SEV1 on an enterprise ticket: a human confirms
    before anyone is paged (rule `enterprise-sev1-confirm`)."""
    p = pipeline(FakeAgent(Severity.SEV2))
    t = ticket("Site down", "Everything returns 500 errors.", CustomerTier.ENTERPRISE)
    out = await run(p, t)
    assert out.raw_ai_severity is Severity.SEV2
    assert out.result.severity is Severity.SEV1
    assert "enterprise-sev1-confirm" in out.result.applied_rules
    assert out.paged is False
    assert "rule_requires_human" in page_blockers(out.result, out.post, out.triggers, p.settings)


# --- Timeout -------------------------------------------------------------------


async def test_timeout_returns_fail_safe() -> None:
    p = pipeline(FakeAgent(Severity.SEV4, delay_s=1.0), llm_budget_s=0.01)
    out = await run(p, ticket("API is down", "down"))
    r = out.result
    assert r.needs_human is True
    assert r.needs_human_reason == "llm_error: TimeoutError"
    assert r.confidence == 0.0
    assert r.severity is Severity.SEV1  # floor from outage-keywords
    assert out.paged is False


async def test_timeout_without_floor_defaults_to_sev2() -> None:
    p = pipeline(FakeAgent(delay_s=1.0), llm_budget_s=0.01)
    out = await run(p)
    assert out.result.severity is Severity.SEV2
    assert out.result.category is Category.OTHER


class RaisingAgent(FakeAgent):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self.exc = exc

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        raise self.exc


async def test_agent_exception_returns_fail_safe_and_does_not_page() -> None:
    p = pipeline(RaisingAgent(RuntimeError("boom")))
    out = await run(p, ticket("API is down", "down"))
    r = out.result
    assert r.needs_human is True
    assert r.needs_human_reason == "llm_error: RuntimeError"
    assert r.confidence == 0.0
    assert r.severity is Severity.SEV1
    assert out.paged is False
    assert "ai_needs_human" in page_blockers(r, out.post, out.triggers, p.settings)


async def test_agent_config_error_still_raises() -> None:
    from triage_hitl.agent.client import NimConfigError

    p = pipeline(RaisingAgent(NimConfigError("no key")))
    with pytest.raises(NimConfigError):
        await run(p)


# --- Tracing -------------------------------------------------------------------


async def test_one_trace_with_named_spans() -> None:
    client = FakeLangfuse()
    p = pipeline(FakeAgent(), tracer=LangfuseTracer(client))
    out = await run(p)
    assert len(client.traces) == 1
    trace = client.traces[0]
    assert trace.name == "triage"
    assert [c.name for c in trace.children] == ["rules.pre", "enrich", "llm", "rules.post", "gate"]
    assert out.trace_id == "id-triage"
    assert trace.updates[-1]["output"]["severity"] == out.result.severity.value


# --- Persistence and factory -----------------------------------------------------


async def test_build_pipeline_persists_and_enriches(tmp_path: Path) -> None:
    from triage_hitl.store import HistoryTicket, add_history, get_triage

    p = build_pipeline(settings(tmp_path), agent=FakeAgent(Severity.SEV2), tracer=NoopTracer())
    assert p.engine is not None
    add_history(
        p.engine,
        [
            HistoryTicket(
                id="H-1",
                customer_id="C-9",
                subject="CSV export slow",
                body="export takes minutes",
                severity=Severity.SEV3,
                category=Category.PERFORMANCE,
                team="data",
            )
        ],
    )
    out = await p.process(ticket())
    assert [s.ticket_id for s in out.similar_tickets] == ["H-1"]
    stored = get_triage(p.engine, "T-1")
    assert stored is not None
    assert stored.result == out.result
    assert stored.paged is out.paged
    assert stored.ticket is not None and stored.ticket.subject == ticket().subject


def test_build_pipeline_without_store() -> None:
    p = build_pipeline(settings(), agent=FakeAgent(), tracer=NoopTracer(), persist=False)
    assert p.engine is None and p.enricher is None


def test_ticket_in_defaults() -> None:
    t = TicketIn(subject="s", body="b", customer_id="C-1").to_ticket()
    assert t.id.startswith("T-") and t.customer_tier is CustomerTier.FREE and t.source == "api"
    t2 = TicketIn(subject="s", body="b", customer_id="C", id="X").to_ticket(CustomerTier.PRO)
    assert t2.id == "X" and t2.customer_tier is CustomerTier.PRO
