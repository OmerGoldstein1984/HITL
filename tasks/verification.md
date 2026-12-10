# T14: End-to-end verification

Date: 2026-12-09. Checked against `spec/SPEC.md` "Success Criteria".
Sources: `reports/latest.json` (MOCK, 150 tickets, run `a5f73579fa60`), `reports/live-sample-20261209T044142Z.json` (LIVE, `nvidia/nemotron-3.5-lightning-30b-a3b`, 12 tickets), a fresh local live run of 4 tickets (below), and the test suite.

Result over 15 rows (criteria 2 and 3 split by sub-target): 9 MET, 4 NOT MET, 2 NOT MEASURED. Row 8 counts as NOT MEASURED (README timing); its interview-guide half is met.

## Summary

| # | Criterion | Status | Evidence |
|---|---|---|---|
| 1 | `POST /tickets` p95 < 5 s against NIM | NOT MET | Live sample: `latency_ms_p50` 9973, `latency_ms_p95` 15010 (12 tickets). Local run today: 15061, 8348, 14238, 15051 ms for 4 `POST /tickets`. Two of the four hit `"LLM budget exceeded" budget_s 15.0` and fell back to HITL. |
| 2a | Severity accuracy >= 0.85 | NOT MET | Mock 0.727 (`reports/latest.json` `metrics.severity_accuracy`). Live sample 0.75 (n=12). |
| 2b | SEV1 recall >= 0.95 | NOT MET | Mock 0.55 (11/20). Live sample 1.0, but support is only 3 SEV1 tickets, so it does not prove the target. |
| 2c | SEV4 precision >= 0.90 | NOT MET | Mock 0.882. Live sample 1.0 on 2 predicted SEV4 (n=12): too small to count. |
| 3 | HITL rate <= 25% | MET | Mock `hitl_rate` 0.14; live sample 0.25 (at the limit). |
| 3 | Every SEV1 under 0.8 confidence goes to a human | MET | `src/triage_hitl/hitl/gate.py:57-58` uses `sev1_confidence_threshold` (0.8) when final severity is SEV1. Tests `tests/hitl/test_gate.py:85`, `:92`, `tests/hitl/test_pipeline_gate.py:106`. Mock report: 1 SEV1 below 0.8, 1 routed to HITL. Live sample: 0 such tickets. |
| 3a | Each trigger has a routing test and the item records the trigger | MET | `tests/hitl/test_pipeline_gate.py:85` (AI flag), `:97` (low confidence), `:116` (rule), `:127` (disagreement). Each asserts `item.triggers` holds the trigger and reason. |
| 3b | Review item appears on the open page within 2 s, no reload | MET (in-process) | `tests/hitl/test_pipeline_gate.py:154` `test_queued_ticket_is_published_within_2s`, `tests/hitl/test_queue.py:183`, `tests/api/test_review.py:274` (SSE route yields the event). Not checked in a real browser. |
| 3c | Clean machine: `docker compose up --build`, `seed`, `simulate` gives app, queue, Langfuse traces | NOT MEASURED | Docker daemon not running: `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine ... The system cannot find the file specified.` Client 29.10.1, Compose v5.8.1 present. The non-Docker path works (see "Local live run"). Langfuse traces not observed. |
| 4 | Swarm eval: 3 parallel judges, per-ticket agreement, Cohen's kappa | MET | `triage eval --mock --swarm 3` today: `swarm: 3 judges, 450 calls, 0 invalid`; system kappa 0.616, majority kappa 0.667, Fleiss 0.521; `swarm.tickets` has per-ticket rows. Parallelism: `tests/evals/test_swarm.py:202`. Judges are mock; no live swarm run. |
| 5 | One Langfuse trace per triage with spans rules, LLM, gate | MET (unit) / live NOT MEASURED | `tests/test_pipeline.py:320,327` asserts children `["rules.pre", "enrich", "llm", "rules.post", "gate"]`; `tests/observability/test_tracing.py:206`. No real Langfuse was running: `trace_id` is null in both reports and in today's live run. |
| 6 | Review decisions persist and export as labeled rows | MET | `tests/hitl/test_queue.py:127` (resolve stores decision), `:168` (exports as labeled record), `tests/api/test_review.py:156` (export matches labeled schema). `GET /review/export.jsonl` returned 200 (empty, no decisions made). |
| 7 | Improver gives >= 1 proposal with before/after scores; nothing changes until `--apply <id>` | MET | `triage improve --mock` today: 5 proposals (3 accepted, 2 rejected), e.g. `rule-cf1322aa severity_accuracy 0.727->0.767`; output `no source files were changed`. `rules.yaml` SHA256 prefix `66B93165053F` unchanged. `--apply does-not-exist` exits 1. Tests `tests/improver/test_improver.py:451,468,492`. |
| 8 | README: clone to first triaged ticket < 10 min; interview guide covers architecture, trade-offs, metrics, failure modes | NOT MEASURED (README timing) / MET (guide) | README has Docker and local quickstarts; timing not measured on a clean machine. `docs/interview-guide.md` sections: 2 What I built, 3 Design choices and trade-offs, 4 The metrics story, 5 Failure modes. |
| 9 | `pytest`, `ruff check`, `mypy src` pass | MET | See gates below. |

Counting rule for the headline: rows 1, 2a, 2b, 2c are NOT MET; rows 3c and 8 (README timing) are NOT MEASURED; the rest are MET. Rows 3b and 5 are met by tests only.

## Gates

Run from the project root with `uv run --no-sync`:

| Gate | Result |
|---|---|
| `python -m pytest -q` | `321 passed, 1 deselected in 14.40s` (live test deselected) |
| `pytest --cov=triage_hitl` | `TOTAL 3314 241 93%` (target 85%) |
| `python -m mypy src` | `Success: no issues found in 42 source files` |
| `ruff check src tests` | `All checks passed!` |
| `ruff format --check src tests` | `67 files already formatted` |

## README commands

Mock and offline commands ran from a scratch folder (`scratchpad/t14run`) so `reports/` and `data/triage.db` in the project were not touched. `reports/` paths are relative to the working directory; there is no output-dir flag.

| Command | Ran | Result |
|---|---|---|
| `triage --help` and `seed/simulate/run/eval/improve --help` | yes | All print help. Flags match the README table. |
| `triage seed` (twice) | yes, temp DB | `customers: 20 in file, 20 new`, `history: 198 in file, 198 new`; second run `0 new` (idempotent). |
| `uvicorn triage_hitl.api.app:app` | yes, port 8765 | `GET /health` 200 `{"status":"ok"}`, `GET /docs` 200, `GET /review` 200. |
| `triage simulate --limit 4 --rate 1/s --url http://127.0.0.1:8765` | yes, LIVE NIM | `done: 4 sent, 4 ok, 0 failed, 0 paged, 3 sent to review`. |
| `triage eval --mock --swarm 3` | yes | Same metrics as `reports/latest.json` (deterministic). |
| `triage improve --mock` | yes | 5 proposals, 3 accepted. Needs `data/labeled.jsonl` relative to the working directory. |
| `triage improve --apply <unknown>` | yes | `proposal 'does-not-exist' not found in reports\proposals`, exit 1. |
| `triage run` (default `--input data/tickets.jsonl`) | yes | `run: input file not found: data\tickets.jsonl`, exit 1. The default file does not exist in `data/`. |
| `triage eval` live (150 tickets), `improve` live | no | Cost and time; covered by the 12-ticket live sample. |
| `docker compose up --build`, `docker compose exec app triage seed/simulate` | no | Docker daemon not running. |

## Local live run (substitute for 3c, without Docker or Langfuse)

- Temp SQLite DB, `TRIAGE_DATA_DIR` = project `data/`, Langfuse keys unset (tracing no-op).
- 4 tickets from `data/seed/stream.jsonl` through `POST /tickets`:
  - `stream_001` sev1, triggers `ai_flagged,low_confidence`, 15061 ms (LLM budget exceeded)
  - `stream_002` sev4, no triggers, 8348 ms
  - `stream_003` sev1, trigger `rule`, 14238 ms
  - `stream_004` sev2, triggers `ai_flagged,low_confidence`, 15051 ms (LLM budget exceeded)
- `/review` page listed the 3 queued tickets with trigger names (`ai_flagged` 2, `low_confidence` 2, `rule` 1).
- SEV1 `stream_001` was not paged (`page.suppressed`), as the spec requires for low confidence.
- Server stopped afterwards.

## Docker

- `docker compose version`: `Docker Compose version v5.8.1`.
- `docker version`: client 29.10.1; server error `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine`. Docker Desktop was not running. It was not started for this check.
- Nothing was built or run. Criterion 3c stays NOT MEASURED.

## Known gaps and follow-ups

1. Latency (criterion 1): p95 ~15 s against < 5 s. Half of today's live calls hit the 15 s LLM budget and went to HITL as a fallback. Try a faster model or endpoint, smaller prompt or output, streaming, or lower `max_tokens`; then re-measure p95 on >= 50 tickets.
2. Accuracy (criterion 2): only mock numbers on the full 150 tickets. Run `triage eval --swarm 3` live on all 150 to get real accuracy, SEV1 recall and SEV4 precision. The 12-ticket live sample is too small (3 per class).
3. Docker (criterion 3c): start Docker Desktop and run the full compose flow on a clean checkout. Confirm `/review` fills and traces appear in local Langfuse (`pk-lf-local-demo`).
4. Langfuse (criterion 5): no real trace was observed. Verify one trace per ticket with the five spans in the Langfuse UI or API.
5. `triage run` default input `data/tickets.jsonl` does not exist. Add a sample file or change the default (for example to `data/seed/stream.jsonl`) and the README row.
6. `eval` and `improve` write to `reports/` relative to the working directory, with no flag to change it. `improve` also resolves the dataset path from the report relative to the working directory. Consider a `--reports-dir` flag.
7. 3b is proven in-process only. A browser check of the SSE page (open `/review`, post a ticket, see it appear) is still worth doing once.
8. README "clone to first ticket in < 10 minutes" not timed on a clean machine.
9. Approved improver proposals (`rule-cf1322aa`, `rule-32b18cc4`, `rule-17172d66`) are not applied; each was measured alone, not in combination.

## Follow-up fixes (2026-12-09)

- Item 5 fixed: `triage run` now defaults to `data/seed/stream.jsonl` (48 valid `TicketIn` lines). README and SPEC updated. Gates re-run: 321 passed, mypy clean, ruff clean.
- `.env.example` blank-key comment now says `POST /tickets` returns 503. `triage seed --help` now says it loads customers and resolved history only.

## Docker run (2026-12-09) — criterion 3c now MET

- Docker 29.10.1. `docker compose config --quiet` exit 0. `docker compose up --build -d` with APP_PORT=8088, LANGFUSE_PORT=3030: langfuse-db, langfuse, app all healthy.
- First build failed: build context read the locked ruflo file `.swarm/hnsw.index`. Fixed by adding `.swarm/`, `.claude-flow/`, `HANDOFF.md` to `.dockerignore`.
- Image: 348 MB, Python 3.12.16, runs as non-root user `app`.
- `docker compose exec app triage seed`: 20 customers, 198 history rows.
- `docker compose exec app triage simulate --rate 1/s --limit 5` (live NIM): 5 sent, 5 ok, 1 paged (SEV1 outage), 3 sent to review (rule; ai_flagged+low_confidence; ai_flagged+low_confidence+rule).
- GET /health 200; GET /review lists the 3 queued tickets; Langfuse API shows 5 `triage` traces, 5 observations each.
- NVIDIA_API_KEY passed from the host environment through a temporary compose override (`environment: - NVIDIA_API_KEY`), never written to a file. Note: compose itself only reads the key from `.env`.
- `docker compose down` (volumes kept).
