"""Shared FastAPI dependencies."""

from __future__ import annotations

from fastapi import Request

from triage_hitl.pipeline import TriagePipeline, build_pipeline


def get_pipeline(request: Request) -> TriagePipeline:
    """The pipeline built at startup (lifespan)."""
    pipeline: TriagePipeline | None = getattr(request.app.state, "pipeline", None)
    if pipeline is None:
        pipeline = build_pipeline()
        request.app.state.pipeline = pipeline
    return pipeline
