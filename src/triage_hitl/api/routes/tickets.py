"""Ticket intake: `POST /tickets` triages a ticket, `GET /tickets/{id}` reads it back."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from triage_hitl.agent.client import NimConfigError
from triage_hitl.api.deps import get_pipeline
from triage_hitl.pipeline import PipelineOutcome, TicketIn, TriagePipeline
from triage_hitl.store import StoredTriage, get_customer, get_triage

router = APIRouter(prefix="/tickets", tags=["tickets"])

PipelineDep = Annotated[TriagePipeline, Depends(get_pipeline)]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_ticket(body: TicketIn, pipeline: PipelineDep) -> PipelineOutcome:
    """Triage one ticket. Missing `customer_tier` is looked up from the customer
    store, else `free`. 503 if the LLM is not configured."""
    tier = None
    if body.customer_tier is None and pipeline.engine is not None:
        customer = get_customer(pipeline.engine, body.customer_id)
        tier = customer.tier if customer else None
    try:
        return await pipeline.process(body.to_ticket(tier))
    except NimConfigError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/{ticket_id}")
def read_ticket(ticket_id: str, pipeline: PipelineDep) -> StoredTriage:
    """The stored ticket and its latest triage. 404 if unknown."""
    stored = get_triage(pipeline.engine, ticket_id) if pipeline.engine is not None else None
    if stored is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"ticket {ticket_id} not found")
    return stored
