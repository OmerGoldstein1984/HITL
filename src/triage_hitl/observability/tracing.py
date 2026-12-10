"""One tracing API over Langfuse v2, with a no-op fallback.

Langfuse errors never fail a triage: every SDK call goes through `_Guard`, which
swallows the error and logs it once per exception type. Exceptions raised by the
caller's own code inside a span are recorded (level ERROR) and re-raised.

Usage:
    tracer = get_tracer(settings)
    with tracer.trace("triage", input=ticket.model_dump(mode="json")) as trace:
        with trace.span("rules.pre", input=...) as span:
            span.update(output=...)
        with trace.generation("llm", model=..., input=messages) as gen:
            gen.update(output=raw, usage={"input": 10, "output": 20})
        trace.update(output=result.model_dump(mode="json"))
"""

from __future__ import annotations

import importlib
import logging
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Literal, Protocol

from triage_hitl.models import Settings

__all__ = [
    "GenerationHandle",
    "LangfuseTracer",
    "Level",
    "NoopTracer",
    "SpanHandle",
    "TraceHandle",
    "Tracer",
    "flush_tracer",
    "get_tracer",
    "reset_tracer",
]

log = logging.getLogger(__name__)

Level = Literal["DEBUG", "DEFAULT", "WARNING", "ERROR"]


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:1000]


def _clean(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


class _Guard:
    """Runs SDK calls; on failure returns None and logs once per exception type."""

    def __init__(self) -> None:
        self._seen: set[type[BaseException]] = set()
        self._lock = threading.Lock()

    def call(self, what: str, fn: Callable[..., Any], /, **kwargs: Any) -> Any:
        try:
            return fn(**kwargs)
        except Exception as exc:
            with self._lock:
                first = type(exc) not in self._seen
                self._seen.add(type(exc))
            if first:
                log.warning(
                    "Langfuse call %s failed (%s); tracing continues, "
                    "further %s errors are not logged",
                    what,
                    _describe(exc),
                    type(exc).__name__,
                )
            return None


# --- Handles -----------------------------------------------------------------
# A handle wraps one SDK object, or None in no-op mode or after an SDK failure.


class _Observation:
    def __init__(self, obs: Any, guard: _Guard) -> None:
        self._obs = obs
        self._guard = guard

    @property
    def id(self) -> str | None:
        """Langfuse id of this trace/observation; None in no-op mode."""
        if self._obs is None:
            return None
        value = self._guard.call("id", lambda: self._obs.id)
        return None if value is None else str(value)

    def _invoke(self, method: str, **kwargs: Any) -> Any:
        if self._obs is None:
            return None
        return self._guard.call(method, lambda **kw: getattr(self._obs, method)(**kw), **kwargs)

    def _child(self, method: str, **kwargs: Any) -> Any:
        return self._invoke(method, **_clean(**kwargs))

    @contextmanager
    def span(
        self,
        name: str,
        *,
        input: Any = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Iterator[SpanHandle]:
        """Child span. Ends on exit; a raised exception is recorded and re-raised."""
        handle = SpanHandle(
            self._child("span", name=name, input=input, metadata=metadata), self._guard
        )
        with _ending(handle):
            yield handle

    @contextmanager
    def generation(
        self,
        name: str,
        *,
        model: str,
        input: Any,
        model_parameters: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Iterator[GenerationHandle]:
        """Child LLM generation. Same exit semantics as `span`."""
        obs = self._child(
            "generation",
            name=name,
            model=model,
            input=input,
            model_parameters=dict(model_parameters) if model_parameters is not None else None,
            metadata=metadata,
        )
        handle = GenerationHandle(obs, self._guard)
        with _ending(handle):
            yield handle


class SpanHandle(_Observation):
    def update(
        self,
        *,
        output: Any = None,
        metadata: Mapping[str, Any] | None = None,
        level: Level | None = None,
        status_message: str | None = None,
    ) -> None:
        self._invoke(
            "update",
            **_clean(output=output, metadata=metadata, level=level, status_message=status_message),
        )

    def _end(self, **kwargs: Any) -> None:
        self._invoke("end", **_clean(**kwargs))


class GenerationHandle(SpanHandle):
    def update(
        self,
        *,
        output: Any = None,
        metadata: Mapping[str, Any] | None = None,
        usage: Mapping[str, int] | None = None,
        level: Level | None = None,
        status_message: str | None = None,
    ) -> None:
        """`usage` follows Langfuse v2: {"input": n, "output": n, "total": n}."""
        self._invoke(
            "update",
            **_clean(
                output=output,
                metadata=metadata,
                usage=dict(usage) if usage is not None else None,
                level=level,
                status_message=status_message,
            ),
        )


class TraceHandle(_Observation):
    @property
    def url(self) -> str | None:
        """Link to the trace in the Langfuse UI; None in no-op mode."""
        value = self._invoke("get_trace_url")
        return None if value is None else str(value)

    def update(
        self,
        *,
        output: Any = None,
        metadata: Mapping[str, Any] | None = None,
        tags: list[str] | None = None,
    ) -> None:
        self._invoke("update", **_clean(output=output, metadata=metadata, tags=tags))


@contextmanager
def _ending(handle: SpanHandle) -> Iterator[None]:
    try:
        yield
    except BaseException as exc:
        handle._end(level="ERROR", status_message=_describe(exc))
        raise
    else:
        handle._end()


# --- Tracers -----------------------------------------------------------------


class Tracer(Protocol):
    """What callers depend on. Both LangfuseTracer and NoopTracer satisfy it."""

    def trace(
        self,
        name: str,
        *,
        input: Any = None,
        metadata: Mapping[str, Any] | None = None,
        tags: list[str] | None = None,
    ) -> AbstractContextManager[TraceHandle]: ...

    def flush(self) -> None: ...


class LangfuseTracer:
    """Tracer backed by a Langfuse v2 client (or any object with the same methods)."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._guard = _Guard()

    @contextmanager
    def trace(
        self,
        name: str,
        *,
        input: Any = None,
        metadata: Mapping[str, Any] | None = None,
        tags: list[str] | None = None,
    ) -> Iterator[TraceHandle]:
        """One trace. A raised exception is noted in trace metadata and re-raised."""
        obs = self._guard.call(
            "trace",
            self._client.trace,
            **_clean(name=name, input=input, metadata=metadata, tags=tags),
        )
        handle = TraceHandle(obs, self._guard)
        try:
            yield handle
        except BaseException as exc:
            handle.update(metadata={"error": _describe(exc)})
            raise

    def flush(self) -> None:
        self._guard.call("flush", self._client.flush)


class NoopTracer:
    """Same interface as LangfuseTracer; records nothing."""

    def __init__(self) -> None:
        self._guard = _Guard()

    @contextmanager
    def trace(
        self,
        name: str,
        *,
        input: Any = None,
        metadata: Mapping[str, Any] | None = None,
        tags: list[str] | None = None,
    ) -> Iterator[TraceHandle]:
        yield TraceHandle(None, self._guard)

    def flush(self) -> None:
        return None


# --- Module-level instance ---------------------------------------------------

_tracer: Tracer | None = None
_tracer_lock = threading.Lock()


def _make_langfuse_client(*, public_key: str, secret_key: str, host: str | None) -> Any:
    """Build the real SDK client. Imported lazily; tests replace this function."""
    langfuse = importlib.import_module("langfuse")
    return langfuse.Langfuse(public_key=public_key, secret_key=secret_key, host=host)


def _build(settings: Settings) -> Tracer:
    if not settings.langfuse_enabled:
        log.warning("Langfuse keys not set; tracing is a no-op")
        return NoopTracer()
    assert settings.langfuse_public_key is not None
    assert settings.langfuse_secret_key is not None
    try:
        client = _make_langfuse_client(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key.get_secret_value(),
            host=settings.langfuse_host,
        )
    except Exception as exc:
        log.warning("Langfuse client init failed (%s); tracing is a no-op", _describe(exc))
        return NoopTracer()
    return LangfuseTracer(client)


def get_tracer(settings: Settings | None = None) -> Tracer:
    """Process-wide tracer. The first call decides Langfuse vs no-op."""
    global _tracer
    with _tracer_lock:
        if _tracer is None:
            _tracer = _build(settings if settings is not None else Settings())
        return _tracer


def flush_tracer() -> None:
    """Send buffered events. Call on shutdown (FastAPI lifespan, end of CLI run)."""
    tracer = _tracer
    if tracer is not None:
        tracer.flush()


def reset_tracer() -> None:
    """Drop the cached tracer (tests, or after changing settings)."""
    global _tracer
    with _tracer_lock:
        _tracer = None
