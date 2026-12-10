"""SQLite store (SQLModel): customers, tickets, triage results, and resolved history.

Usage:
    engine = get_engine(settings)      # cached per database path
    init_db(engine)                    # create every table (idempotent)
    upsert_customer(engine, customer)  # idempotent by id
    add_history(engine, [past, ...])   # idempotent by id
    save_ticket(engine, ticket)
    save_triage(engine, result, trace_id=..., triggers=[...], paged=False)
    get_triage(engine, ticket_id)      # -> StoredTriage | None

Other modules may define their own `SQLModel, table=True` classes on the same engine
(for example `hitl/queue.py`'s `ReviewRow`). `SQLModel.metadata` is global, so a table
exists after `init_db` if its module was imported first. `init_db` imports every module
in `TABLE_MODULES` (skipping ones that do not exist yet) so callers need not care.

JSON columns hold `model_dump(mode="json")` of a Pydantic model and are read back with
`model_validate`, so callers only ever see typed models, never raw dicts.
"""

from __future__ import annotations

import importlib
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel
from pydantic import Field as PydanticField
from sqlalchemy import JSON, Column, Engine, func
from sqlmodel import Field, Session, SQLModel, create_engine, select

from triage_hitl.models import (
    Category,
    Customer,
    CustomerTier,
    Settings,
    Severity,
    Ticket,
    TriageResult,
    TriggerHit,
    utcnow,
)

__all__ = [
    "TABLE_MODULES",
    "CustomerRow",
    "HistoryRow",
    "HistoryTicket",
    "StoredTriage",
    "TicketRow",
    "TriageRow",
    "add_history",
    "count_history",
    "dispose_engines",
    "get_customer",
    "get_engine",
    "get_ticket",
    "get_triage",
    "init_db",
    "list_history",
    "save_ticket",
    "save_triage",
    "upsert_customer",
]

TABLE_MODULES: Final[tuple[str, ...]] = ("triage_hitl.hitl.queue",)
"""Modules that define extra tables; `init_db` imports them if they exist."""


def _aware(value: datetime) -> datetime:
    """SQLite drops tzinfo; every stored timestamp is UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# --- Tables ------------------------------------------------------------------


class CustomerRow(SQLModel, table=True):
    __tablename__ = "customers"

    id: str = Field(primary_key=True)
    name: str
    tier: CustomerTier

    def to_model(self) -> Customer:
        return Customer(id=self.id, name=self.name, tier=self.tier)


class TicketRow(SQLModel, table=True):
    __tablename__ = "tickets"

    id: str = Field(primary_key=True)
    customer_id: str = Field(index=True)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))  # Ticket JSON
    created_at: datetime = Field(default_factory=utcnow)

    def to_model(self) -> Ticket:
        return Ticket.model_validate(self.data)


class TriageRow(SQLModel, table=True):
    """Latest triage of a ticket. Re-processing a ticket replaces its row."""

    __tablename__ = "triages"

    ticket_id: str = Field(primary_key=True)
    result: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))  # TriageResult
    triggers: list[dict[str, Any]] = Field(sa_column=Column(JSON, nullable=False))
    paged: bool = False
    trace_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class HistoryRow(SQLModel, table=True):
    """A resolved past ticket, used by enrichment."""

    __tablename__ = "history"

    id: str = Field(primary_key=True)
    customer_id: str = Field(index=True)
    subject: str
    body: str
    severity: Severity
    category: Category
    team: str
    resolution_summary: str | None = None
    resolved_at: datetime = Field(default_factory=utcnow)


# --- Typed views -------------------------------------------------------------


class HistoryTicket(BaseModel):
    """A resolved past ticket (one line of `data/seed/history.jsonl`)."""

    id: str
    customer_id: str
    subject: str
    body: str
    severity: Severity
    category: Category
    team: str
    resolution_summary: str | None = None
    resolved_at: datetime = PydanticField(default_factory=utcnow)


class StoredTriage(BaseModel):
    """What `GET /tickets/{id}` returns: the ticket and its latest triage."""

    ticket: Ticket | None
    result: TriageResult
    triggers: list[TriggerHit]
    paged: bool
    trace_id: str | None
    created_at: datetime


# --- Engine ------------------------------------------------------------------

_engines: dict[str, Engine] = {}
_engines_lock = threading.Lock()


def get_engine(settings: Settings | None = None, *, path: Path | None = None) -> Engine:
    """Engine for `path` (default `settings.db_path`), cached per resolved path.

    Creates the parent directory. `check_same_thread=False` so FastAPI's threadpool
    and the event loop can share it.
    """
    db_path = path if path is not None else (settings or Settings()).db_path
    key = str(Path(db_path).resolve())
    with _engines_lock:
        engine = _engines.get(key)
        if engine is None:
            Path(key).parent.mkdir(parents=True, exist_ok=True)
            engine = create_engine(f"sqlite:///{key}", connect_args={"check_same_thread": False})
            _engines[key] = engine
        return engine


def dispose_engines() -> None:
    """Close and forget every cached engine (tests, shutdown)."""
    with _engines_lock:
        for engine in _engines.values():
            engine.dispose()
        _engines.clear()


def init_db(engine: Engine) -> None:
    """Create all tables. Imports `TABLE_MODULES` first; safe to call repeatedly."""
    for name in TABLE_MODULES:
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            parent = name.rpartition(".")[0]
            if exc.name not in {name, parent}:
                raise
    SQLModel.metadata.create_all(engine)


# --- Customers -----------------------------------------------------------------


def upsert_customer(engine: Engine, customer: Customer) -> None:
    """Insert or replace a customer by id."""
    with Session(engine) as session:
        session.merge(CustomerRow(id=customer.id, name=customer.name, tier=customer.tier))
        session.commit()


def get_customer(engine: Engine, customer_id: str) -> Customer | None:
    with Session(engine) as session:
        row = session.get(CustomerRow, customer_id)
        return row.to_model() if row else None


# --- Tickets and triage ----------------------------------------------------------


def save_ticket(engine: Engine, ticket: Ticket) -> None:
    """Insert or replace a ticket by id."""
    with Session(engine) as session:
        session.merge(
            TicketRow(
                id=ticket.id,
                customer_id=ticket.customer_id,
                data=ticket.model_dump(mode="json"),
                created_at=ticket.created_at,
            )
        )
        session.commit()


def get_ticket(engine: Engine, ticket_id: str) -> Ticket | None:
    with Session(engine) as session:
        row = session.get(TicketRow, ticket_id)
        return row.to_model() if row else None


def save_triage(
    engine: Engine,
    result: TriageResult,
    *,
    trace_id: str | None = None,
    triggers: Iterable[TriggerHit] = (),
    paged: bool = False,
) -> None:
    """Insert or replace the triage of `result.ticket_id`."""
    with Session(engine) as session:
        session.merge(
            TriageRow(
                ticket_id=result.ticket_id,
                result=result.model_dump(mode="json"),
                triggers=[t.model_dump(mode="json") for t in triggers],
                paged=paged,
                trace_id=trace_id,
                created_at=utcnow(),
            )
        )
        session.commit()


def get_triage(engine: Engine, ticket_id: str) -> StoredTriage | None:
    with Session(engine) as session:
        row = session.get(TriageRow, ticket_id)
        if row is None:
            return None
        ticket_row = session.get(TicketRow, ticket_id)
        return StoredTriage(
            ticket=ticket_row.to_model() if ticket_row else None,
            result=TriageResult.model_validate(row.result),
            triggers=[TriggerHit.model_validate(t) for t in row.triggers],
            paged=row.paged,
            trace_id=row.trace_id,
            created_at=_aware(row.created_at),
        )


# --- History -------------------------------------------------------------------


def add_history(engine: Engine, items: Iterable[HistoryTicket]) -> int:
    """Insert or replace resolved tickets by id. Returns how many were written."""
    count = 0
    with Session(engine) as session:
        for item in items:
            session.merge(HistoryRow(**item.model_dump()))
            count += 1
        session.commit()
    return count


def list_history(engine: Engine, limit: int | None = None) -> list[HistoryTicket]:
    """Resolved tickets, newest first."""
    with Session(engine) as session:
        query = select(HistoryRow).order_by(HistoryRow.resolved_at.desc(), HistoryRow.id)  # type: ignore[attr-defined]
        if limit is not None:
            query = query.limit(limit)
        rows = session.exec(query).all()
        return [
            HistoryTicket.model_validate(
                {**row.model_dump(), "resolved_at": _aware(row.resolved_at)}
            )
            for row in rows
        ]


def count_history(engine: Engine) -> int:
    with Session(engine) as session:
        return int(session.exec(select(func.count()).select_from(HistoryRow)).one())
