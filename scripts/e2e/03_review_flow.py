"""03 - Human-in-the-loop: a risky ticket lands in the review queue, live on the
page (SSE), a human decides once, and the decision is exported as a label.

Needs NVIDIA_API_KEY.
    python scripts/e2e/03_review_flow.py
"""

from __future__ import annotations

import contextlib
import json
import queue
import sys
import threading
import urllib.request
from typing import Any

from _lib import (
    BASE_URL,
    Report,
    llm_available,
    request,
    require_app,
    short,
    triage,
    trigger_names,
)

SSE_WAIT_S = 30.0


def listen_sse(events: queue.Queue[tuple[str, dict[str, Any]]], ready: threading.Event) -> None:
    """Read /review/stream and put (event, data) pairs on the queue. Daemon thread."""
    req = urllib.request.Request(
        BASE_URL + "/review/stream", headers={"Accept": "text/event-stream"}
    )
    with urllib.request.urlopen(req, timeout=SSE_WAIT_S + 30) as resp:
        ready.set()
        event = ""
        for raw in resp:
            line = raw.decode().rstrip("\r\n")
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and event:
                with contextlib.suppress(json.JSONDecodeError):
                    events.put((event, json.loads(line.split(":", 1)[1].strip())))
            elif not line:
                event = ""


def wait_for_created(events: queue.Queue[tuple[str, dict[str, Any]]], ticket_id: str) -> str | None:
    """Review id of the `review.created` event for this ticket, or None on timeout."""
    try:
        while True:
            event, data = events.get(timeout=SSE_WAIT_S)
            if event == "review.created" and data["item"]["ticket"]["id"] == ticket_id:
                return str(data["item"]["id"])
    except queue.Empty:
        return None


def main() -> int:
    rep = Report("03 review: HITL queue, live page, decisions, export")
    require_app(rep)
    if not llm_available():
        rep.skip("H*", "all review cases", "POST /tickets returns 503: no NVIDIA_API_KEY")
        return rep.finish()

    events: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
    ready = threading.Event()
    threading.Thread(target=listen_sse, args=(events, ready), daemon=True).start()
    rep.check(
        "H1",
        "live stream /review/stream opens (SSE)",
        ready.wait(10),
        "connected within 10 s",
        "connected" if ready.is_set() else "no connection",
    )

    # A security ticket: the rule security-keywords always sends it to a human.
    tid, r = triage("Leaked keys", "Our API keys were leaked; possible unauthorized access.")
    o = r.json()
    rep.check(
        "H2",
        "risky ticket is held for a human, not paged",
        "rule" in trigger_names(o) and not o["paged"],
        "triggers include rule, paged=false",
        short(o),
    )

    review_id = wait_for_created(events, tid)
    rep.check(
        "H3",
        "review.created event reaches the page live, with the ticket",
        review_id is not None,
        f"event for ticket {tid} within {SSE_WAIT_S:.0f} s",
        review_id or "no event",
    )
    if review_id is None:
        return rep.finish()

    page = request("GET", "/review")
    rep.check(
        "H4",
        "review page lists the pending ticket",
        tid in page.body,
        f"page contains {tid}",
        "found" if tid in page.body else "missing",
    )

    # A human corrects the AI: different severity and category.
    r = request(
        "POST",
        f"/review/{review_id}/decision",
        json_body={
            "action": "correct",
            "severity": "sev2",
            "category": "security",
            "notes": "e2e: confirmed security incident",
            "reviewer": "e2e-bot",
        },
    )
    d = r.json().get("decision", {}) if r.status == 200 else {}
    rep.check(
        "H5",
        "human correction is saved (JSON API)",
        r.status == 200 and d.get("severity") == "sev2" and d.get("category") == "security",
        "200, severity=sev2, category=security",
        f"{r.status}, severity={d.get('severity')}, category={d.get('category')}, "
        f"accepted_ai={d.get('accepted_ai')}",
    )

    # Exactly one decision wins, even if a second reviewer clicks later.
    r = request("POST", f"/review/{review_id}/decision", json_body={"action": "accept"})
    rep.check(
        "H6",
        "second decision on the same review is refused",
        r.status == 409,
        "409 Conflict",
        r.status,
    )

    try:
        resolved = False
        while not resolved:
            event, data = events.get(timeout=10)
            resolved = event == "review.resolved" and data.get("review_id") == review_id
    except queue.Empty:
        resolved = False
    rep.check(
        "H7",
        "review.resolved event tells other open pages to drop the card",
        resolved,
        f"review.resolved for {review_id}",
        "seen" if resolved else "not seen",
    )

    export = request("GET", "/review/export.jsonl")
    rows = [json.loads(line) for line in export.body.splitlines() if line.strip()]
    row = next((x for x in rows if x.get("id") == tid), None)
    rep.check(
        "H8",
        "decision is exported as a labeled row (new eval data)",
        row is not None and row.get("expected_severity") == "sev2",
        f"row for {tid} with the human's severity sev2",
        json.dumps(row)[:200] if row else "no row",
    )

    # The page's own form: accept the AI answer, server answers 303 back to /review.
    tid2, r = triage("GDPR deletion", "A lawyer says we lost deleted data under GDPR.")
    review_id2 = wait_for_created(events, tid2)
    if review_id2 is None:
        rep.skip("H9", "accept via the HTML form", "ticket was not queued for review")
    else:
        r = request("POST", f"/review/{review_id2}/decision", form={"action": "accept"})
        location = r.headers.get("location") or r.headers.get("Location")
        rep.check(
            "H9",
            "accept via the HTML form redirects back to the queue",
            r.status == 303 and location == "/review",
            "303 -> /review",
            f"{r.status} -> {location}",
        )
    return rep.finish()


if __name__ == "__main__":
    sys.exit(main())
