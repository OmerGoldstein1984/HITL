"""FastAPI app: ticket intake, live review page (SSE), and health check."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from triage_hitl.api.deps import get_pipeline
from triage_hitl.api.routes import health, review, tickets
from triage_hitl.models import Settings
from triage_hitl.observability import configure_logging, flush_tracer
from triage_hitl.pipeline import build_pipeline

__all__ = ["app", "get_pipeline", "lifespan"]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Build the pipeline once at startup; flush traces on shutdown."""
    configure_logging()
    if getattr(app.state, "pipeline", None) is None:
        app.state.pipeline = build_pipeline(Settings())
    try:
        yield
    finally:
        flush_tracer()


app = FastAPI(title="Triage-HITL", version="0.1.0", lifespan=lifespan)
app.include_router(health.router)
app.include_router(tickets.router)
app.include_router(review.router)
