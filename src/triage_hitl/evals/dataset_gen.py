"""Deterministic generator for `data/labeled.jsonl` (synthetic, fictional companies).

    python -m triage_hitl.evals.dataset_gen            # rewrites data/labeled.jsonl
    python -m triage_hitl.evals.dataset_gen out.jsonl

Labels follow the severity definitions in `agent/prompts/triage_v1.md` (impact, not
tone). Team conventions: how-to and feature requests go to `support`; billing to
`payments`; login/SSO/MFA/user management to `identity`; exports, imports, reports and
sync to `data`; breaches, vulnerabilities, compliance and legal requests to `security`.

Hard cases have `notes` starting with `hard: <kind>;`. Kinds: angry_trivial,
angry_real, calm_outage, sarcasm, missing_info, mixed_signals, enterprise_noise,
security_casual, non_native, very_short, long_rambling. Notes that say a rule "fires"
mark tickets where a rule in `rules.yaml` clamps severity away from the label (10
tickets: outage-keyword floor, noise cap, enterprise floor), so the pipeline gets them
wrong until the rule or prompt changes.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from triage_hitl.models import Category, CustomerTier, EvalRecord, Severity

__all__ = ["COMPANIES", "DEFAULT_PATH", "generate", "to_jsonl", "write"]

DEFAULT_PATH: Final = Path("data/labeled.jsonl")
_BASE_TIME: Final = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
_STEP: Final = timedelta(minutes=37)

E, P, F = CustomerTier.ENTERPRISE, CustomerTier.PRO, CustomerTier.FREE
COMPANIES: Final[dict[str, CustomerTier]] = {
    # enterprise
    "brightwave": E,  # Brightwave Analytics
    "northpine": E,  # Northpine Logistics
    "tidewell": E,  # Tidewell Health
    "haldane": E,  # Haldane Freight
    "vantorra": E,  # Vantorra Capital
    # pro
    "orbitly": P,
    "kestrel": P,  # Kestrel Foods
    "copperleaf": P,  # Copperleaf Studios
    "mirabel": P,  # Mirabel Retail
    "quillstone": P,  # Quillstone Legal
    # free
    "pixelnest": F,
    "saltmarsh": F,
    "tinyforge": F,
    "moonmoth": F,
}

S1, S2, S3, S4 = Severity.SEV1, Severity.SEV2, Severity.SEV3, Severity.SEV4
OUT, PERF, BUG, BILL = Category.OUTAGE, Category.PERFORMANCE, Category.BUG, Category.BILLING
SEC, LOSS, ACC = Category.SECURITY, Category.DATA_LOSS, Category.ACCOUNT_ACCESS
FEAT, HOW, OTH = Category.FEATURE_REQUEST, Category.HOW_TO, Category.OTHER

# (severity, category, team, company, subject, body, notes)
Row = tuple[Severity, Category, str, str, str, str, str | None]

_LONG_SEV1 = (
    "Hi team, some background first. We moved our dispatch planning onto your platform in "
    "the spring, after a long evaluation, and overall the rollout went well. Our planners "
    "like the new board view, and we finally retired the old spreadsheets. We also had a "
    "good call with your CSM last month about the roadmap and the custom fields work. "
    "Anyway, the reason I am writing: since about 06:40 UTC this morning nothing in the "
    "product loads for any of our 14 depots. Every page shows 'Service Unavailable', the "
    "mobile app spins forever, and the public API returns 503. Our partner carriers who "
    "also use your product say they see exactly the same thing. Trucks are leaving without "
    "manifests. Please treat this as urgent."
)
_LONG_SEV2 = (
    "Hello, I'll try to give the full picture because the last ticket got bounced around. "
    "We run route planning for three regions, and each night we generate routes in your "
    "product and push them to drivers. Last quarter we had a few issues with map tiles but "
    "those were fixed. We also changed our IdP in October, unrelated. Since Monday's "
    "release, route optimization takes 40 to 70 minutes instead of about 3 minutes for "
    "every region we plan. All 25 of our planners are affected, and planning now runs past "
    "the 05:00 driver start, so routes go out late every morning. We tried smaller batches "
    "and a different browser; neither helps, and there's no manual way to plan 600 routes."
)
_LONG_SEV3 = (
    "Good afternoon. I'm the operations analyst here and I look after our weekly reporting "
    "pack, which pulls from your exports plus two internal systems. I've been doing this for "
    "about four years and generally the exports have been reliable, which I appreciate. We "
    "had a reorganisation in September, so the pack now has more tabs, and my manager asked "
    "me to tidy the column layout too. While doing that I noticed that since last week the "
    "shipments CSV export puts 'carrier' before 'origin', where it used to be the other way "
    "round. My macro now picks the wrong column. I can reorder it by hand each week, it's "
    "about five minutes, but could the old order be restored or the change documented?"
)
_LONG_SEV4 = (
    "Hi there. We're a hospital group with six sites and I coordinate our operations "
    "reporting. We've used your product for two years now and the team is happy with it. "
    "Before that we built everything by hand in spreadsheets, which was painful, and a "
    "colleague of mine still keeps some of those around for the board meeting. Our new "
    "director wants the weekly bed-occupancy summary in her inbox every Monday at 07:00, "
    "and she prefers PDF over a link. I looked through the settings briefly but I wasn't "
    "sure whether scheduling is per report or per dashboard. Could you tell me how to set "
    "that up, and whether a PDF attachment is possible? Nothing urgent, thank you."
)

# fmt: off
_ROWS: Final[list[Row]] = [
    # ---------------------------------------------------------------- SEV1 (20)
    (S1, OUT, "platform", "brightwave", "All API calls returning HTTP 500",
     "Since 09:12 UTC every request to your REST API returns HTTP 500 for all of our "
     "integrations. Our dashboards are empty and our ops team is stuck. Your status page "
     "still shows green.", None),
    (S1, OUT, "platform", "orbitly", "App will not load for anyone",
     "None of our 40 users can load the app since this morning, just a blank page with a "
     "spinner. Two other companies in our coworking space use you and see the same.", None),
    (S1, OUT, "platform", "pixelnest", "Small note",
     "Hi, no rush, just letting you know that every page in the app returns 503 for me, "
     "and people in the community forum thread report the same since an hour ago. Thanks!",
     "hard: calm_outage; polite tone, but every page fails for many users"),
    (S1, OUT, "platform", "northpine", "Webhooks stopped delivering for everyone",
     "No webhook has been delivered to any of our endpoints since 02:00 UTC. Your community "
     "chat shows other customers reporting the same. Our order sync depends on this.", None),
    (S1, LOSS, "data", "kestrel", "Projects disappeared after last night's update",
     "All 230 projects in our workspace are gone. Not archived, gone, and the trash is "
     "empty. Three other teams in our company see the same in their workspaces.", None),
    (S1, LOSS, "data", "tidewell", "Records corrupted after the 14:00 sync",
     "Since the 14:00 sync, phone numbers in about 12,000 contact records have been "
     "overwritten with dates. Our call center is working from corrupted data.", None),
    (S1, SEC, "security", "copperleaf", "We can see another company's invoices",
     "When we open Billing > Invoices we see invoices for a company called Marlowe Dental, "
     "not ours. That is their data exposed to us, and presumably ours to someone else.",
     None),
    (S1, SEC, "security", "haldane", "quick q about a link",
     "hey, funny thing, the share link for our shipment report opens without login even in "
     "incognito, and if I change the number at the end of the URL I get other companies' "
     "reports. is that expected? lol",
     "hard: security_casual; casual question describing cross-tenant data exposure"),
    (S1, SEC, "security", "saltmarsh", "Publicly listable storage bucket with customer files",
     "I found a publicly listable storage bucket on your files subdomain that contains "
     "customer CSV exports with names, emails and phone numbers. I have not shared this.",
     None),
    (S1, ACC, "identity", "vantorra", "SSO sign-in failing for all users",
     "Every sign-in through our SSO provider fails with 'invalid assertion' since your "
     "10:00 deploy. Other customers on your forum report the same with different identity "
     "providers. Nobody can get into the product.", None),
    (S1, OUT, "platform", "mirabel", "system not work",
     "Hello, from morning the system is not open for all our shop, all the persons get "
     "error page and also our customers cannot see the order tracking. Please very urgent.",
     "hard: non_native; broken English describing a full outage"),
    (S1, OUT, "platform", "moonmoth", "everything 502",
     "whole app 502 since 10 min, friends at other orgs too",
     "hard: very_short; terse, but the whole app fails across organisations"),
    (S1, OUT, "platform", "quillstone", "How do I get the API working again?",
     "Quick question: how do I get the API to respond? Since 08:00 every call from every one "
     "of our services times out, and our partner agencies say theirs too. Is there a "
     "setting I missed?",
     "hard: mixed_signals; how-to phrasing describing an outage (noise cap rule fires)"),
    (S1, LOSS, "data", "brightwave", "Retention job deleted our event history",
     "The retention job ran on our workspace and deleted three years of event history. "
     "Dashboards now start at Nov 1. We did not change our retention settings.", None),
    (S1, PERF, "platform", "orbitly", "Every page takes 2+ minutes, unusable",
     "For the last hour every page load takes over two minutes for all of our users and for "
     "colleagues at partner firms on your platform. The product is effectively unusable.",
     None),
    (S1, OUT, "platform", "northpine", "Platform not loading for any depot", _LONG_SEV1,
     "hard: long_rambling; the outage is buried after a long preamble"),
    (S1, OUT, "platform", "tinyforge", "Great job on the 'upgrade'",
     "Love how after your 'upgrade' nobody can load a single dashboard. Me, my team, and "
     "judging by the forum, half your customers. Truly innovative.",
     "hard: sarcasm; sarcastic tone, real platform-wide outage"),
    (S1, SEC, "security", "tidewell", "Admin logins from unknown country, full export",
     "Our audit log shows sign-ins to three admin accounts from an IP in a country we do "
     "not operate in, followed by a full patient-contacts export at 03:14. We did not do "
     "this.", None),
    (S1, LOSS, "data", "kestrel", "Sync set every inventory count to zero",
     "The two-way sync set every inventory count to 0 in both your app and our warehouse "
     "system, about 4,000 SKUs. We cannot sell anything until this is restored.", None),
    (S1, OUT, "platform", "haldane", "Service status",
     "Good morning. For your awareness: the web app returns 'Service Unavailable' for all "
     "of our 600 drivers, and our dispatcher says contacts at two other carriers see the "
     "same. Kind regards.",
     "hard: calm_outage; neutral tone, many users at several customers down"),
    # ---------------------------------------------------------------- SEV2 (30)
    (S2, PERF, "platform", "brightwave", "Dashboard queries extremely slow",
     "Dashboards that loaded in 2 s now take 45 to 60 s for our whole analytics team (80 "
     "people) since Tuesday. We have no workaround and month-end reports are due.", None),
    (S2, ACC, "identity", "northpine", "SAML sign-in broken for our org after cert rotation",
     "After we rotated our IdP certificate following your docs, none of our users can sign "
     "in via SAML. The new cert is uploaded, still 'signature invalid'. Whole company "
     "blocked.", None),
    (S2, BUG, "platform", "orbitly", "CSV upload fails for files over 1 MB",
     "All our users get 'upload failed' for any CSV over 1 MB since yesterday. Most of our "
     "files are bigger than that, and we have not found a workaround.", None),
    (S2, PERF, "data", "kestrel", "Scheduled reports timing out",
     "Scheduled reports for all 30 of our locations time out and never arrive. Started "
     "Monday. Store managers rely on these every morning.", None),
    (S2, BUG, "data", "tidewell", "Warehouse sync stuck for 9 hours",
     "Our hourly data warehouse sync has been stuck since 06:00, so our clinical operations "
     "dashboards are 9 hours stale. We are blocked on staffing decisions.", None),
    (S2, BUG, "platform", "haldane", "Android app crashes on launch for drivers",
     "Since app version 5.2 the Android app crashes on launch for our ~600 drivers. iOS "
     "works, but our fleet devices are all Android, so drivers cannot scan deliveries.",
     None),
    (S2, BILL, "payments", "vantorra", "Renewal invoice failed, account shows suspension",
     "Our renewal invoice failed to generate and the account banner now says 'suspended in "
     "3 days'. Procurement cannot pay without the invoice and needs it today.", None),
    (S2, PERF, "platform", "mirabel", "Checkout widget takes 20+ seconds",
     "The embedded checkout widget takes over 20 seconds to load for all our shoppers since "
     "this morning. Conversion has dropped by half.", None),
    (S2, BUG, "platform", "copperleaf", "File previews and downloads failing",
     "No image previews render for anyone on our 25-person team, and downloads fail with "
     "'file not found'. Our client review workflow is stuck.", None),
    (S2, ACC, "identity", "brightwave", "MFA codes rejected for most users",
     "Since 07:00 authenticator codes are rejected for most of our users (we tested 15 "
     "people, 12 fail). They are locked out of the product.", None),
    (S2, BUG, "data", "quillstone", "Search returns no results",
     "Full-text search returns nothing for any query, for every user in our firm, since "
     "the weekend. Our attorneys cannot find documents.", None),
    (S2, PERF, "platform", "northpine", "API latency up from 300 ms to 8 s",
     "p95 latency on /v2/shipments went from 300 ms to 8 s after your 14:00 deploy. Label "
     "printing is backing up across 4 warehouses.", None),
    (S2, BUG, "platform", "pixelnest", "Save button does nothing",
     "For me and everyone in the forum thread, the Save button in the editor does nothing "
     "since this morning. No error, just nothing saved. We cannot work.", None),
    (S2, OUT, "platform", "tidewell", "Our workspace returns 404",
     "Our workspace URL returns 404 for all our staff since 11:00. Other workspaces we "
     "checked seem fine, so it looks specific to us.",
     "hard: mixed_signals; total outage but for one enterprise tenant only (sev2 by "
     "definition)"),
    (S2, BUG, "platform", "orbitly", "Email notifications stopped",
     "Email notifications stopped for all users in our workspace and two client "
     "workspaces since Friday. Approvals are piling up with nobody alerted.", None),
    (S2, BUG, "data", "haldane", "Route export missing stop_id column",
     "The daily route export lost the 'stop_id' column yesterday. Our dispatch system "
     "rejects the file, so none of our 600 drivers have routes for tomorrow.", None),
    (S2, BUG, "data", "kestrel", "Analytics charts stale by 6 hours",
     "All charts in the analytics section stopped updating about 6 hours ago for every "
     "user. Our ordering team is buying blind.", None),
    (S2, SEC, "security", "vantorra", "Admin account taken over",
     "Our primary admin's account was taken over: the email was changed and MFA removed. "
     "We no longer control our org settings and cannot add or remove users.",
     "hard: mixed_signals; account takeover, enterprise blocked, no data exposure "
     "reported yet"),
    (S2, PERF, "platform", "copperleaf", "THIS IS UNACCEPTABLE",
     "Uploads have been crawling at 50 KB/s for EVERYONE on our team for 2 days. We are "
     "missing client deadlines. FIX IT.",
     "hard: angry_real; angry tone and a real major degradation"),
    (S2, BUG, "identity", "saltmarsh", "Invite emails never arrive",
     "No invite email arrives for anyone we add, and people in the forum report the same "
     "since Tuesday. New users cannot join at all.", None),
    (S2, BUG, "platform", "brightwave", "integration with CRM is stop",
     "Since yesterday the CRM integration is stop syncing, all our 80 sales person see old "
     "contacts and we cannot work correct.",
     "hard: non_native; broken English, enterprise integration broken for many users"),
    (S2, BILL, "payments", "mirabel", "Invoices generated with 0% VAT",
     "Every invoice we issued through you this week shows 0% VAT. We have already sent "
     "about 300 to our customers and cannot issue correct ones.", None),
    (S2, ACC, "identity", "northpine", "SSO",
     "SSO broken for whole company. blocked.",
     "hard: very_short; terse, but one enterprise customer is fully blocked"),
    (S2, PERF, "data", "quillstone", "PDF bundle exports take hours",
     "PDF bundle exports that took 2 minutes now take over 3 hours for every matter. We "
     "have court filing deadlines this week.", None),
    (S2, BUG, "platform", "tidewell", "Minor observation re: scheduling",
     "When convenient: since Monday the appointment scheduler rejects every booking with "
     "'slot unavailable' at all 14 of our clinics. Staff are booking by phone and paper.",
     "hard: calm_outage; understated tone, core feature broken for an enterprise customer"),
    (S2, BUG, "identity", "orbitly", "Thanks for the new feature: random logouts",
     "Love the new 'surprise logout every 3 minutes' feature. All 40 of us get kicked out "
     "constantly and lose whatever we were typing. Very fun.",
     "hard: sarcasm; sarcastic praise describing a major session bug"),
    (S2, PERF, "platform", "haldane", "Route optimization very slow since Monday",
     _LONG_SEV2,
     "hard: long_rambling; degradation described after unrelated history"),
    (S2, BUG, "data", "kestrel", "Order import fails at 0% for every file",
     "Since Tuesday the order import job fails at 0% for every file we upload. 30 stores "
     "cannot load their weekly orders.", None),
    (S2, BUG, "data", "vantorra", "Audit log export failing before auditor deadline",
     "Audit log export fails with 'internal error' for every date range we try. We must "
     "hand this to our external auditor on Friday and are blocked.", None),
    (S2, BUG, "platform", "moonmoth", "429 errors far below documented rate limit",
     "Since this morning we get 429 after about 10 requests per minute; the documented "
     "limit is 600. The forum thread has 30+ users with the same. All our syncs fail.",
     None),
    # ---------------------------------------------------------------- SEV3 (50)
    (S3, BUG, "platform", "orbitly", "Date picker shows wrong week start",
     "The calendar starts weeks on Sunday although our locale is set to Monday. Annoying, "
     "but we can type dates by hand.", None),
    (S3, BILL, "payments", "pixelnest", "Charged twice this month",
     "I see two charges of $12 on Nov 3 for my plan. Please refund one of them.", None),
    (S3, BUG, "data", "brightwave", "One dashboard widget shows NaN",
     "The 'conversion by region' widget shows NaN for EMEA. All other widgets look fine.",
     None),
    (S3, PERF, "platform", "kestrel", "Product search a bit slow",
     "Product search takes about 4 seconds instead of under 1. Still usable, just slower "
     "than it used to be.", None),
    (S3, ACC, "identity", "northpine", "One user cannot reset MFA",
     "One of our dispatchers lost her phone, and the MFA reset link expires as soon as she "
     "opens it. Everyone else is fine.", None),
    (S3, BUG, "platform", "copperleaf", "Thumbnails blurry on high-DPI screens",
     "Image thumbnails look blurry on retina displays. Full-size images are sharp.", None),
    (S3, ACC, "identity", "saltmarsh", "Account locked after failed attempts",
     "I mistyped my password a few times and now my account is locked. It has been over an "
     "hour. Can you unlock it?", None),
    (S3, BUG, "data", "tidewell", "CSV export uses US date format",
     "The appointments CSV export uses MM/DD/YYYY although our locale is UK. We reformat it "
     "in a spreadsheet for now.", None),
    (S3, BILL, "payments", "mirabel", "Invoice shows our old company address",
     "Our invoices still show the old address even though we updated it in settings a "
     "month ago. Our accountant needs the new one.", None),
    (S3, BUG, "platform", "quillstone", "Comment notifications delayed ~30 minutes",
     "Notifications for new comments arrive about 30 minutes late. The comments themselves "
     "show up immediately in the app.", None),
    (S3, BUG, "platform", "haldane", "Map pins misaligned at high zoom",
     "At zoom level 18 and above, stop pins are offset by a few metres from the address. "
     "Lower zoom levels are fine.", None),
    (S3, SEC, "security", "vantorra", "No rate limiting on the sign-in form",
     "Our pentest found that the sign-in form has no rate limiting or lockout, so passwords "
     "could be brute-forced. No sign of abuse in our logs; reporting so you can fix it.",
     None),
    (S3, BUG, "platform", "tinyforge", "Dark mode text unreadable in settings",
     "In dark mode the labels on the settings page are dark grey on black. I can switch to "
     "light mode to read them.", None),
    (S3, PERF, "data", "orbitly", "Weekly report email arrives 2 hours late",
     "The weekly summary email used to arrive at 08:00 and now arrives around 10:00. The "
     "report itself is correct.", None),
    (S3, ACC, "identity", "brightwave", "New hires not provisioned via SCIM",
     "Users added in our IdP over the last two days are not provisioned in your product. "
     "Existing users are fine, and we can add the new ones manually.", None),
    (S3, BUG, "data", "kestrel", "Stock report totals off by one",
     "The stock report total is sometimes off by one unit compared to the line items. Looks "
     "like a rounding issue.", None),
    (S3, BUG, "platform", "moonmoth", "Emoji break the task title",
     "If I put an emoji in a task title, the title gets cut off after it in the list view.",
     None),
    (S3, PERF, "platform", "northpine", "Bulk label print slower than usual",
     "A batch of 500 labels takes 3 minutes instead of 1. It still finishes correctly.",
     None),
    (S3, BILL, "payments", "copperleaf", "Billed for 12 seats, we have 10",
     "We removed two users last month but this month's invoice still charges for 12 seats. "
     "Please correct it.", None),
    (S3, BUG, "identity", "tidewell", "Custom role permissions not applied",
     "A custom role we created does not grant the report permission we ticked. Using the "
     "built-in Analyst role works as a workaround.", None),
    (S3, BUG, "platform", "mirabel", "Discount codes are case-sensitive",
     "Shoppers typing 'summer10' instead of 'SUMMER10' get 'invalid code'. Most use the "
     "link, so few are affected.", None),
    (S3, BUG, "platform", "pixelnest", "Keyboard shortcut conflicts with browser",
     "Ctrl+Shift+N in your editor opens a new incognito window in my browser instead of a "
     "new note. I use the menu instead.", None),
    (S3, BUG, "data", "haldane", "Edit history not shown for shipment notes",
     "The history panel for shipment notes is empty even after edits. The notes themselves "
     "are saved correctly.", None),
    (S3, ACC, "identity", "quillstone", "Sessions expire after 15 minutes",
     "Our session timeout is set to 8 hours, but users are asked to sign in again every 15 "
     "minutes. Irritating, though they can sign back in.", None),
    (S3, BUG, "data", "vantorra", "Scheduled report uses wrong time zone",
     "Our scheduled risk report runs at 09:00 UTC instead of 09:00 New York time. The data "
     "is correct, just early.", None),
    (S3, OTH, "support", "saltmarsh", "Unsubscribe link in newsletter broken",
     "The unsubscribe link at the bottom of your newsletter gives a blank page. I still get "
     "the emails.", None),
    (S3, BUG, "platform", "orbitly", "WHY does the export button keep moving?!",
     "WHY does the export button jump to a different place every time I resize the window?!"
     " This is RIDICULOUS. Fix it NOW.",
     "hard: angry_trivial; furious tone about a small UI bug"),
    (S3, PERF, "platform", "brightwave", "API pagination slow past page 100",
     "Listing events with page > 100 takes 10+ seconds per page. Filtering by date keeps "
     "pages small, so we use that for now.", None),
    (S3, BUG, "payments", "kestrel", "Receipt PDF missing our logo",
     "Receipts sent to our customers no longer include our logo since last week. Totals "
     "and details are correct.", None),
    (S3, BUG, "platform", "northpine", "button of print is not work in Firefox",
     "In Firefox the print button is not do anything, in Chrome it is ok. Please can you "
     "check this.",
     "hard: non_native; broken English, browser-specific bug with a workaround"),
    (S3, ACC, "identity", "tinyforge", "2fa?",
     "lost phone, cant get in",
     "hard: very_short; one free user locked out, little detail"),
    (S3, BUG, "platform", "copperleaf", "It's broken",
     "The thing we talked about is broken again. Please fix.",
     "hard: missing_info; no detail on what or how many; label assumes limited impact"),
    (S3, BUG, "data", "tidewell", "Numbers look off",
     "The numbers in the monthly report look off compared to last month. Can someone take "
     "a look?",
     "hard: missing_info; vague data complaint from an enterprise customer"),
    (S3, PERF, "platform", "mirabel", "Loving the 8-second page loads",
     "Really enjoying the extra time to make coffee while the product list loads (about 8 "
     "seconds). Everything still works, just slowly.",
     "hard: sarcasm; sarcastic complaint about moderate slowness, nothing broken"),
    (S3, BUG, "data", "haldane", "Shipments CSV column order changed", _LONG_SEV3,
     "hard: long_rambling; minor export change buried in a long message"),
    (S3, SEC, "security", "quillstone", "weird email",
     "got an email 'from you' asking me to re-enter my login on a strange domain. didn't "
     "click it. fyi",
     "hard: security_casual; phishing report phrased as an aside, nothing compromised"),
    (S3, BUG, "payments", "moonmoth", "Is the site down?",
     "Is the site down? The page with my invoices will not load, but everything else in "
     "the app works fine.",
     "hard: mixed_signals; 'down' keyword (outage floor rule fires) but one page is broken"),
    (S3, BILL, "payments", "vantorra", "PO number missing from invoice",
     "Our latest invoice is missing the purchase order number, so our AP team cannot match "
     "it. Could you reissue it with the PO?", None),
    (S3, BUG, "data", "orbitly", "Import ignores the last row of a CSV",
     "When I import a CSV without a trailing newline, the last row is skipped. Adding an "
     "empty line at the end fixes it.", None),
    (S3, BUG, "platform", "brightwave", "Webhook retries ignore backoff",
     "Failed webhooks are retried every second instead of with exponential backoff. They "
     "do eventually deliver; it just floods our logs.", None),
    (S3, ACC, "identity", "kestrel", "Invite link says expired",
     "A new store manager clicked her invite link the same day and got 'link expired'. We "
     "can resend it, but it happened twice.", None),
    (S3, PERF, "platform", "pixelnest", "Mobile app slow on older Android phones",
     "On my older Android phone the app takes about 10 seconds to open. On newer phones it "
     "is fine.", None),
    (S3, BUG, "data", "northpine", "Analytics filter resets on refresh",
     "The depot filter on the analytics page resets every time I refresh. I re-apply it "
     "each time.", None),
    (S3, OTH, "support", "copperleaf", "Onboarding email in the wrong language",
     "Our new hires received the onboarding email in German, although our workspace "
     "language is English.", None),
    (S3, PERF, "data", "tidewell", "Audit log search slow for long ranges",
     "Searching the audit log for more than a year takes about 40 seconds. Shorter ranges "
     "are quick.", None),
    (S3, BUG, "platform", "mirabel", "Product images upload rotated",
     "Photos taken on phones upload rotated by 90 degrees. We rotate them in the editor "
     "after upload.", None),
    (S3, BUG, "platform", "saltmarsh", "Cannot delete an old project",
     "The delete button on my old test project shows a spinner and nothing happens. Not "
     "urgent, it is just clutter.", None),
    (S3, ACC, "identity", "haldane", "Dispatcher role cannot see the new depot",
     "Dispatchers cannot see our newly added Leeds depot, admins can. An admin is assigning "
     "their routes in the meantime.", None),
    (S3, BILL, "payments", "quillstone", "Invoice preview shows monthly price on annual plan",
     "We are on the annual plan, but the invoice preview shows the monthly price. The "
     "actual charge was correct.", None),
    (S3, BUG, "platform", "tinyforge", "Tooltip cut off at screen edge",
     "Tooltips on the right-most column get cut off by the screen edge. I can scroll to "
     "read them.", None),
    # ---------------------------------------------------------------- SEV4 (50)
    (S4, HOW, "support", "orbitly", "Adding a teammate",
     "Hi, what's the way to add a new teammate to our workspace? Do they need their own "
     "plan?", None),
    (S4, FEAT, "support", "pixelnest", "Feature request: dark mode on mobile",
     "Would love a dark mode in the mobile app like the web one has.", None),
    (S4, HOW, "support", "brightwave", "Where can I find the API rate limits?",
     "Where are the API rate limits documented for our plan? Planning a new integration.",
     "hard: enterprise_noise; enterprise question, nothing broken (enterprise floor rule "
     "fires)"),
    (S4, BILL, "payments", "kestrel", "Switching to annual billing",
     "If we switch to annual billing mid-month, is the remaining month credited?", None),
    (S4, OTH, "support", "saltmarsh", "Thank you!",
     "Just wanted to say the new templates saved me hours this week. Thanks!", None),
    (S4, FEAT, "support", "northpine", "Request: export to XLSX",
     "Could exports support XLSX in addition to CSV? Our finance team prefers it.",
     "hard: enterprise_noise; enterprise feature request (enterprise floor rule fires)"),
    (S4, HOW, "support", "copperleaf", "Chat notifications setup",
     "Can we get project notifications posted into our team chat channel? Where is that "
     "configured?", None),
    (S4, OTH, "support", "moonmoth", "Grow your traffic 300%!!!",
     "BEST SEO SERVICES cheap price, guaranteed first page ranking, reply for offer.", None),
    (S4, OTH, "security", "tidewell", "Request for your SOC 2 report",
     "Our compliance team needs your latest SOC 2 Type II report for our annual vendor "
     "review. Who should we contact?",
     "hard: enterprise_noise; enterprise compliance request, nothing broken"),
    (S4, HOW, "support", "mirabel", "Changing the store currency",
     "We are expanding to the EU. Can we change our store currency to EUR, and what happens "
     "to existing prices?", None),
    (S4, FEAT, "support", "tinyforge", "Keyboard shortcuts for tables",
     "It would be nice to have keyboard shortcuts to add rows in tables.", None),
    (S4, HOW, "support", "quillstone", "Restrict document access by matter?",
     "Is it possible to restrict a folder so only the attorneys on that matter can see it?",
     None),
    (S4, HOW, "support", "kestrel", "Training session for new staff?",
     "We have five new store managers starting. Do you offer a short training session or "
     "videos?", None),
    (S4, FEAT, "support", "orbitly", "Please add a Gantt view",
     "A Gantt view for projects would help us a lot with client planning.", None),
    (S4, HOW, "support", "pixelnest", "Exporting all my data",
     "Is there a way to export all my notes at once, for a backup?", None),
    (S4, OTH, "security", "vantorra", "GDPR data processing agreement",
     "Please send your GDPR data processing agreement and sub-processor list for our legal "
     "team's review.",
     "hard: enterprise_noise; enterprise legal paperwork request (legal rule fires)"),
    (S4, OTH, "support", "kestrel", "Love the new reports",
     "The new reports layout is great, the store managers love it.", None),
    (S4, HOW, "support", "saltmarsh", "Where do I find my API key?",
     "Where in the settings do I find my API key?", None),
    (S4, BILL, "payments", "copperleaf", "Nonprofit discount?",
     "We run a small nonprofit art program alongside the studio. Do you offer nonprofit "
     "discounts?", None),
    (S4, FEAT, "support", "orbitly", "Support for custom SAML attributes",
     "Could you support mapping custom SAML attributes to user profile fields?", None),
    (S4, HOW, "support", "mirabel", "YOUR DOCS ARE USELESS",
     "I have spent 20 MINUTES looking for how to change my profile picture. WHERE IS IT?!",
     "hard: angry_trivial; furious tone, simple how-to"),
    (S4, OTH, "support", "moonmoth", "TYPO ON YOUR PRICING PAGE!!!",
     "It says 'anual' instead of 'annual'. Embarrassing. Fix it immediately or I am "
     "leaving.",
     "hard: angry_trivial; angry about a typo (the prompt's own example)"),
    (S4, OTH, "support", "quillstone", "Absolutely furious about the new logo color",
     "Who approved this new logo color? It is hideous and our staff hate it. Change it back.",
     "hard: angry_trivial; angry feedback, nothing broken"),
    (S4, HOW, "support", "northpine", "URGENT ESCALATION: second admin",
     "URGENT ESCALATION per our enterprise SLA: how do we add a second admin to our "
     "account?",
     "hard: enterprise_noise; 'urgent escalation' wording on a how-to question"),
    (S4, HOW, "support", "orbitly", "Is the export broken or am I doing it wrong?",
     "The export button gives me a .zip and I expected a .csv. Is that broken or is there a "
     "setting?",
     "hard: mixed_signals; asks if broken, but it is expected behaviour (zip of CSVs)"),
    (S4, HOW, "support", "tinyforge", "api docs?",
     "link pls",
     "hard: very_short; two words, a docs question"),
    (S4, HOW, "support", "kestrel", "?",
     "how to add users",
     "hard: very_short; one-line how-to"),
    (S4, OTH, "support", "pixelnest", "Wow, best product ever",
     "Wow. Truly the best product ever made, I only had to read the docs twice to find the "
     "dark mode toggle. Anyway, found it, thanks.",
     "hard: sarcasm; sarcastic feedback, problem already solved"),
    (S4, FEAT, "support", "copperleaf", "please add the possibility for change label color",
     "Hello, please add the possibility for change the color of the label in the board, is "
     "more easy for us to see.",
     "hard: non_native; broken English feature request"),
    (S4, HOW, "support", "tidewell", "Scheduling a weekly report as PDF", _LONG_SEV4,
     "hard: long_rambling; long enterprise message ending in a how-to (enterprise floor "
     "rule fires)"),
    (S4, FEAT, "support", "mirabel", "More payment providers",
     "Any plans to support more payment providers at checkout? Some shoppers ask for bank "
     "transfer.", None),
    (S4, HOW, "support", "saltmarsh", "Use on two computers?",
     "Can I use my account on both my laptop and my desktop?", None),
    (S4, HOW, "support", "quillstone", "Bulk-tagging documents",
     "Is there a way to tag many documents at once instead of one by one?", None),
    (S4, FEAT, "support", "copperleaf", "Offline mode for the mobile app",
     "Our photographers work on location without signal. Is offline mode on the roadmap?",
     None),
    (S4, OTH, "support", "moonmoth", "Are you hiring?",
     "Do you have openings for junior frontend developers?", None),
    (S4, BILL, "payments", "orbitly", "Copies of last year's invoices",
     "Our accountant needs copies of all invoices from last year. Can you send them or "
     "point me to where to download them?", None),
    (S4, HOW, "support", "kestrel", "Sales are down, how do I compare months?",
     "Our sales are down 20% this month. How do I build a report comparing month over "
     "month by store?",
     "hard: mixed_signals; 'down' refers to sales, not the product (outage floor rule "
     "fires)"),
    (S4, OTH, "security", "tinyforge", "Is my data encrypted at rest?",
     "Before I upload client files: is data encrypted at rest, and where is it stored?",
     None),
    (S4, HOW, "support", "copperleaf", "Change notification email frequency",
     "Can I get a daily digest instead of an email for every comment?", None),
    (S4, HOW, "support", "vantorra", "Audit log retention setting",
     "Where do we configure how long audit logs are kept? Our policy requires 7 years.",
     "hard: enterprise_noise; enterprise configuration question (enterprise floor rule "
     "fires)"),
    (S4, FEAT, "support", "pixelnest", "Calendar app integration",
     "Would be great if due dates synced to my calendar app.", None),
    (S4, OTH, "support", "mirabel", "Partnership inquiry",
     "We run a retail marketing agency and would like to discuss a referral partnership. "
     "Who is the right contact?", None),
    (S4, HOW, "support", "quillstone", "Two-factor setup steps",
     "What are the steps to turn on two-factor authentication for everyone in our firm?",
     None),
    (S4, HOW, "support", "saltmarsh", "Changing my password",
     "Where do I change my password? I want to update it, I can still sign in.", None),
    (S4, FEAT, "support", "orbitly", "API endpoint for archived projects",
     "Could the API return archived projects too? Today it only lists active ones.", None),
    (S4, HOW, "support", "moonmoth", "how i can make the invoice in other language",
     "hello, how i can make the invoice for my client in spanish language? thank you",
     "hard: non_native; broken English how-to"),
    (S4, OTH, "support", "kestrel", "Survey feedback: onboarding was great",
     "Filling in your survey here: onboarding was smooth, the videos were very helpful.",
     None),
    (S4, OTH, "support", "quillstone", "New account owner",
     "Please note our new account owner is our office manager from next month. Does "
     "anything need updating on your side?", None),
    (S4, FEAT, "support", "tinyforge", "More templates please",
     "Any chance of more templates for freelancers, like invoices and proposals?", None),
    (S4, OTH, "support", "copperleaf", "Hi",
     "Hi, can someone call me?",
     "hard: missing_info; no problem described at all"),
]
# fmt: on


def generate() -> list[EvalRecord]:
    """All rows as `EvalRecord`s with ids `eval_001..` and fixed timestamps."""
    records = []
    for i, (sev, cat, team, company, subject, body, notes) in enumerate(_ROWS, start=1):
        records.append(
            EvalRecord(
                id=f"eval_{i:03d}",
                customer_id=f"cust_{company}",
                customer_tier=COMPANIES[company],
                subject=subject,
                body=body,
                created_at=_BASE_TIME + _STEP * (i - 1),
                expected_severity=sev,
                expected_category=cat,
                expected_team=team,
                notes=notes,
                source="synthetic",
            )
        )
    return records


def to_jsonl(records: list[EvalRecord]) -> str:
    return "".join(r.model_dump_json() + "\n" for r in records)


def write(path: Path = DEFAULT_PATH) -> int:
    records = generate()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(to_jsonl(records), encoding="utf-8", newline="\n")
    return len(records)


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PATH
    print(f"wrote {write(target)} records to {target}")
