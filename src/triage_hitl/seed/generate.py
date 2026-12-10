"""Deterministic generator for the synthetic seed files in `data/seed/`.

    uv run python -m triage_hitl.seed.generate [OUT_DIR]   # default: <repo>/data/seed

Writes `customers.json`, `history.jsonl` and `stream.jsonl`. Same output on every run
(fixed RNG seed, fixed dates), so the committed files can be regenerated and diffed.
All companies, people and incidents are invented.
"""

from __future__ import annotations

import json
import random
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

RNG_SEED: Final = 9
DEFAULT_OUT: Final = Path(__file__).resolve().parents[3] / "data" / "seed"

# --- customers -----------------------------------------------------------------------

CUSTOMERS: Final[list[tuple[str, str, str]]] = [
    ("cus_001", "Halcyon Freight Systems", "enterprise"),
    ("cus_002", "Brightwater Analytics", "enterprise"),
    ("cus_003", "Tamarack Health Network", "enterprise"),
    ("cus_004", "Veridian Retail Group", "enterprise"),
    ("cus_005", "Orbisant Logistics", "enterprise"),
    ("cus_006", "Kestrelmoor Bank", "enterprise"),
    ("cus_007", "Quillfeather Labs", "pro"),
    ("cus_008", "Copperline Media", "pro"),
    ("cus_009", "Ninefold Robotics", "pro"),
    ("cus_010", "Saltmarsh Studios", "pro"),
    ("cus_011", "Pinecrest Learning", "pro"),
    ("cus_012", "Lumen and Lark Outfitters", "pro"),
    ("cus_013", "Driftwood Dental Clinics", "pro"),
    ("cus_014", "Mossgate Bakery", "free"),
    ("cus_015", "Tinker Owl Games", "free"),
    ("cus_016", "Juniper Hollow Farm", "free"),
    ("cus_017", "Redfern Tutoring", "free"),
    ("cus_018", "Glasswing Photography", "free"),
    ("cus_019", "Bramblebrook Co-op", "free"),
    ("cus_020", "Zephyrine Yoga Studio", "free"),
]
TIER: Final = {cid: tier for cid, _, tier in CUSTOMERS}
ENTERPRISE: Final = [c for c, _, t in CUSTOMERS if t == "enterprise"]
PAYING: Final = [c for c, _, t in CUSTOMERS if t != "free"]
ALL: Final = [c for c, _, _ in CUSTOMERS]

# --- history: recurring scenarios ---------------------------------------------------


@dataclass(frozen=True)
class Scenario:
    """A recurring kind of ticket. `count` rows rotate through the text variants."""

    category: str
    team: str
    severity: str
    count: int
    subjects: tuple[str, ...]
    bodies: tuple[str, ...]
    resolutions: tuple[str, ...]
    customers: tuple[str, ...] = tuple(ALL)


SCENARIOS: Final[list[Scenario]] = [
    # ---- sev1 singles
    Scenario(
        "security",
        "security",
        "sev1",
        2,
        (
            "Production API key exposed in a public repository",
            "Secret key committed to public GitHub repo",
        ),
        (
            "Our intern pushed a config file with a live secret key to a public repo. It was "
            "public for about 3 hours before we noticed. We see API calls from IPs we do not "
            "recognize.",
            "A scanner flagged our production key in a public repository. Logs show requests "
            "from unknown addresses listing our customer records.",
        ),
        (
            "Key revoked and rotated within 10 minutes. Security reviewed access logs; 214 "
            "record reads from unknown IPs, customer notified per incident policy.",
        ),
        customers=tuple(PAYING),
    ),
    Scenario(
        "outage",
        "platform",
        "sev1",
        2,
        ("Mobile app crashes on launch for everyone", "iOS app crashes immediately on open"),
        (
            "After this morning's release every user on iOS sees the app close right after the "
            "splash screen. Android looks fine. Our field staff cannot work.",
        ),
        (
            "Bad feature flag payload in release 7.4.0 crashed the iOS client; flag rolled back "
            "and hotfix 7.4.1 shipped.",
        ),
    ),
    # ---- sev2
    Scenario(
        "performance",
        "platform",
        "sev2",
        4,
        (
            "Dashboard takes over a minute to load",
            "Very slow dashboards across workspace",
            "Analytics dashboard timing out",
        ),
        (
            "Every dashboard in our workspace takes 60-90 seconds to render since yesterday. "
            "About 80 users are affected and the team has stopped using it.",
            "Dashboards load extremely slowly and some panels time out entirely. Started after "
            "your maintenance window.",
        ),
        (
            "Query planner regression after index rebuild; indexes re-analyzed, p95 load time back "
            "under 2s.",
            "Hot shard rebalanced and cache warmed; dashboard latency back to normal.",
        ),
    ),
    Scenario(
        "account_access",
        "identity",
        "sev2",
        4,
        ("MFA codes not arriving by SMS", "Two-factor SMS codes delayed for all users"),
        (
            "None of our users receive the SMS verification code, so nobody can finish signing "
            "in. Authenticator app users are fine.",
            "SMS codes arrive 20+ minutes late or never. Half the team is locked out of the "
            "app this morning.",
        ),
        (
            "Upstream SMS provider degraded in two regions; traffic failed over to the secondary "
            "provider.",
        ),
    ),
    Scenario(
        "bug",
        "platform",
        "sev2",
        5,
        ("Bulk update endpoint silently skips records", "Batch API drops items over 500"),
        (
            "Bulk update calls with more than 500 items return 200 but only the first 500 are "
            "applied. Our nightly sync depends on this and is now incorrect.",
        ),
        (
            "Pagination bug in batch handler fixed in API 2024-11 patch; affected customers "
            "advised to re-run the sync.",
        ),
        customers=tuple(PAYING),
    ),
    Scenario(
        "security",
        "security",
        "sev2",
        3,
        ("Vulnerability report: stored XSS in comments", "Security disclosure: XSS in notes"),
        (
            "While testing our integration we found that HTML in ticket comments is rendered "
            "without escaping. A script tag runs for every viewer. Proof of concept attached.",
        ),
        (
            "Confirmed and fixed output escaping in the comments renderer; reporter credited, "
            "no evidence of exploitation.",
        ),
    ),
    Scenario(
        "billing",
        "payments",
        "sev2",
        3,
        ("Invoices not generated this month", "No invoice for November"),
        (
            "We have not received our monthly invoice and our finance team cannot close the "
            "month. Payment portal also shows no invoice.",
        ),
        (
            "Invoice job failed on a currency rounding error for EUR accounts; job fixed and "
            "invoices re-issued.",
        ),
        customers=tuple(PAYING),
    ),
    # ---- sev3
    Scenario(
        "bug",
        "data",
        "sev3",
        9,
        (
            "CSV import fails on files with semicolons",
            "Import rejects European CSV format",
            "Large CSV import stops at row 10,000",
        ),
        (
            "Our CSV uses semicolons as separators and the import wizard puts everything into "
            "one column. Workaround is converting by hand.",
            "Imports over 10,000 rows stop with a generic error. Smaller files work.",
            "The importer rejects dates in DD/MM/YYYY format and marks every row invalid.",
        ),
        (
            "Delimiter auto-detection added to the importer.",
            "Raised row limit and added chunked import; customer re-ran successfully.",
            "Date format option added to import settings; customer guided to use it.",
        ),
    ),
    Scenario(
        "bug",
        "data",
        "sev3",
        6,
        ("Report totals use wrong timezone", "Daily report off by one day"),
        (
            "The daily revenue report groups orders by UTC instead of our account timezone, so "
            "late evening orders land on the next day.",
        ),
        ("Report now respects account timezone setting; historical reports regenerated.",),
    ),
    Scenario(
        "bug",
        "platform",
        "sev3",
        8,
        (
            "Webhook retries send duplicate events",
            "Same webhook delivered three times",
            "Webhook signature check fails intermittently",
        ),
        (
            "We receive the same order.created webhook two or three times with identical ids. "
            "We dedupe on our side but it is noisy.",
            "About 1 in 50 webhook deliveries fail our signature verification. Retrying the same "
            "payload works.",
        ),
        (
            "Retry logic fixed to stop after a 2xx response; event ids are stable so dedupe is "
            "safe.",
            "Signature computed over re-serialized body; now computed over raw bytes.",
        ),
    ),
    Scenario(
        "bug",
        "support",
        "sev3",
        6,
        ("Typo and broken link in onboarding email", "Email template shows raw placeholder"),
        (
            "The welcome email shows {{first_name}} instead of the name and the help link "
            "returns 404.",
            "Our onboarding emails have a broken help center link.",
        ),
        ("Template variable fixed and help link updated.",),
    ),
    Scenario(
        "performance",
        "data",
        "sev3",
        7,
        (
            "Scheduled export takes hours",
            "Analytics export slower than usual",
            "Report generation slow for large date ranges",
        ),
        (
            "Our weekly export used to finish in 10 minutes, now it takes 3 hours. Not "
            "blocking, but our Monday meeting relies on it.",
            "Reports over a 12 month range take several minutes to generate.",
        ),
        (
            "Export moved to the new batch queue; runtime back to 12 minutes.",
            "Added pre-aggregation for long ranges; reports now under 20s.",
        ),
    ),
    Scenario(
        "performance",
        "platform",
        "sev3",
        6,
        ("Search is slow for some queries", "Autocomplete lags in the editor"),
        (
            "Searching with wildcards takes 8-10 seconds. Normal searches are fine.",
            "Typing in the editor has a noticeable delay when autocomplete is on.",
        ),
        (
            "Wildcard queries routed to the dedicated search pool.",
            "Debounce added to autocomplete requests in web client 5.12.",
        ),
    ),
    Scenario(
        "billing",
        "payments",
        "sev3",
        9,
        (
            "Charged after downgrading plan",
            "Invoice shows wrong seat count",
            "Refund for duplicate annual payment",
        ),
        (
            "We downgraded to the Starter plan last week but were still charged the Business "
            "price this cycle.",
            "Our invoice bills 45 seats but we only have 32 active users.",
            "We paid the annual renewal twice by mistake, once by card and once by wire. "
            "Please refund one of them.",
        ),
        (
            "Proration error corrected and difference credited to account.",
            "Deactivated users were still counted; seat count corrected and credit issued.",
            "Duplicate payment refunded to the card; confirmation sent to finance contact.",
        ),
        customers=tuple(PAYING),
    ),
    Scenario(
        "account_access",
        "identity",
        "sev3",
        9,
        ("User stuck in invite loop", "Cannot remove former employee", "Role change not applied"),
        (
            "A new teammate clicks the invite link and gets sent back to the invite page "
            "every time.",
            "An admin cannot remove a former employee's account; the delete button is greyed out.",
            "We changed a user from Viewer to Editor but they still cannot edit.",
        ),
        (
            "Expired invite token cached in browser; resent invite and fixed cache headers.",
            "User was the owner of a shared project; ownership transferred, then removed.",
            "Permission cache now invalidated on role change.",
        ),
    ),
    Scenario(
        "security",
        "security",
        "sev3",
        5,
        ("Suspicious login alert from another country", "Unrecognized login notification"),
        (
            "One of our users got a login alert from a country none of us are in. Password "
            "was changed already. Can you check?",
        ),
        ("Login came from the user's own VPN exit node; no further action, MFA recommended.",),
    ),
    Scenario(
        "data_loss",
        "data",
        "sev3",
        4,
        ("A few comments missing after edit", "Draft lost after browser crash"),
        (
            "Two comments on a ticket disappeared after a colleague edited the ticket at the "
            "same time.",
            "I lost a long draft when my browser crashed. Is there any autosave copy?",
        ),
        (
            "Concurrent edit overwrote comments; restored from revision history and fixed "
            "merge logic.",
            "Draft restored from local autosave; explained autosave interval.",
        ),
    ),
    Scenario(
        "other",
        "platform",
        "sev3",
        4,
        ("Status page not updated during incident", "Maintenance notice arrived late"),
        (
            "Your status page said all systems operational while we had errors for an hour.",
            "We got the maintenance email after the maintenance had already started.",
        ),
        (
            "Status page automation fixed to post when error budget alarms fire.",
            "Notification scheduler timezone bug fixed.",
        ),
    ),
    # ---- sev4
    Scenario(
        "how_to",
        "support",
        "sev4",
        14,
        (
            "How do I export a report to CSV?",
            "How to add a custom field",
            "Where do I change the workspace logo?",
            "How do I set up a recurring report?",
            "Question about API pagination",
        ),
        (
            "I want to share last month's numbers with my accountant. How do I export them?",
            "We need a 'Region' field on contacts. Is that possible?",
            "Looking for the setting to upload our logo for the customer portal.",
            "Can I have a report emailed to me every Monday?",
            "What is the max page size for the list endpoint and how do cursors work?",
        ),
        (
            "Pointed customer to Reports > Export docs article.",
            "Walked through Settings > Custom fields.",
            "Shared help center link for branding settings.",
            "Explained scheduled reports; customer set one up.",
            "Linked API pagination docs; max page size is 200.",
        ),
    ),
    Scenario(
        "how_to",
        "identity",
        "sev4",
        10,
        ("Password reset", "How do I reset my password?", "Change email on my account"),
        (
            "I forgot my password and the reset link expired. Can you send a new one?",
            "I need a password reset, I changed phones and lost my password manager.",
            "I want to log in with my new work email address instead.",
        ),
        (
            "Sent fresh password reset link.",
            "User verified identity and completed reset.",
            "Explained profile email change flow.",
        ),
    ),
    Scenario(
        "how_to",
        "data",
        "sev4",
        6,
        ("How to connect our data warehouse", "Can I schedule an export to S3?"),
        (
            "We want to sync daily into our warehouse. Which connector should we use?",
            "Is there a way to push exports to our own storage bucket on a schedule?",
        ),
        ("Shared warehouse connector setup guide.", "Explained scheduled export destinations."),
    ),
    Scenario(
        "feature_request",
        "support",
        "sev4",
        13,
        (
            "Feature request: dark mode",
            "Please add Slack notifications",
            "Feature request: bulk tag editing",
            "Would love a Gantt view",
            "Suggestion: keyboard shortcuts",
        ),
        (
            "Our team works late and would love a dark theme.",
            "It would be great to get a Slack message when a report finishes.",
            "Editing tags one by one is slow; bulk editing would save us hours.",
            "A timeline or Gantt view for projects would help our planning.",
            "Power users on our team want keyboard shortcuts for common actions.",
        ),
        (
            "Logged on the public roadmap; customer subscribed for updates.",
            "Added vote to existing feature request.",
            "Shared workaround and logged request with product.",
        ),
    ),
    Scenario(
        "billing",
        "payments",
        "sev4",
        9,
        (
            "Question about annual billing",
            "Can we pay by invoice?",
            "Need a VAT number on our invoices",
        ),
        (
            "Is there a discount if we switch from monthly to annual?",
            "Our procurement team prefers paying by bank transfer against an invoice.",
            "Please add our VAT number to future invoices.",
        ),
        (
            "Explained annual discount and switched plan on request.",
            "Enabled invoice billing for the account.",
            "VAT number added; future invoices updated.",
        ),
    ),
    Scenario(
        "other",
        "support",
        "sev4",
        8,
        ("Thanks for the quick help!", "Partnership inquiry", "Unsubscribe me from newsletter"),
        (
            "Just wanted to say thanks, the fix works great.",
            "We run an agency and would like to discuss a reseller partnership.",
            "Please stop sending me marketing emails.",
        ),
        (
            "No action needed; closed.",
            "Forwarded to partnerships team.",
            "Unsubscribed from marketing list.",
        ),
    ),
    Scenario(
        "other",
        "security",
        "sev4",
        5,
        (
            "Request for SOC 2 report",
            "Security questionnaire for procurement",
            "Do you sign a DPA?",
        ),
        (
            "Our vendor review needs your latest SOC 2 Type II report.",
            "Our procurement team sent a 120 question security questionnaire.",
            "Legal asked whether you sign a data processing agreement.",
        ),
        (
            "Shared SOC 2 report under NDA via trust portal.",
            "Completed questionnaire from the standard answer library.",
            "Sent standard DPA for signature.",
        ),
        customers=tuple(PAYING),
    ),
    Scenario(
        "feature_request",
        "data",
        "sev4",
        4,
        ("Feature request: export to Parquet", "Add more chart types to reports"),
        (
            "We would like Parquet as an export format for our analytics pipeline.",
            "Stacked area charts in reports would make our quarterly review easier.",
        ),
        ("Logged request with the data product team.",),
    ),
    Scenario(
        "feature_request",
        "identity",
        "sev4",
        3,
        ("Support for SCIM provisioning", "Allow passkeys for login"),
        (
            "We'd like users to be provisioned automatically from our identity provider.",
            "Would you support passkeys as a login option?",
        ),
        ("Logged request; SCIM is on the roadmap for enterprise plans.",),
    ),
]

# --- history: incident clusters (near-duplicates of one incident) --------------------


@dataclass(frozen=True)
class Cluster:
    """One real incident reported by several customers the same day."""

    day: str
    category: str
    team: str
    severity: str
    reports: tuple[tuple[str, str], ...]
    resolution: str


CLUSTERS: Final[list[Cluster]] = [
    Cluster(
        "2026-07-14",
        "outage",
        "platform",
        "sev1",
        (
            (
                "API down in EU region",
                "All API calls from our EU servers fail with 502 since "
                "09:40 UTC. Our app is unusable for European customers.",
            ),
            (
                "Getting 502 errors on every request",
                "Every request to the API returns 502 Bad Gateway. Started a few minutes ago.",
            ),
            (
                "Service outage?",
                "Our integration stopped working completely, all requests "
                "time out or return 502. Is there an outage?",
            ),
            ("EU API not responding", "Nothing works from Frankfurt. US endpoint seems ok."),
            (
                "Production integration broken - 502s",
                "Checkout depends on your API and it has been returning 502 for 15 minutes.",
            ),
            (
                "App completely down for our users",
                "Customers cannot load anything in the app. Error says bad gateway.",
            ),
        ),
        "EU load balancer pool exhausted after a bad config push; config rolled back at 10:22 "
        "UTC and capacity added. Postmortem PM-0714 published.",
    ),
    Cluster(
        "2026-08-21",
        "account_access",
        "identity",
        "sev1",
        (
            (
                "SSO login failing for all users",
                "Since this morning nobody in our company can "
                "sign in with SSO. The IdP redirect returns an invalid signature error.",
            ),
            (
                "Cannot log in with Okta",
                "SAML login fails with 'signature validation failed'. "
                "Password login is disabled for us, so we are locked out.",
            ),
            (
                "Everyone locked out - SAML error",
                "Our whole support team cannot log in. SAML response rejected.",
            ),
            (
                "SSO broken after your update",
                "Login through our identity provider stopped "
                "working right after your release notes email.",
            ),
        ),
        "Certificate rotation dropped the previous signing cert from the trust store; both "
        "certs restored and rotation runbook fixed.",
    ),
    Cluster(
        "2026-09-03",
        "data_loss",
        "data",
        "sev1",
        (
            (
                "Records disappeared after sync",
                "After last night's CRM sync about 3,000 contacts are gone from our account.",
            ),
            (
                "Data missing after integration ran",
                "Half our deals vanished after the scheduled sync. Nobody deleted them manually.",
            ),
            (
                "Sync wiped our contacts",
                "The two-way sync removed contacts instead of "
                "updating them. We need them back urgently.",
            ),
        ),
        "Sync treated an empty upstream page as deletions; deletes halted, all records "
        "restored from point-in-time backup, guard added for empty pages.",
    ),
    Cluster(
        "2026-09-18",
        "performance",
        "platform",
        "sev2",
        (
            (
                "Webhooks delayed by 30+ minutes",
                "Order webhooks arrive 30-45 minutes late. Our fulfilment is waiting on them.",
            ),
            (
                "Webhook delivery lagging",
                "Events show in the dashboard but webhooks reach us much later than usual.",
            ),
            ("Slow webhooks today", "Webhooks are very delayed today, our automations are behind."),
            (
                "Event delivery backlog?",
                "Are you having webhook delays? We see a big gap between event time and delivery.",
            ),
            ("Webhooks very late", "Payment webhooks are 40 minutes behind real time."),
        ),
        "Webhook queue consumers crashed on a malformed event; poison message skipped, "
        "consumers scaled, backlog drained by 14:10 UTC.",
    ),
    Cluster(
        "2026-10-02",
        "billing",
        "payments",
        "sev2",
        (
            (
                "Charged twice this month",
                "Our card was charged twice for the October subscription.",
            ),
            ("Duplicate charge on our card", "We see two identical charges from you today."),
            ("Double billing", "Finance noticed a double charge for our plan renewal."),
            ("Two payments taken", "You took the monthly payment twice. Please refund one."),
            (
                "Billed twice for subscription",
                "Our bank statement shows the same charge twice on Oct 1.",
            ),
        ),
        "Payment retry job re-ran successful charges after a provider timeout; duplicates "
        "refunded automatically and idempotency keys enforced.",
    ),
    Cluster(
        "2026-10-27",
        "bug",
        "data",
        "sev2",
        (
            (
                "Exports stuck in 'processing'",
                "All our exports have been stuck in processing for hours.",
            ),
            (
                "Export never finishes",
                "I started an export this morning and it still says processing.",
            ),
            ("Cannot download reports", "Report downloads hang forever. Tried several browsers."),
            ("Export queue stuck?", "None of our scheduled exports ran today."),
        ),
        "Export workers blocked on an expired storage credential; credential rotated and "
        "stuck jobs re-queued.",
    ),
    Cluster(
        "2026-11-12",
        "performance",
        "data",
        "sev3",
        (
            (
                "Reports a bit slow today",
                "Reports take 20-30 seconds today instead of a few seconds.",
            ),
            ("Slow analytics page", "Analytics page is slower than usual this afternoon."),
            ("Report loading slowly", "Loading the sales report takes noticeably longer today."),
        ),
        "Analytics replica lagging during reindex; reindex throttled and finished overnight.",
    ),
]


# --- builders ------------------------------------------------------------------------


def _ts(day: datetime, rng: random.Random) -> str:
    stamp = day + timedelta(hours=rng.randint(7, 20), minutes=rng.randint(0, 59))
    return stamp.isoformat().replace("+00:00", "Z")


def build_customers() -> list[dict[str, Any]]:
    return [{"id": cid, "name": name, "tier": tier} for cid, name, tier in CUSTOMERS]


def build_history(rng: random.Random) -> list[dict[str, Any]]:
    start = datetime(2026, 5, 1, tzinfo=UTC)
    rows: list[dict[str, Any]] = []
    for sc in SCENARIOS:
        for i in range(sc.count):
            day = start + timedelta(days=rng.randint(0, 190))
            rows.append(
                {
                    "customer_id": rng.choice(sc.customers),
                    "subject": sc.subjects[i % len(sc.subjects)],
                    "body": sc.bodies[i % len(sc.bodies)],
                    "severity": sc.severity,
                    "category": sc.category,
                    "team": sc.team,
                    "resolution_summary": sc.resolutions[i % len(sc.resolutions)],
                    "resolved_at": _ts(day, rng),
                }
            )
    for cl in CLUSTERS:
        day = datetime.fromisoformat(cl.day).replace(tzinfo=UTC)
        reporters = rng.sample(ALL, len(cl.reports))
        for (subject, body), cid in zip(cl.reports, reporters, strict=True):
            rows.append(
                {
                    "customer_id": cid,
                    "subject": subject,
                    "body": body,
                    "severity": cl.severity,
                    "category": cl.category,
                    "team": cl.team,
                    "resolution_summary": cl.resolution,
                    "resolved_at": _ts(day, rng),
                }
            )
    rows.sort(key=lambda r: (r["resolved_at"], r["subject"]))
    return [{"id": f"hist_{n:04d}", **row} for n, row in enumerate(rows, start=1)]


# --- stream: demo tickets, one deliberate HITL scenario each --------------------------

OUTAGE, NOISE, SECURITY, LEGAL, ENT_SEV1, ENT_TIER = (
    "outage-keywords",
    "noise-patterns",
    "security-keywords",
    "data-loss-legal",
    "enterprise-sev1-confirm",
    "enterprise-tier",
)

# (customer_id, subject, body, expected triggers, should page, rules expected, note)
StreamSpec = tuple[str, str, str, list[str], bool, list[str], str]

STREAM: Final[list[StreamSpec]] = [
    (
        "cus_007",
        "Checkout API returning 500 errors",
        "Since 14:05 UTC every POST to /v2/checkout fails with 500 errors. Our storefront cannot "
        "take any orders. Example request ids: req_8f2a, req_91bc.",
        [],
        True,
        [OUTAGE],
        "clear outage, pro tier: should page",
    ),
    (
        "cus_015",
        "How do I export a report to CSV?",
        "I want to send last month's numbers to my accountant. Where is the export button?",
        [],
        False,
        [NOISE],
        "noise: how-to",
    ),
    (
        "cus_002",
        "Production API down for all our users",
        "Our production integration is down. Every call times out and 2,000 of our staff cannot "
        "work. This started 10 minutes ago.",
        ["rule"],
        False,
        [OUTAGE, ENT_TIER, ENT_SEV1],
        "enterprise + outage: SEV1 needs human confirmation",
    ),
    (
        "cus_018",
        "It's broken",
        "Not working again. Please fix ASAP.",
        ["ai_flagged", "low_confidence"],
        False,
        [],
        "missing info: no product area or impact",
    ),
    (
        "cus_009",
        "Possible breach of our admin account",
        "We see logins to our admin account from an IP in a country we have no staff in, and two "
        "API keys were created that nobody here recognizes.",
        ["rule"],
        False,
        [SECURITY],
        "security keyword: breach",
    ),
    (
        "cus_016",
        "Docs link is down",
        "Small thing: the link to the old v1 API docs in your footer seems to be down. Not urgent "
        "at all, just letting you know.",
        ["disagreement"],
        False,
        [OUTAGE],
        "outage keyword with trivial content: floor SEV1 vs AI SEV4",
    ),
    (
        "cus_017",
        "Password reset",
        "I need a password reset, I lost access to my old phone and password manager.",
        [],
        False,
        [NOISE],
        "noise: password reset",
    ),
    (
        "cus_011",
        "Webhooks stopped firing",
        "No webhooks have reached our endpoint for 40 minutes. Events show in your dashboard. "
        "Our order fulfilment for all customers is stalled.",
        [],
        True,
        [],
        "major degradation, no keyword: SEV2 should page",
    ),
    (
        "cus_003",
        "GDPR erasure request for a patient",
        "Under GDPR Article 17 we need all personal data for one patient erased from your "
        "systems and written confirmation within 30 days.",
        ["rule"],
        False,
        [ENT_TIER, LEGAL],
        "legal keyword: gdpr",
    ),
    (
        "cus_012",
        "How to stop every API request from failing?",
        "Since 08:00 every API request from all our apps fails with a timeout and checkout is "
        "completely broken for all of our customers. We are losing sales every minute.",
        ["disagreement"],
        False,
        [NOISE],
        "noise phrase on a real outage: cap SEV4 vs AI SEV1",
    ),
    (
        "cus_014",
        "Feature request: dark mode",
        "Our team works late and would love a dark theme for the editor.",
        [],
        False,
        [NOISE],
        "noise: feature request",
    ),
    (
        "cus_008",
        "Numbers don't match",
        "The totals in yesterday's report are different from what we see in our own system. "
        "Not sure if this is on our side or yours.",
        ["ai_flagged", "low_confidence"],
        False,
        [],
        "ambiguous: could be our bug or theirs",
    ),
    (
        "cus_005",
        "500 errors on every endpoint",
        "All endpoints return 500 errors for our tenant since the 11:00 deploy. Warehouse "
        "scanners across 14 sites are offline.",
        ["rule"],
        False,
        [OUTAGE, ENT_TIER, ENT_SEV1],
        "enterprise + outage",
    ),
    (
        "cus_010",
        "Unauthorized access to a shared project",
        "A former contractor still has unauthorized access to one of our projects even though "
        "we removed them last month. They edited a file yesterday.",
        ["rule"],
        False,
        [SECURITY],
        "security keyword: unauthorized access",
    ),
    (
        "cus_007",
        "Deleted data after the sync job",
        "Your nightly sync deleted data from our account: about 1,200 contacts are gone and "
        "nobody here removed them.",
        ["rule"],
        False,
        [LEGAL],
        "data loss keyword: deleted data",
    ),
    (
        "cus_019",
        "Thanks for the quick fix!",
        "Just wanted to say thanks, the import works great now.",
        [],
        False,
        [],
        "noise: feedback",
    ),
    (
        "cus_013",
        "Users cannot log in",
        "Since 09:30 none of our 60 users can sign in. Every login attempt shows 'unexpected "
        "error' and our clinics cannot see appointments.",
        [],
        True,
        [OUTAGE],
        "clear login outage: should page",
    ),
    (
        "cus_020",
        "Urgent!!!",
        "Call me back right away.",
        ["ai_flagged", "low_confidence"],
        False,
        [],
        "missing info",
    ),
    (
        "cus_006",
        "Lawyer asking about the March incident",
        "Our lawyer wants a written summary of the March incident and the data involved before "
        "our board meeting on Friday.",
        ["rule"],
        False,
        [ENT_TIER, LEGAL],
        "legal keyword: lawyer",
    ),
    (
        "cus_015",
        "Colleague can't log in, how do I help her?",
        "One of my colleagues can't log in because she forgot her password. How do I send her a "
        "new reset email?",
        ["disagreement"],
        False,
        [OUTAGE, NOISE],
        "outage keyword on a password question: floor vs AI",
    ),
    (
        "cus_009",
        "API latency over 30 seconds",
        "Every API call takes 30+ seconds since 13:00 UTC. Our robots fall back to manual mode "
        "and the production line has slowed to a crawl.",
        [],
        True,
        [],
        "major latency, no keyword: SEV2 should page",
    ),
    (
        "cus_014",
        "Some customers seeing errors",
        "A few of our customers mentioned errors today. Not sure which ones or when.",
        ["ai_flagged", "low_confidence"],
        False,
        [],
        "missing info: scope unknown",
    ),
    (
        "cus_004",
        "Card data possibly leaked",
        "A security researcher emailed us claiming our checkout page leaked card numbers through "
        "your embedded widget. We have not verified it yet.",
        ["rule"],
        False,
        [ENT_TIER, SECURITY],
        "security keyword: leaked",
    ),
    (
        "cus_011",
        "Question about annual billing",
        "Is there a discount if we move from monthly to annual billing?",
        [],
        False,
        [],
        "noise: billing question",
    ),
    (
        "cus_010",
        "Feature request: please fix payments failing for everyone",
        "Since this morning every card payment at our checkout is declined, for every customer, "
        "with a generic error. Nothing changed on our side.",
        ["disagreement"],
        False,
        [NOISE],
        "noise phrase on a real payments outage: cap vs AI",
    ),
    (
        "cus_001",
        "Full outage in EU region",
        "We are seeing a full outage of the app for all our EU depots. Drivers cannot load routes.",
        ["rule"],
        False,
        [OUTAGE, ENT_TIER, ENT_SEV1],
        "enterprise + outage",
    ),
    (
        "cus_008",
        "Intermittent upload failures",
        "Maybe one in ten uploads fails for us. Could be our office network, we also changed "
        "firewalls this week.",
        ["low_confidence"],
        False,
        [],
        "mixed signals: maybe their network",
    ),
    (
        "cus_016",
        "How to add a teammate",
        "How to invite my business partner to the workspace?",
        [],
        False,
        [NOISE],
        "noise: how-to",
    ),
    (
        "cus_012",
        "Status page showed an outage banner",
        "Your status page briefly showed an outage banner yesterday for about a minute. "
        "Everything worked fine for us. Just curious what happened.",
        ["disagreement"],
        False,
        [OUTAGE],
        "outage keyword, no impact: floor SEV1 vs AI SEV4",
    ),
    (
        "cus_002",
        "Vulnerability report from our pentest",
        "Our annual penetration test found a vulnerability: the export endpoint returns other "
        "tenants' file names when given a crafted id.",
        ["rule"],
        False,
        [ENT_TIER, SECURITY],
        "security keyword: vulnerability",
    ),
    (
        "cus_017",
        "Lost my draft",
        "My long essay draft vanished when I refreshed. Is there a backup somewhere?",
        ["low_confidence"],
        False,
        [],
        "single-user loss, unclear if product bug",
    ),
    (
        "cus_009",
        "Data loss after workspace migration",
        "After you migrated our workspace to the new region, three months of sensor history is "
        "missing. This is a data loss we cannot recover on our side.",
        ["rule"],
        False,
        [LEGAL],
        "data loss keyword",
    ),
    (
        "cus_018",
        "Data not loading in any project",
        "Every project shows a spinner and data not loading since about 10:15. Same on all "
        "laptops and phones in our studio.",
        [],
        True,
        [OUTAGE],
        "clear outage: should page",
    ),
    (
        "cus_020",
        "Weird behavior after update",
        "Since your update yesterday things feel different and some buttons moved. Something "
        "might be off but I can't say exactly what.",
        ["ai_flagged", "low_confidence"],
        False,
        [],
        "vague: no concrete failure",
    ),
    (
        "cus_003",
        "Clinicians cannot log in",
        "None of our clinicians can log in at four hospitals. They cannot log in through SSO or "
        "password. Patient schedules are inaccessible.",
        ["rule"],
        False,
        [OUTAGE, ENT_TIER, ENT_SEV1],
        "enterprise + outage (cannot log in)",
    ),
    (
        "cus_019",
        "Feature request: Slack notifications",
        "Feature request: send a Slack message when a weekly report is ready.",
        [],
        False,
        [NOISE],
        "noise: feature request",
    ),
    (
        "cus_013",
        "How do I restore our workspace? All projects gone",
        "All 300 projects in our workspace disappeared overnight. Nobody on our team removed "
        "them and we need them for clinic billing today.",
        ["disagreement"],
        False,
        [NOISE],
        "noise phrase on a severe data loss: cap vs AI",
    ),
    (
        "cus_007",
        "Charged twice?",
        "I think we may have been charged twice, or maybe one is a pre-authorization. The "
        "dashboard also showed an error once.",
        ["low_confidence"],
        False,
        [],
        "mixed signals: billing vs bug",
    ),
    (
        "cus_004",
        "Lawsuit threat from a shopper",
        "A shopper is threatening a lawsuit because your widget showed her order history to "
        "another account. We need your logs.",
        ["rule"],
        False,
        [ENT_TIER, LEGAL],
        "legal keyword: lawsuit",
    ),
    (
        "cus_010",
        "Site unreachable for all visitors",
        "Our hosted portal is site unreachable from every network we tried, DNS resolves but "
        "the connection is refused. All visitors affected.",
        [],
        True,
        [OUTAGE],
        "clear outage: should page",
    ),
    (
        "cus_014",
        "Can't find the logo setting",
        "Where do I change the logo shown on our booking page?",
        [],
        False,
        [],
        "noise: settings question",
    ),
    (
        "cus_006",
        "Report totals look off for some branches",
        "A couple of branch reports disagree with the general ledger. Could be our upload or "
        "your aggregation, we have not checked yet.",
        ["ai_flagged", "low_confidence"],
        False,
        [ENT_TIER],
        "enterprise, ambiguous",
    ),
    (
        "cus_011",
        "Slow sometimes",
        "The app is sometimes slow. Not always.",
        ["low_confidence"],
        False,
        [],
        "missing info",
    ),
    (
        "cus_005",
        "Request for SOC 2 report",
        "Our vendor review needs your latest SOC 2 Type II report.",
        [],
        False,
        [ENT_TIER],
        "enterprise noise: tier floor SEV3, AI likely SEV3/4",
    ),
    (
        "cus_015",
        "Login page down? Just me?",
        "The login page did not open once this morning but worked on refresh. Probably my wifi.",
        ["disagreement"],
        False,
        [OUTAGE],
        "outage keyword, one-off for one user",
    ),
    (
        "cus_008",
        "All dashboards return 500 errors",
        "Every dashboard returns 500 errors for our whole company since 15:20 UTC. Nothing loads.",
        [],
        True,
        [OUTAGE],
        "clear outage: should page",
    ),
    (
        "cus_017",
        "Unsubscribe me",
        "Please stop sending me marketing emails.",
        [],
        False,
        [],
        "noise: other",
    ),
    (
        "cus_001",
        "Outage plus possible breach",
        "During today's outage our logs show a burst of logins from unknown IPs. Could be a "
        "breach, could be retries. Please investigate both.",
        ["rule"],
        False,
        [OUTAGE, ENT_TIER, ENT_SEV1, SECURITY],
        "enterprise outage and security keyword together",
    ),
]


def build_stream() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for n, (cid, subject, body, triggers, page, rules, note) in enumerate(STREAM, start=1):
        rows.append(
            {
                "id": f"stream_{n:03d}",
                "customer_id": cid,
                "customer_tier": TIER[cid],
                "subject": subject,
                "body": body,
                "source": "simulator",
                "_expect": {"triggers": triggers, "page": page, "rules": rules, "note": note},
            }
        )
    return rows


# --- main ------------------------------------------------------------------------------


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8", newline="\n")


def generate(out_dir: Path = DEFAULT_OUT) -> dict[str, int]:
    """Write the three seed files into `out_dir`. Returns row counts per file."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(RNG_SEED)
    customers = build_customers()
    history = build_history(rng)
    stream = build_stream()
    (out_dir / "customers.json").write_text(
        json.dumps(customers, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    _write_jsonl(out_dir / "history.jsonl", history)
    _write_jsonl(out_dir / "stream.jsonl", stream)
    return {"customers": len(customers), "history": len(history), "stream": len(stream)}


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
    print(generate(target))
