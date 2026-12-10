"""`simulate()`: rate parsing, posting the demo stream to the API, error handling."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import typer
from fastapi.testclient import TestClient

from triage_hitl.agent import TriageContext
from triage_hitl.api.app import app
from triage_hitl.api.deps import get_pipeline
from triage_hitl.models import Category, Settings, Severity, Ticket, TriageResult
from triage_hitl.observability import NoopTracer, TraceHandle
from triage_hitl.pipeline import build_pipeline
from triage_hitl.seed import commands
from triage_hitl.store import dispose_engines

STREAM = Path(__file__).resolve().parents[2] / "data" / "seed" / "stream.jsonl"

# --- rate parsing ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("rate", "interval"),
    [
        ("1/s", 1.0),
        ("2/s", 0.5),
        ("0.5/s", 2.0),
        ("30/m", 2.0),
        ("120/min", 0.5),
        ("3600/h", 1.0),
        (" 4 / s ", 0.25),
    ],
)
def test_parse_rate(rate: str, interval: float) -> None:
    assert commands.parse_rate(rate) == pytest.approx(interval)


@pytest.mark.parametrize("rate", ["", "fast", "1", "1/d", "0/s", "-1/s", "/s", "1/s/s", "nan/s"])
def test_parse_rate_rejects_bad_input(rate: str) -> None:
    with pytest.raises(ValueError, match="rate"):
        commands.parse_rate(rate)


def test_simulate_bad_rate_exits_nonzero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(typer.Exit) as info:
        commands.simulate(rate="fast", limit=1, url="http://x")
    assert info.value.exit_code == 2
    assert "rate" in capsys.readouterr().err


# --- against the real FastAPI app with a fake agent ---------------------------------


class FakeAgent:
    def __init__(self) -> None:
        self.tickets: list[Ticket] = []

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        self.tickets.append(ticket)
        return TriageResult(
            ticket_id=ticket.id,
            severity=Severity.SEV3,
            category=Category.BUG,
            team="platform",
            summary=ticket.subject[:100],
            confidence=0.9,
            rationale="fake",
        )


@pytest.fixture
def agent() -> FakeAgent:
    return FakeAgent()


@pytest.fixture
def client(tmp_path: Path, agent: FakeAgent) -> Iterator[TestClient]:
    settings = Settings(_env_file=None, db_path=tmp_path / "sim.db")  # type: ignore[call-arg]
    pipeline = build_pipeline(settings, agent=agent, tracer=NoopTracer(), hooks=[])
    app.dependency_overrides[get_pipeline] = lambda: pipeline
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        dispose_engines()


def test_simulate_posts_limit_rows_at_rate(
    client: TestClient, agent: FakeAgent, capsys: pytest.CaptureFixture[str]
) -> None:
    sleeps: list[float] = []
    summary = commands.simulate(
        rate="2/s", limit=3, url="http://testserver", client=client, sleep=sleeps.append
    )
    rows = [json.loads(line) for line in STREAM.read_text("utf-8").splitlines()][:3]

    assert [t.id for t in agent.tickets] == [r["id"] for r in rows]
    assert all(t.source == "simulator" for t in agent.tickets)
    assert sleeps == [0.5, 0.5]  # between posts, not after the last
    assert (summary.sent, summary.ok, summary.failed) == (3, 3, 0)
    out = capsys.readouterr().out
    for row in rows:
        assert row["id"] in out
    assert "201" in out and "sev" in out
    assert "3 sent, 3 ok, 0 failed" in out


def test_simulate_whole_stream_once_without_limit(client: TestClient, agent: FakeAgent) -> None:
    summary = commands.simulate(
        rate="100/s", limit=None, url="http://testserver", client=client, sleep=lambda _: None
    )
    total = sum(1 for line in STREAM.read_text("utf-8").splitlines() if line.strip())
    assert summary.sent == summary.ok == total == len(agent.tickets)


def test_simulate_strips_private_fields_before_posting() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"status": "ok"})
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json=_outcome(paged=True))

    with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://t") as c:
        summary = commands.simulate(
            rate="1/s", limit=2, url="http://t", client=c, sleep=lambda _: None
        )
    assert len(bodies) == 2
    assert all(not any(k.startswith("_") for k in b) for b in bodies)
    assert summary.paged == 2


def _outcome(*, paged: bool = False, triggers: tuple[str, ...] = ()) -> dict[str, object]:
    return {
        "result": {"severity": "sev1", "category": "outage", "team": "platform"},
        "triggers": [{"trigger": t, "reason": "r"} for t in triggers],
        "paged": paged,
    }


def test_simulate_continues_past_http_errors(capsys: pytest.CaptureFixture[str]) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.method == "GET":
            return httpx.Response(200, json={"status": "ok"})
        calls += 1
        if calls == 1:
            return httpx.Response(503, json={"detail": "NVIDIA_API_KEY is not set"})
        if calls == 2:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(201, json=_outcome(triggers=("rule",)))

    with (
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://t") as c,
        pytest.raises(typer.Exit) as info,
    ):
        commands.simulate(rate="1/s", limit=4, url="http://t", client=c, sleep=lambda _: None)
    assert info.value.exit_code == 1
    assert calls == 4
    captured = capsys.readouterr()
    assert "503" in captured.out and "NVIDIA_API_KEY" in captured.out
    assert "ReadTimeout" in captured.out
    assert "rule" in captured.out
    assert "4 sent, 2 ok, 2 failed" in captured.out


def test_simulate_unreachable_server_exits_nonzero(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with (
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://t") as c,
        pytest.raises(typer.Exit) as info,
    ):
        commands.simulate(rate="1/s", limit=1, url="http://t", client=c, sleep=lambda _: None)
    assert info.value.exit_code == 1
    assert "cannot reach" in capsys.readouterr().err


def test_simulate_unreachable_real_url_exits_nonzero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(typer.Exit) as info:
        commands.simulate(rate="1/s", limit=1, url="http://127.0.0.1:9", sleep=lambda _: None)
    assert info.value.exit_code == 1


def test_simulate_rejects_negative_limit(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(typer.Exit) as info:
        commands.simulate(rate="1/s", limit=-1, url="http://t")
    assert info.value.exit_code == 2
