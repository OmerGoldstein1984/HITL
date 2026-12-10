"""Review queue page, decisions, SSE stream, and label export. Logic lives in
`hitl.service`; these routes only translate HTTP.

    GET  /review                  server-rendered page of pending items
    GET  /review/stream           SSE: review.created (full item) / review.resolved (ids)
    POST /review/{id}/decision    form (303 to /review) or JSON (decision JSON)
    GET  /review/export.jsonl     every decision as a `data/labeled.jsonl` row
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qsl

import jinja2
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError
from sse_starlette import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from triage_hitl.api.deps import get_pipeline
from triage_hitl.hitl.events import EventBus, get_bus
from triage_hitl.hitl.queue import ReviewQueue
from triage_hitl.hitl.service import (
    DecisionIn,
    ReviewAlreadyResolvedError,
    ReviewNotFoundError,
    ReviewService,
)
from triage_hitl.models import Category, ReviewDecision, ReviewItem, Severity
from triage_hitl.pipeline import TriagePipeline

router = APIRouter(prefix="/review", tags=["review"])

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(
    env=jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,  # ticket text is untrusted
        undefined=jinja2.StrictUndefined,
    )
)

SSE_PING_S = 15


def get_review_service(
    pipeline: Annotated[TriagePipeline, Depends(get_pipeline)],
) -> ReviewService:
    if pipeline.engine is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="review store disabled")
    return ReviewService(ReviewQueue(pipeline.engine), pipeline.enricher, pipeline.similar_k)


def get_event_bus() -> EventBus:
    return get_bus()


ServiceDep = Annotated[ReviewService, Depends(get_review_service)]
BusDep = Annotated[EventBus, Depends(get_event_bus)]


class DecisionOut(BaseModel):
    item: ReviewItem
    decision: ReviewDecision


@router.get("", response_class=HTMLResponse)
def review_page(request: Request, service: ServiceDep) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "views": service.pending(),
            "severities": list(Severity),
            "categories": list(Category),
        },
    )


@router.get("/stream")
async def review_stream(service: ServiceDep, bus: BusDep) -> EventSourceResponse:
    async def events() -> AsyncGenerator[dict[str, str]]:
        # aclosing: unsubscribe as soon as this generator is closed, not at GC.
        async with aclosing(service.stream(bus)) as stream:
            async for msg in stream:
                yield {"event": msg.event, "data": msg.data}

    return EventSourceResponse(events(), ping=SSE_PING_S)


@router.get("/export.jsonl")
def export_labels(service: ServiceDep) -> Response:
    return Response(
        service.export_jsonl(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="review_labels.jsonl"'},
    )


async def _read_decision(request: Request) -> tuple[DecisionIn, bool]:
    """Body as `DecisionIn` and whether it came as JSON. Form bodies are parsed by hand
    (url-encoded only), so no python-multipart dependency is needed."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    is_json = content_type == "application/json"
    raw: Any
    try:
        if is_json:
            raw = await request.json()
        else:
            raw = dict(parse_qsl((await request.body()).decode("utf-8"), keep_blank_values=True))
        return DecisionIn.model_validate(raw), is_json
    except ValidationError as exc:
        detail = json.loads(exc.json(include_url=False))
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail) from exc
    except ValueError as exc:  # bad JSON or bad encoding
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.post("/{review_id}/decision", response_model=None)
async def decide(review_id: str, request: Request, service: ServiceDep) -> Response | DecisionOut:
    """Resolve a review. 404 unknown id, 409 already resolved, 422 invalid body."""
    body, is_json = await _read_decision(request)
    try:
        resolved = await run_in_threadpool(service.decide, review_id, body)
    except ReviewNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"review {review_id} not found") from exc
    except ReviewAlreadyResolvedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if not is_json:
        return RedirectResponse("/review", status_code=status.HTTP_303_SEE_OTHER)
    return DecisionOut(item=resolved.item, decision=resolved.decision)
