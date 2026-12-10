"""Shared FastAPI dependencies. Separate from `app.py` so routers can import them
without a circular import. Tests override with `app.dependency_overrides[get_pipeline]`."""

from __future__ import annotations

from fastapi import Request

from triage_hitl.pipeline import TriagePipeline, build_pipeline


def get_pipeline(request: Request) -> TriagePipeline:
    """The pipeline built at startup (lifespan). Built lazily if the lifespan did not
    run (for example a `TestClient` used without `with`)."""
    pipeline: TriagePipeline | None = getattr(request.app.state, "pipeline", None)
    if pipeline is None:
        pipeline = build_pipeline()
        request.app.state.pipeline = pipeline
    return pipeline
