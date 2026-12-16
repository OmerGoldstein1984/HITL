"""`triage seed` and `triage simulate`."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, NamedTuple

import httpx
import typer
from pydantic import ValidationError

from triage_hitl.models import Customer, Settings
from triage_hitl.store import (
    HistoryTicket,
    add_history,
    count_history,
    get_customer,
    get_engine,
    init_db,
    upsert_customer,
)

__all__ = [
    "DATA_DIR_ENV",
    "SeedCounts",
    "SeedDataError",
    "SimulateSummary",
    "load_customers",
    "load_history",
    "load_stream",
    "parse_rate",
    "resolve_data_dir",
    "seed",
    "simulate",
    "strip_private",
]

DATA_DIR_ENV: Final = "TRIAGE_DATA_DIR"
_REPO_DATA: Final = Path(__file__).resolve().parents[3] / "data"
_RATE_RE: Final = re.compile(r"^\s*(\d+(?:\.\d+)?|\.\d+)\s*/\s*(s|sec|m|min|h|hr)\s*$")
_UNIT_SECONDS: Final = {"s": 1.0, "sec": 1.0, "m": 60.0, "min": 60.0, "h": 3600.0, "hr": 3600.0}
_TIMEOUT_S: Final = 60.0


class SeedDataError(RuntimeError):
    """Seed data directory or files are missing or invalid."""


def resolve_data_dir() -> Path:
    """The directory that holds `seed/`."""
    env = os.environ.get(DATA_DIR_ENV)
    if env:
        path = Path(env)
        if not (path / "seed").is_dir():
            raise SeedDataError(f"{DATA_DIR_ENV}={env} has no seed/ directory")
        return path
    for candidate in (Path.cwd() / "data", _REPO_DATA):
        if (candidate / "seed").is_dir():
            return candidate
    raise SeedDataError(
        f"seed data not found: looked in ./data/seed and {_REPO_DATA / 'seed'}; "
        f"set {DATA_DIR_ENV} to the directory that contains seed/"
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise SeedDataError(f"missing seed file: {path}")
    rows: list[dict[str, Any]] = []
    for n, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise SeedDataError(f"{path}:{n}: invalid JSON: {exc.msg}") from exc
    return rows


def load_customers(seed_dir: Path) -> list[Customer]:
    path = seed_dir / "customers.json"
    if not path.is_file():
        raise SeedDataError(f"missing seed file: {path}")
    try:
        return [Customer.model_validate(c) for c in json.loads(path.read_text("utf-8"))]
    except (json.JSONDecodeError, ValidationError) as exc:
        raise SeedDataError(f"{path}: invalid customers: {exc}") from exc


def load_history(seed_dir: Path) -> list[HistoryTicket]:
    path = seed_dir / "history.jsonl"
    rows = _read_jsonl(path)
    try:
        return [HistoryTicket.model_validate(r) for r in rows]
    except ValidationError as exc:
        raise SeedDataError(f"{path}: invalid history row: {exc}") from exc


def load_stream(seed_dir: Path) -> list[dict[str, Any]]:
    """Raw stream rows, `_expect` included (see `strip_private`)."""
    return _read_jsonl(seed_dir / "stream.jsonl")


def strip_private(row: dict[str, Any]) -> dict[str, Any]:
    """Drop documentation-only keys (`_expect`, ...) so the row is a `TicketIn` body."""
    return {k: v for k, v in row.items() if not k.startswith("_")}


class SeedCounts(NamedTuple):
    customers: int
    new_customers: int
    history: int
    new_history: int


def _fail(message: str, code: int = 1) -> typer.Exit:
    print(f"error: {message}", file=sys.stderr)
    return typer.Exit(code=code)


def seed(*, data_dir: Path | None = None, settings: Settings | None = None) -> SeedCounts:
    """Load demo customers and resolved ticket history into SQLite."""
    try:
        seed_dir = (data_dir or resolve_data_dir()) / "seed"
        customers = load_customers(seed_dir)
        history = load_history(seed_dir)
    except SeedDataError as exc:
        raise _fail(str(exc)) from exc

    settings = settings or Settings()
    engine = get_engine(settings)
    init_db(engine)

    new_customers = sum(1 for c in customers if get_customer(engine, c.id) is None)
    for customer in customers:
        upsert_customer(engine, customer)
    before = count_history(engine)
    add_history(engine, history)
    total = count_history(engine)

    counts = SeedCounts(
        customers=len(customers),
        new_customers=new_customers,
        history=len(history),
        new_history=total - before,
    )
    print(f"seed data: {seed_dir}")
    print(f"database:  {settings.db_path}")
    print(f"customers: {counts.customers} in file, {counts.new_customers} new")
    print(f"history:   {counts.history} in file, {counts.new_history} new ({total} in db)")
    return counts


def parse_rate(rate: str) -> float:
    """`"2/s"`, `"30/m"`, `"0.5/s"`, `"3600/h"` -> seconds between tickets."""
    match = _RATE_RE.match(rate)
    if match is None:
        raise ValueError(f"invalid rate {rate!r}: expected N/s, N/m or N/h, e.g. 1/s or 30/m")
    count = float(match.group(1))
    if not math.isfinite(count) or count <= 0:
        raise ValueError(f"invalid rate {rate!r}: N must be greater than 0")
    return _UNIT_SECONDS[match.group(2)] / count


class SimulateSummary(NamedTuple):
    sent: int
    ok: int
    failed: int
    paged: int
    review: int


def _describe(resp: httpx.Response) -> tuple[bool, bool, bool, str]:
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code != 201 or not isinstance(data, dict):
        detail = data.get("detail") if isinstance(data, dict) else resp.text[:200]
        return False, False, False, f"error: {detail}"
    result = data.get("result") or {}
    triggers = [t.get("trigger", "?") for t in data.get("triggers") or []]
    paged = bool(data.get("paged"))
    detail = (
        f"{result.get('severity', '?'):<5} {result.get('category', '?'):<15} "
        f"{result.get('team', '?'):<9} triggers={','.join(triggers) or '-'} "
        f"paged={'yes' if paged else 'no'}"
    )
    return True, paged, bool(triggers), detail


def simulate(
    rate: str = "1/s",
    limit: int | None = None,
    url: str = "http://localhost:8000",
    *,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    data_dir: Path | None = None,
) -> SimulateSummary:
    """POST each demo stream row to {url}/tickets at a fixed rate, like live traffic."""
    try:
        interval = parse_rate(rate)
    except ValueError as exc:
        raise _fail(str(exc), code=2) from exc
    if limit is not None and limit < 0:
        raise _fail(f"invalid limit {limit}: must be 0 or more", code=2)
    try:
        rows = load_stream((data_dir or resolve_data_dir()) / "seed")
    except SeedDataError as exc:
        raise _fail(str(exc)) from exc
    if limit is not None:
        rows = rows[:limit]

    own_client = client is None
    http = client or httpx.Client(base_url=url.rstrip("/"), timeout=_TIMEOUT_S)
    try:
        try:
            http.get("/health")
        except httpx.TransportError as exc:
            raise _fail(f"cannot reach {url}: {type(exc).__name__}: {exc}") from exc

        print(f"posting {len(rows)} tickets to {url}/tickets at {rate}")
        sent = ok = paged = review = 0
        for i, row in enumerate(rows):
            if i:
                sleep(interval)
            ticket_id = row.get("id", "?")
            sent += 1
            try:
                resp = http.post("/tickets", json=strip_private(row))
            except httpx.HTTPError as exc:
                print(f"{ticket_id:<11} ---  error: {type(exc).__name__}: {exc}")
                continue
            good, was_paged, needs_review, detail = _describe(resp)
            ok += good
            paged += was_paged
            review += needs_review
            print(f"{ticket_id:<11} {resp.status_code}  {detail}")
    finally:
        if own_client:
            http.close()

    summary = SimulateSummary(sent=sent, ok=ok, failed=sent - ok, paged=paged, review=review)
    print(
        f"done: {summary.sent} sent, {summary.ok} ok, {summary.failed} failed, "
        f"{summary.paged} paged, {summary.review} sent to review"
    )
    if summary.failed:
        raise typer.Exit(code=1)
    return summary
