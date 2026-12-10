"""Tracing wrapper tests. No network: the Langfuse client is always a fake."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import SecretStr

from triage_hitl.models import Settings
from triage_hitl.observability import tracing
from triage_hitl.observability.tracing import (
    LangfuseTracer,
    NoopTracer,
    get_tracer,
    reset_tracer,
)

# --- Fakes -------------------------------------------------------------------


class FakeObservation:
    """Records every call made on a Langfuse v2 stateful client."""

    def __init__(self, kind: str, name: str | None, kwargs: dict[str, Any]) -> None:
        self.kind = kind
        self.name = name
        self.kwargs = kwargs
        self.id = f"{kind}-{name}"
        self.children: list[FakeObservation] = []
        self.updates: list[dict[str, Any]] = []
        self.ended: dict[str, Any] | None = None

    def span(self, **kwargs: Any) -> FakeObservation:
        child = FakeObservation("span", kwargs.get("name"), kwargs)
        self.children.append(child)
        return child

    def generation(self, **kwargs: Any) -> FakeObservation:
        child = FakeObservation("generation", kwargs.get("name"), kwargs)
        self.children.append(child)
        return child

    def update(self, **kwargs: Any) -> FakeObservation:
        self.updates.append(kwargs)
        return self

    def end(self, **kwargs: Any) -> FakeObservation:
        self.ended = kwargs
        return self

    def get_trace_url(self) -> str:
        return f"http://langfuse.local/trace/{self.id}"


class FakeClient:
    def __init__(self) -> None:
        self.traces: list[FakeObservation] = []
        self.flushed = 0

    def trace(self, **kwargs: Any) -> FakeObservation:
        t = FakeObservation("trace", kwargs.get("name"), kwargs)
        self.traces.append(t)
        return t

    def flush(self) -> None:
        self.flushed += 1


class BoomError(RuntimeError):
    pass


class ExplodingObservation:
    id = "x"

    def __getattr__(self, name: str) -> Any:
        def _raise(*args: Any, **kwargs: Any) -> Any:
            raise BoomError(f"langfuse down: {name}")

        return _raise


class ExplodingClient:
    """Every SDK call raises, like an unreachable or misconfigured Langfuse."""

    def trace(self, **kwargs: Any) -> Any:
        raise BoomError("langfuse down: trace")

    def flush(self) -> None:
        raise BoomError("langfuse down: flush")


class HalfExplodingClient:
    """trace() works but every call on the returned trace raises."""

    def trace(self, **kwargs: Any) -> Any:
        return ExplodingObservation()

    def flush(self) -> None:
        raise BoomError("flush")


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    reset_tracer()
    yield
    reset_tracer()


def _settings(**kwargs: Any) -> Settings:
    base: dict[str, Any] = {
        "langfuse_public_key": None,
        "langfuse_secret_key": None,
        "langfuse_host": None,
    }
    base.update(kwargs)
    return Settings.model_construct(**base)


# --- No-op mode ----------------------------------------------------------------


def test_get_tracer_without_keys_returns_noop_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    t1 = get_tracer(_settings())
    t2 = get_tracer(_settings())

    assert isinstance(t1, NoopTracer)
    assert t1 is t2
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "no-op" in warnings[0].getMessage().lower()


def test_noop_tracer_full_flow_returns_user_value() -> None:
    tracer = NoopTracer()

    def run() -> str:
        with tracer.trace("triage", input={"ticket": "T-1"}, tags=["x"]) as trace:
            assert trace.id is None
            assert trace.url is None
            with trace.span("rules.pre", input={}) as span:
                span.update(output={"floor": "sev2"}, metadata={"a": 1})
                with span.span("nested") as inner:
                    inner.update(output=1)
            with trace.generation("llm", model="m", input=[{"role": "user"}]) as gen:
                gen.update(output="ok", usage={"input": 1, "output": 2})
            trace.update(output="done")
            return "result"

    assert run() == "result"
    tracer.flush()


def test_noop_tracer_reraises_user_exception() -> None:
    tracer = NoopTracer()
    with (
        pytest.raises(ValueError, match="bad"),
        tracer.trace("t") as trace,
        trace.span("s"),
    ):
        raise ValueError("bad")


# --- Langfuse mode -------------------------------------------------------------


def test_get_tracer_with_keys_builds_langfuse_tracer(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_factory(**kwargs: Any) -> FakeClient:
        captured.update(kwargs)
        return FakeClient()

    monkeypatch.setattr(tracing, "_make_langfuse_client", fake_factory)
    settings = _settings(
        langfuse_public_key="pk",
        langfuse_secret_key=SecretStr("sk"),
        langfuse_host="http://lf:3000",
    )
    tracer = get_tracer(settings)

    assert isinstance(tracer, LangfuseTracer)
    assert captured == {"public_key": "pk", "secret_key": "sk", "host": "http://lf:3000"}
    assert get_tracer(settings) is tracer


def test_get_tracer_falls_back_to_noop_when_client_init_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(**kwargs: Any) -> Any:
        raise BoomError("cannot init")

    monkeypatch.setattr(tracing, "_make_langfuse_client", broken)
    caplog.set_level(logging.WARNING)
    tracer = get_tracer(_settings(langfuse_public_key="pk", langfuse_secret_key=SecretStr("s")))
    assert isinstance(tracer, NoopTracer)
    assert any("cannot init" in r.getMessage() for r in caplog.records)


def test_langfuse_tracer_records_trace_spans_and_generation() -> None:
    client = FakeClient()
    tracer = LangfuseTracer(client)

    with tracer.trace("triage", input={"id": "T-1"}, metadata={"m": 1}, tags=["t"]) as trace:
        assert trace.id == "trace-triage"
        assert trace.url == "http://langfuse.local/trace/trace-triage"
        with trace.span("rules.pre", input={"x": 1}) as span:
            span.update(output={"floor": "sev2"})
            with span.span("rules.pre.inner") as inner:
                inner.update(metadata={"k": "v"})
        with trace.generation(
            "llm", model="m1", input=[{"role": "user"}], model_parameters={"temperature": 0}
        ) as gen:
            gen.update(output="{}", usage={"input": 3, "output": 4})
        trace.update(output={"severity": "sev2"})

    (t,) = client.traces
    assert t.kwargs == {
        "name": "triage",
        "input": {"id": "T-1"},
        "metadata": {"m": 1},
        "tags": ["t"],
    }
    span_obs, gen_obs = t.children
    assert span_obs.kind == "span"
    assert span_obs.kwargs["input"] == {"x": 1}
    assert span_obs.updates == [{"output": {"floor": "sev2"}}]
    assert span_obs.ended == {}
    (inner_obs,) = span_obs.children
    assert inner_obs.name == "rules.pre.inner"
    assert inner_obs.updates == [{"metadata": {"k": "v"}}]
    assert inner_obs.ended == {}
    assert gen_obs.kind == "generation"
    assert gen_obs.kwargs["model"] == "m1"
    assert gen_obs.kwargs["model_parameters"] == {"temperature": 0}
    assert gen_obs.updates == [{"output": "{}", "usage": {"input": 3, "output": 4}}]
    assert gen_obs.ended == {}
    assert t.updates == [{"output": {"severity": "sev2"}}]


def test_user_exception_in_span_is_recorded_and_reraised() -> None:
    client = FakeClient()
    tracer = LangfuseTracer(client)

    with (
        pytest.raises(ValueError, match="kaput"),
        tracer.trace("t") as trace,
        trace.span("enrich"),
    ):
        raise ValueError("kaput")

    (t,) = client.traces
    (span_obs,) = t.children
    assert span_obs.ended is not None
    assert span_obs.ended["level"] == "ERROR"
    assert "ValueError: kaput" in span_obs.ended["status_message"]
    # the trace itself is marked too
    assert any("error" in (u.get("metadata") or {}) for u in t.updates)


def test_user_exception_in_generation_is_recorded_and_reraised() -> None:
    client = FakeClient()
    tracer = LangfuseTracer(client)

    with (
        pytest.raises(TimeoutError),
        tracer.trace("t") as trace,
        trace.generation("llm", model="m", input="p"),
    ):
        raise TimeoutError("nim slow")

    gen_obs = client.traces[0].children[0]
    assert gen_obs.ended is not None
    assert gen_obs.ended["level"] == "ERROR"


def test_exploding_client_never_breaks_caller(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    tracer = LangfuseTracer(ExplodingClient())

    def run() -> int:
        with tracer.trace("triage", input={"a": 1}) as trace:
            assert trace.id is None
            assert trace.url is None
            with trace.span("rules.pre") as span:
                span.update(output=1)
                with span.span("nested") as inner:
                    inner.update(output=2)
            with trace.generation("llm", model="m", input="p") as gen:
                gen.update(output="x", level="WARNING", status_message="meh")
            trace.update(output=3)
        tracer.flush()
        return 42

    assert run() == 42
    assert run() == 42
    boom_logs = [r for r in caplog.records if "BoomError" in r.getMessage()]
    # logged once per exception type, not once per call
    assert len(boom_logs) == 1


def test_half_exploding_client_never_breaks_caller() -> None:
    tracer = LangfuseTracer(HalfExplodingClient())

    with tracer.trace("t") as trace:
        assert trace.url is None
        with trace.span("s") as span:
            span.update(output=1)
        with trace.generation("g", model="m", input="p") as gen:
            gen.update(output=2)
        trace.update(output=3)
    tracer.flush()


def test_user_exception_still_reraised_when_client_explodes() -> None:
    tracer = LangfuseTracer(HalfExplodingClient())
    with pytest.raises(KeyError), tracer.trace("t") as trace, trace.span("s"):
        raise KeyError("k")


def test_flush_tracer_flushes_cached_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    monkeypatch.setattr(tracing, "_make_langfuse_client", lambda **_: client)
    get_tracer(_settings(langfuse_public_key="pk", langfuse_secret_key=SecretStr("s")))
    tracing.flush_tracer()
    assert client.flushed == 1


def test_flush_tracer_without_instance_is_safe() -> None:
    tracing.flush_tracer()
