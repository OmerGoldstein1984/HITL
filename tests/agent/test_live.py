"""Live NIM test. Opt-in: `uv run pytest -m live tests/agent`. Needs NVIDIA_API_KEY."""

from __future__ import annotations

import os
import time

import pytest

from triage_hitl.agent import TriageAgent
from triage_hitl.models import CustomerTier, Settings, Severity, Ticket

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("NVIDIA_API_KEY"), reason="NVIDIA_API_KEY not set"),
]


async def test_obvious_outage_is_sev1_or_sev2() -> None:
    ticket = Ticket(
        id="LIVE-1",
        customer_id="C-ENT-1",
        customer_tier=CustomerTier.ENTERPRISE,
        subject="URGENT: entire platform down, all API requests failing with 503",
        body=(
            "Since 09:12 UTC every request to your API returns 503 and the web dashboard "
            "will not load for any of our 4,000 users. Our checkout is completely stopped "
            "and we are losing orders every minute. Please escalate immediately."
        ),
    )
    agent = TriageAgent(None, Settings())

    started = time.perf_counter()
    result = await agent.classify(ticket)
    latency = time.perf_counter() - started

    print(
        f"\nlive NIM: severity={result.severity.value} category={result.category.value} "
        f"team={result.team} confidence={result.confidence:.2f} "
        f"needs_human={result.needs_human} reason={result.needs_human_reason} "
        f"latency={latency:.2f}s"
    )
    assert result.needs_human_reason is None or not result.needs_human_reason.startswith(
        ("invalid_output", "llm_error")
    ), result.rationale
    assert result.severity in (Severity.SEV1, Severity.SEV2)
