# End-to-end test scripts

These scripts test the running app from the outside, the way a user or another service would. Run them after `docker compose up`.
Each case prints one line: `PASS`, `FAIL` or `SKIP`, its id and what it tests. Under that line it prints what was expected (`expect:`) and what came back (`got:`).

They use only the Python standard library, so there is nothing to install.

## Run

```powershell
docker compose up -d --build
```

```powershell
python scripts/e2e/run_all.py
```

To run only some scripts, pass their numbers:

```powershell
python scripts/e2e/run_all.py 01 03
```

- **Which address:** the scripts call `http://localhost:<APP_PORT>`, with `APP_PORT` read from `.env` (default 8000). Set `E2E_BASE_URL` to use any other address.
- **Without `NVIDIA_API_KEY`:** scripts 02 and 03 print `SKIP`. Scripts 01 and 04 still run.
- **Test data:** script 02 adds tickets with ids `E2E-...` to the database. Script 03 also adds human decisions. To start clean, run `docker compose down -v`. This deletes all data.

## The cases

### 01_smoke.py: the stack is up and bad input is refused (no key needed)

| Id | What it tests | Expected |
|---|---|---|
| S1 | Health check | 200 `{"status":"ok"}` |
| S2 | The review page renders | 200, HTML |
| S3 | The label export answers | 200 |
| S4 | An empty subject is refused before the AI runs | 422 |
| S5 | A missing `customer_id` is refused | 422 |
| S6 | An unknown customer tier is refused | 422 |
| S7 | An unknown ticket id | 404 |
| S8 | A decision on an unknown review | 404 |
| S9 | A decision with a bad `action` | 422 |
| S10 | A decision with a bad severity | 422 |
| S11 | Is the AI reachable? (info only) | `yes` = key works; `no` = 503 |

### 02_triage_rules.py: AI, then rules, then paging (needs the key)

The AI answer can change from run to run. So these cases only check what the rules make certain, and they print the AI part for you to read.

| Id | Ticket | What it tests | Expected |
|---|---|---|---|
| T1 | "Site is down… 500 errors" | Outage words set a SEV1 floor | `sev1`, rule `outage-keywords` |
| T1b | the same | Paging happens only when no review trigger fired | `paged` = no triggers |
| T2 | "How do I change my avatar?" | Question words cap the severity | `sev4`, `noise-patterns`, not paged |
| T3 | Enterprise "how do I… password reset" | A floor beats a cap, and the conflict is recorded | `sev3`, `conflict:floor_over_cap` |
| T4 | Enterprise "Outage: data not loading" | An enterprise SEV1 needs a person first | `sev1`, trigger `rule`, not paged |
| T5 | `cus_001`, no tier sent | The tier is looked up in the database (seed data) | `sev3` via `enterprise-tier` |
| T6 | "breach… unauthorized access" | Security words always go to a person | `security-keywords`, trigger `rule`, not paged |
| T7 | "lawyer… GDPR… data loss" | Legal or data-loss words always go to a person | `data-loss-legal`, trigger `rule` |
| T8 | "Downloads… slow" | Keywords match whole words only: `down` does not match "Downloads" | no `outage-keywords` |
| T9 | (T1's id) | `GET /tickets/{id}` returns what was stored | 200, `sev1` |

### 03_review_flow.py: human in the loop (needs the key)

| Id | What it tests | Expected |
|---|---|---|
| H1 | The live stream `/review/stream` opens (SSE) | connected |
| H2 | A risky ticket is held for a person | trigger `rule`, not paged |
| H3 | The page gets it live | `review.created` event with the ticket |
| H4 | The page lists it | ticket id in `/review` HTML |
| H5 | A person corrects the AI | 200, `sev2` / `security`, `accepted_ai=false` |
| H6 | A second decision on the same item | 409 (exactly one decision wins) |
| H7 | Other open pages drop the card | `review.resolved` event |
| H8 | The decision becomes new eval data | row in `/review/export.jsonl` with `expected_severity=sev2` |
| H9 | Accept through the page's HTML form | 303, redirects to `/review` |

### 04_cli_mock.py: the offline loop inside the container (no key needed)

This script runs `docker compose exec app triage …` with `--mock`, so it makes no network calls.

| Id | Command | What it tests | Expected |
|---|---|---|---|
| C1 | `triage seed` | Customers and history load. Running it twice is safe. | exit 0 |
| C2 | `triage eval --mock` | 150 labeled tickets are scored, with a confusion table | exit 0 |
| C3 | (reads `reports/latest.json`) | The report holds the 4 target metrics | `severity_accuracy`, `sev1_recall`, `sev4_precision`, `hitl_rate` |
| C4 | `triage eval --mock --swarm 3` | 3 LLM judges grade the answers, with agreement as kappa | output mentions kappa |
| C5 | `triage improve --mock` | Fixes are proposed from failure clusters, each accepted or rejected by re-running the eval. Nothing is applied. | exit 0, a table of proposals |
| C6 | `triage improve --apply does-not-exist` | An unknown proposal id is refused | non-zero exit |

## Reading a failure

- **T5 gives `sev4` instead of `sev3`:** the seed data is not loaded. Run `docker compose exec app triage seed`.
- **02 or 03 print `SKIP`:** `NVIDIA_API_KEY` is empty in `.env`. Set it, then run `docker compose up -d`.
- **"App not reachable":** the stack is down, or `APP_PORT` does not match. Check with `docker compose ps`.
