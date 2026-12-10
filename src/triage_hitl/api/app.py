"""FastAPI application. Routers live in `api/routes/`; each later task owns its router.

Startup (lifespan): JSON logging, SQLite tables, and one `TriagePipeline` on
`app.state.pipeline` (routes get it via `Depends(get_pipeline)`). A missing
`NVIDIA_API_KEY` does not stop startup; triage requests then return 503.
Shutdown: flush the tracer.
"""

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
    configure_logging()
    if getattr(app.state, "pipeline", None) is None:
        app.state.pipeline = build_pipeline(Settings())  # init_db runs inside
    try:
        yield
    finally:
        flush_tracer()


app = FastAPI(title="Triage-HITL", version="0.1.0", lifespan=lifespan)
app.include_router(health.router)
app.include_router(tickets.router)
app.include_router(review.router)
