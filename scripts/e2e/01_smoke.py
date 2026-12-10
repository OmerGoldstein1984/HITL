"""01 - Smoke: the stack is up and the API guards its edges.

Needs no NVIDIA key. Run after `docker compose up`:
    python scripts/e2e/01_smoke.py
"""

from __future__ import annotations

import sys

from _lib import Report, llm_available, new_id, request, require_app


def main() -> int:
    rep = Report("01 smoke: health, pages, input errors")
    require_app(rep)

    r = request("GET", "/health")
    rep.check(
        "S1",
        "health endpoint answers",
        r.status == 200 and r.json() == {"status": "ok"},
        '200 {"status": "ok"}',
        f"{r.status} {r.body}",
    )

    r = request("GET", "/review")
    rep.check(
        "S2",
        "review page renders (HTML)",
        r.status == 200 and "<html" in r.body.lower(),
        "200 + HTML",
        f"{r.status}, {len(r.body)} bytes",
    )

    r = request("GET", "/review/export.jsonl")
    rep.check(
        "S3",
        "label export answers (JSONL of human decisions)",
        r.status == 200,
        "200",
        f"{r.status}, {len(r.body.splitlines())} rows",
    )

    r = request("POST", "/tickets", json_body={"subject": "", "body": "x", "customer_id": "c"})
    rep.check(
        "S4", "empty subject is rejected before the AI runs", r.status == 422, "422", r.status
    )

    r = request("POST", "/tickets", json_body={"subject": "hi", "body": "x"})
    rep.check("S5", "missing customer_id is rejected", r.status == 422, "422", r.status)

    r = request(
        "POST",
        "/tickets",
        json_body={"subject": "hi", "body": "x", "customer_id": "c", "customer_tier": "platinum"},
    )
    rep.check("S6", "unknown customer tier is rejected", r.status == 422, "422", r.status)

    r = request("GET", f"/tickets/{new_id('NOPE')}")
    rep.check("S7", "unknown ticket id gives 404", r.status == 404, "404", r.status)

    r = request("POST", f"/review/{new_id('R')}/decision", json_body={"action": "accept"})
    rep.check("S8", "decision on unknown review id gives 404", r.status == 404, "404", r.status)

    r = request("POST", f"/review/{new_id('R')}/decision", json_body={"action": "approve"})
    rep.check("S9", "decision with a bad action gives 422", r.status == 422, "422", r.status)

    r = request(
        "POST",
        f"/review/{new_id('R')}/decision",
        json_body={"action": "correct", "severity": "sev9"},
    )
    rep.check("S10", "decision with a bad severity gives 422", r.status == 422, "422", r.status)

    has_llm = llm_available()
    rep.check(
        "S11",
        "LLM reachable (NVIDIA_API_KEY set)?",
        True,
        "201 = yes; 503 = no key, scripts 02 and 03 will skip",
        "yes" if has_llm else "no (503): set NVIDIA_API_KEY in .env, then docker compose up -d",
    )
    return rep.finish()


if __name__ == "__main__":
    sys.exit(main())
