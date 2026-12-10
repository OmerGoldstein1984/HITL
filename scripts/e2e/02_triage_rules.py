"""02 - Triage + rules: each case sends one ticket and checks what the rules force.

The AI answer can vary, so these checks only assert what the rules make certain
(rules.yaml), and print the AI part for you to read. Needs NVIDIA_API_KEY.
Case T5 also needs the seed data:  docker compose exec app triage seed

    python scripts/e2e/02_triage_rules.py
"""

from __future__ import annotations

import sys

from _lib import Report, llm_available, request, require_app, short, triage, trigger_names


def main() -> int:
    rep = Report("02 triage: AI + rules + paging")
    require_app(rep)
    if not llm_available():
        rep.skip("T*", "all triage cases", "POST /tickets returns 503: no NVIDIA_API_KEY")
        return rep.finish()

    # T1 - outage words set a SEV1 floor --------------------------------------
    tid, r = triage("Site is down", "Our whole site is down, every user gets 500 errors.")
    o = r.json()
    res = o["result"]
    rep.check(
        "T1",
        "outage words -> SEV1 floor (rule outage-keywords)",
        res["severity"] == "sev1" and "outage-keywords" in res["applied_rules"],
        "severity=sev1, rules include outage-keywords",
        short(o),
    )
    # Paging is only allowed when nothing asks for a human.
    rep.check(
        "T1b",
        "SEV1 pages only when no review trigger fired",
        o["paged"] == (not o["triggers"]),
        "paged=true if triggers empty, else paged=false",
        short(o),
    )

    # T2 - noise words cap at SEV4 -------------------------------------------
    _, r = triage("How do I change my avatar?", "How do I change my profile picture?")
    o = r.json()
    res = o["result"]
    rep.check(
        "T2",
        "question words -> capped at SEV4, never paged (rule noise-patterns)",
        res["severity"] == "sev4" and "noise-patterns" in res["applied_rules"] and not o["paged"],
        "severity=sev4, rules include noise-patterns, paged=false",
        short(o),
    )

    # T3 - enterprise floor beats the noise cap ------------------------------
    _, r = triage(
        "Password reset",
        "How do I do a password reset for my admin user?",
        customer_id="cus_e2e_ent",
        tier="enterprise",
    )
    o = r.json()
    res = o["result"]
    rep.check(
        "T3",
        "enterprise floor SEV3 beats noise cap SEV4 (conflict is recorded)",
        res["severity"] == "sev3" and "conflict:floor_over_cap" in res["applied_rules"],
        "severity=sev3, rules include conflict:floor_over_cap",
        short(o),
    )

    # T4 - enterprise SEV1 must be confirmed by a human ----------------------
    _, r = triage(
        "Dashboard outage",
        "Outage: data not loading for all our analysts.",
        customer_id="cus_e2e_ent",
        tier="enterprise",
    )
    o = r.json()
    res = o["result"]
    rep.check(
        "T4",
        "enterprise + SEV1 -> human must confirm, NOT paged",
        res["severity"] == "sev1" and "rule" in trigger_names(o) and not o["paged"],
        "severity=sev1, triggers include rule, paged=false",
        short(o),
    )

    # T5 - tier looked up from the seeded customer ---------------------------
    _, r = triage(
        "How do I export?", "How do I export a CSV report?", customer_id="cus_001", tier=None
    )
    o = r.json()
    res = o["result"]
    rep.check(
        "T5",
        "no tier sent -> looked up from DB (cus_001 is enterprise) -> SEV3",
        res["severity"] == "sev3" and "enterprise-tier" in res["applied_rules"],
        "severity=sev3 via enterprise-tier (sev4 means seed not loaded)",
        short(o),
    )

    # T6 - security words always go to a human ------------------------------
    _, r = triage("Possible breach", "We saw unauthorized access to an admin account.")
    o = r.json()
    rep.check(
        "T6",
        "security words -> review (rule security-keywords), NOT paged",
        "security-keywords" in o["result"]["applied_rules"]
        and "rule" in trigger_names(o)
        and not o["paged"],
        "rules include security-keywords, triggers include rule, paged=false",
        short(o),
    )

    # T7 - data loss / legal words always go to a human ----------------------
    _, r = triage("GDPR request", "Our lawyer asks about a GDPR data loss incident.")
    o = r.json()
    rep.check(
        "T7",
        "data loss / legal words -> review (rule data-loss-legal)",
        "data-loss-legal" in o["result"]["applied_rules"] and "rule" in trigger_names(o),
        "rules include data-loss-legal, triggers include rule",
        short(o),
    )

    # T8 - keywords match whole words only -----------------------------------
    _, r = triage("Slow downloads", "Downloads of invoices are a bit slow today.")
    o = r.json()
    rep.check(
        "T8",
        "'Downloads' does not match the keyword 'down' (whole words only)",
        "outage-keywords" not in o["result"]["applied_rules"],
        "rules do NOT include outage-keywords",
        short(o),
    )

    # T9 - the stored triage matches what POST returned ----------------------
    r = request("GET", f"/tickets/{tid}")
    stored = r.json() if r.status == 200 else {}
    rep.check(
        "T9",
        "GET /tickets/{id} returns the stored triage of T1",
        r.status == 200 and stored["result"]["severity"] == "sev1",
        "200, severity=sev1",
        f"{r.status}, severity={stored.get('result', {}).get('severity')}",
    )

    return rep.finish()


if __name__ == "__main__":
    sys.exit(main())
