"""Core flow per ticket: pre-rules -> enrich -> LLM -> post-rules -> HITL gate -> page or queue."""

from __future__ import annotations

import asyncio
import importlib
import time
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Final, Protocol

from pydantic import BaseModel, Field

from triage_hitl.agent.client import NimConfigError
from triage_hitl.agent.enrich import Enricher
from triage_hitl.agent.triage import SimilarTicket, TriageContext, fail_safe_result
from triage_hitl.models import (
    CustomerTier,
    HitlTrigger,
    Settings,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
    utcnow,
)
from triage_hitl.observability import TraceHandle, Tracer, get_logger, get_tracer
from triage_hitl.rules import RuleEngine, RuleOutcome

if TYPE_CHECKING:
    from sqlalchemy import Engine

__all__ = [
    "GATE_MODULE",
    "LLM_BUDGET_S",
    "PAGE_SEVERITIES",
    "Classifier",
    "PipelineOutcome",
    "ResultHook",
    "TicketIn",
    "TriagePipeline",
    "build_pipeline",
    "default_hooks",
    "fail_safe_result",
    "page_blockers",
]

log = get_logger(__name__)

LLM_BUDGET_S: Final = 15.0

PAGE_SEVERITIES: Final = frozenset({Severity.SEV1, Severity.SEV2})

GATE_MODULE: Final = "triage_hitl.hitl.gate"

_SUMMARY_MAX: Final = 500


class Classifier(Protocol):
    """Anything that turns a ticket into a TriageResult (real LLM agent or offline mock)."""

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult: ...


class ResultHook(Protocol):
    """Post-triage hook that returns HITL triggers; the HITL gate is the default one."""

    async def __call__(
        self,
        ticket: Ticket,
        result: TriageResult,
        pre: RuleOutcome,
        post: RuleOutcome,
        trace: TraceHandle,
        *,
        raw: TriageResult,
    ) -> list[TriggerHit]: ...


class TicketIn(BaseModel):
    """An incoming ticket before defaults are filled (API body, JSONL line)."""

    subject: str = Field(min_length=1)
    body: str
    customer_id: str = Field(min_length=1)
    customer_tier: CustomerTier | None = None
    id: str | None = None
    source: str = "api"
    created_at: datetime | None = None

    def to_ticket(self, tier: CustomerTier | None = None) -> Ticket:
        """Fill defaults: a generated id, the given tier (else `free`), now."""
        return Ticket(
            id=self.id or f"T-{uuid.uuid4().hex[:12]}",
            customer_id=self.customer_id,
            customer_tier=self.customer_tier or tier or CustomerTier.FREE,
            subject=self.subject,
            body=self.body,
            created_at=self.created_at or utcnow(),
            source=self.source,
        )


class PipelineOutcome(BaseModel):
    """Everything the pipeline decided for one ticket."""

    result: TriageResult
    raw_ai_severity: Severity
    pre: RuleOutcome
    post: RuleOutcome
    similar_tickets: list[SimilarTicket] = []
    triggers: list[TriggerHit] = []
    paged: bool = False
    trace_id: str | None = None
    latency_ms: int


def page_blockers(
    result: TriageResult,
    post: RuleOutcome,
    triggers: Sequence[TriggerHit],
    settings: Settings,
) -> list[str]:
    """Reasons not to auto-page a SEV1/SEV2; empty list means page on-call now."""
    reasons: list[str] = []
    if triggers:
        reasons.append("hitl_triggers")
    if result.needs_human:
        reasons.append("ai_needs_human")
    if post.require_human:
        reasons.append("rule_requires_human")
    threshold = settings.threshold_for(result.severity)
    if result.confidence < threshold:
        reasons.append("low_confidence")
    return reasons


class TriagePipeline:
    """Runs one ticket through rules, enrichment, the agent, hooks, and paging."""

    def __init__(
        self,
        agent: Classifier,
        rules: RuleEngine,
        enricher: Enricher | None,
        store_engine: Engine | None,
        tracer: Tracer,
        settings: Settings,
        hooks: Sequence[ResultHook] = (),
        *,
        llm_budget_s: float = LLM_BUDGET_S,
        similar_k: int = 3,
    ) -> None:
        self.agent = agent
        self.rules = rules
        self.enricher = enricher
        self.engine = store_engine
        self.tracer = tracer
        self.settings = settings
        self.hooks: list[ResultHook] = list(hooks)
        self.llm_budget_s = llm_budget_s
        self.similar_k = similar_k

    def on_result(self, hook: ResultHook) -> ResultHook:
        """Register a hook."""
        self.hooks.append(hook)
        return hook

    async def process(self, ticket: Ticket) -> PipelineOutcome:
        """Triage one ticket end to end, trace every step, persist, and decide paging."""
        started = time.perf_counter()
        with self.tracer.trace(
            "triage",
            input=ticket.model_dump(mode="json"),
            metadata={"prompt_version": self.settings.prompt_version, "source": ticket.source},
            tags=[ticket.customer_tier.value],
        ) as trace:
            with trace.span("rules.pre", input={"ticket_id": ticket.id}) as span:
                pre = self.rules.pre(ticket)
                span.update(output=pre.model_dump(mode="json"))

            with trace.span("enrich", input={"k": self.similar_k}) as span:
                similar = self.enricher.similar(ticket, k=self.similar_k) if self.enricher else []
                span.update(output=[s.model_dump(mode="json") for s in similar])

            raw = await self._classify(
                ticket, TriageContext(pre=pre, similar_tickets=similar), trace
            )

            with trace.span("rules.post", input=raw.model_dump(mode="json")) as span:
                post = self.rules.post(ticket, raw, pre)
                result = self.rules.apply(raw, pre, post)
                span.update(
                    output={
                        "outcome": post.model_dump(mode="json"),
                        "severity": result.severity.value,
                        "applied_rules": result.applied_rules,
                    }
                )

            with trace.span("gate", input={"hooks": len(self.hooks)}) as span:
                triggers = await self._run_hooks(ticket, result, pre, post, trace, raw)
                span.update(output=[t.model_dump(mode="json") for t in triggers])

            paged = self._maybe_page(ticket, result, post, triggers, trace.id)

            trace_id = trace.id
            if self.engine is not None:
                from triage_hitl.store import save_ticket, save_triage

                save_ticket(self.engine, ticket)
                save_triage(self.engine, result, trace_id=trace_id, triggers=triggers, paged=paged)

            outcome = PipelineOutcome(
                result=result,
                raw_ai_severity=raw.severity,
                pre=pre,
                post=post,
                similar_tickets=similar,
                triggers=triggers,
                paged=paged,
                trace_id=trace_id,
                latency_ms=round((time.perf_counter() - started) * 1000),
            )
            trace.update(
                output={
                    "severity": result.severity.value,
                    "category": result.category.value,
                    "team": result.team,
                    "confidence": result.confidence,
                    "triggers": [t.trigger.value for t in triggers],
                    "paged": paged,
                },
                metadata={"latency_ms": outcome.latency_ms},
            )
        log.info(
            "ticket triaged",
            extra={
                "ticket_id": ticket.id,
                "severity": result.severity.value,
                "raw_ai_severity": raw.severity.value,
                "triggers": [t.trigger.value for t in triggers],
                "paged": paged,
                "trace_id": trace_id,
                "latency_ms": outcome.latency_ms,
            },
        )
        return outcome

    async def _classify(
        self, ticket: Ticket, context: TriageContext, trace: TraceHandle
    ) -> TriageResult:
        try:
            return await asyncio.wait_for(
                self.agent.classify(ticket, context, trace), timeout=self.llm_budget_s
            )
        except TimeoutError:
            log.error(
                "LLM budget exceeded",
                extra={"ticket_id": ticket.id, "budget_s": self.llm_budget_s},
            )
            return fail_safe_result(ticket, context.pre, "llm_error: TimeoutError")
        except NimConfigError:
            raise
        except Exception as exc:
            log.exception(
                "classifier failed",
                extra={"ticket_id": ticket.id, "error_type": type(exc).__name__},
            )
            return fail_safe_result(
                ticket, context.pre, f"llm_error: {type(exc).__name__}", str(exc)
            )

    async def _run_hooks(
        self,
        ticket: Ticket,
        result: TriageResult,
        pre: RuleOutcome,
        post: RuleOutcome,
        trace: TraceHandle,
        raw: TriageResult,
    ) -> list[TriggerHit]:
        triggers: list[TriggerHit] = []
        for hook in self.hooks:
            try:
                hits = await hook(ticket, result, pre, post, trace, raw=raw)
            except Exception as exc:
                log.exception(
                    "result hook failed",
                    extra={"ticket_id": ticket.id, "hook": repr(hook)},
                )
                hits = [
                    TriggerHit(
                        trigger=HitlTrigger.RULE,
                        reason=f"hitl hook error: {type(exc).__name__}",
                    )
                ]
            triggers.extend(hits)
        return triggers

    def _maybe_page(
        self,
        ticket: Ticket,
        result: TriageResult,
        post: RuleOutcome,
        triggers: Sequence[TriggerHit],
        trace_id: str | None,
    ) -> bool:
        if result.severity not in PAGE_SEVERITIES:
            return False
        blockers = page_blockers(result, post, triggers, self.settings)
        if blockers:
            log.info(
                "page.suppressed",
                extra={
                    "event": "page.suppressed",
                    "ticket_id": ticket.id,
                    "severity": result.severity.value,
                    "blockers": blockers,
                },
            )
            return False
        log.warning(
            "page.simulated",
            extra={
                "event": "page.simulated",
                "ticket_id": ticket.id,
                "severity": result.severity.value,
                "team": result.team,
                "trace_id": trace_id,
            },
        )
        return True


def default_hooks(settings: Settings, engine: Engine | None) -> list[ResultHook]:
    """Hooks every real pipeline gets: the HITL gate, if `GATE_MODULE` provides one."""
    try:
        module = importlib.import_module(GATE_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name not in {GATE_MODULE, GATE_MODULE.rpartition(".")[0]}:
            raise
        log.warning("HITL gate not available; no review triggers will be raised")
        return []
    build_hook = getattr(module, "build_hook", None)
    if build_hook is None:
        log.warning("%s has no build_hook; HITL gate not registered", GATE_MODULE)
        return []
    hook: ResultHook = build_hook(settings, engine)
    return [hook]


def build_pipeline(
    settings: Settings | None = None,
    *,
    agent: Classifier | None = None,
    tracer: Tracer | None = None,
    engine: Engine | None = None,
    persist: bool = True,
    hooks: Sequence[ResultHook] | None = None,
) -> TriagePipeline:
    """Wire the production pipeline: SQLite store, TF-IDF enricher, NIM agent, tracer, HITL gate."""
    from triage_hitl.agent.triage import TriageAgent

    settings = settings or Settings()
    tracer = tracer or get_tracer(settings)
    store_engine: Engine | None = None
    if persist:
        from triage_hitl.store import get_engine, init_db

        store_engine = engine or get_engine(settings)
        init_db(store_engine)
    return TriagePipeline(
        agent=agent or TriageAgent(None, settings, tracer),
        rules=RuleEngine.default(),
        enricher=Enricher.from_store(store_engine) if store_engine is not None else None,
        store_engine=store_engine,
        tracer=tracer,
        settings=settings,
        hooks=default_hooks(settings, store_engine) if hooks is None else hooks,
    )
