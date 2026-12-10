# Tasks: Triage-HITL — V1

Spec: `spec/SPEC.md`. Plan: `tasks/plan.md`.

Every task's verification includes: `uv run pytest -q`, `uv run ruff check .`, `uv run mypy src`.
Each task touches only the files listed under it, plus its own tests.

---

## T1: Scaffold project, core models, CLI shell, API shell

**Description:** Create the `uv` project, package layout, all shared Pydantic models and settings, the `triage` CLI with every command declared, and the FastAPI app with stub routers. This freezes the contract every other task builds on.

**Acceptance criteria:**
- [x] Models exist: `Ticket`, `Customer`, `Severity`, `Category`, `TriageResult`, `HitlTrigger`, `ReviewItem`, `ReviewDecision`, `EvalRecord`, `Settings` (pydantic-settings, env prefix `TRIAGE_`, plus `NVIDIA_API_KEY`, `LANGFUSE_*`).
- [x] `triage --help` lists `run`, `seed`, `simulate`, `eval`, `improve`; each lazily imports `triage_hitl.<module>.commands` and prints "not implemented" until filled.
- [x] `GET /health` returns `{"status": "ok"}`; `tickets` and `review` routers exist as empty stubs.

**Verification:** model validation tests (bounds, enums, round-trip JSON); `uv run triage --help`; TestClient hits `/health`.

**Dependencies:** None

**Files:** `pyproject.toml`, `src/triage_hitl/models/__init__.py`, `src/triage_hitl/cli.py`, `src/triage_hitl/api/app.py`, `src/triage_hitl/api/routes/{health,tickets,review}.py`, `tests/models/test_models.py`

**Scope:** M

---

## T2: Rule engine with YAML rules

**Description:** Deterministic rules loaded from `rules.yaml`. Pre-rules set severity floors and tags from keywords and customer tier. Post-rules enforce overrides, noise suppression, and HITL-required flags.

**Acceptance criteria:**
- [x] `RuleEngine.pre(ticket) -> RuleOutcome` and `RuleEngine.post(ticket, result) -> RuleOutcome`; `RuleOutcome` holds `severity_floor`, `force_severity`, `require_human` with reason, and `applied_rules`.
- [x] Default rules cover: outage keywords → SEV1 floor; enterprise + SEV1 → require human; security/data-loss/legal keywords → require human; known noise patterns (password reset, how-to) → SEV4 cap.
- [x] Invalid YAML fails at load with a clear error naming the rule.

**Verification:** table-driven tests per rule; bad-YAML test.

**Dependencies:** T1

**Files:** `src/triage_hitl/rules/engine.py`, `src/triage_hitl/rules/rules.yaml`, `tests/rules/test_engine.py`

**Scope:** S

---

## T3: Observability wrapper

**Description:** One tracing API over Langfuse, with a no-op fallback when keys are missing or Langfuse is down. Structured JSON logging.

**Acceptance criteria:**
- [x] `tracer.trace(name, **meta)` context manager and `tracer.span(...)` / `tracer.generation(...)` helpers.
- [x] No keys → no-op tracer, no exceptions, one warning log at startup.
- [x] Langfuse errors never fail a triage.

**Verification:** tests for no-op mode and for a Langfuse client that raises.

**Dependencies:** T1

**Files:** `src/triage_hitl/observability/tracing.py`, `src/triage_hitl/observability/logging.py`, `tests/observability/test_tracing.py`

**Scope:** S

---

## T4: Docker Compose infra

**Description:** Container image for the app and a Compose file with the app, self-hosted Langfuse (v2), and Langfuse's Postgres.

**Acceptance criteria:**
- [x] `Dockerfile` builds a slim Python 3.12 image with `uv`, runs Uvicorn on port 8000, non-root user.
- [x] `docker-compose.yml` runs `app`, `langfuse`, `langfuse-db`, with health checks, a named volume for SQLite at `/data`, and app depending on Langfuse health.
- [x] `.env.example` lists every variable with comments; `.gitignore` and `.dockerignore` exclude `.env`, `reports/`, `*.db`.

**Verification:** `docker compose config` passes; if Docker is available, `docker compose build app` succeeds.

**Dependencies:** T1

**Files:** `Dockerfile`, `docker-compose.yml`, `.env.example`, `.dockerignore`, `.gitignore`

**Scope:** M

---

## T5: NIM triage agent with typed output

**Description:** Client for NVIDIA NIM through the `openai` SDK. Versioned prompt file. JSON-mode call validated into `TriageResult`, one retry, then fallback to a HITL-flagged result. Traced as a Langfuse generation.

**Acceptance criteria:**
- [x] `TriageAgent.classify(ticket, context) -> TriageResult`, including `confidence`, `needs_human`, `needs_human_reason`.
- [x] Prompt in `agent/prompts/triage_v1.md`, loaded by version from settings.
- [x] Invalid output twice → result with `needs_human=True`, `needs_human_reason="invalid_output"`.

**Verification:** respx-mocked tests for valid output, one bad then good, two bad; one `@pytest.mark.live` test.

**Dependencies:** T2, T3

**Files:** `src/triage_hitl/agent/client.py`, `src/triage_hitl/agent/triage.py`, `src/triage_hitl/agent/prompts/triage_v1.md`, `tests/agent/test_triage.py`

**Scope:** M

---

## T6: Pipeline, enrichment, and POST /tickets

**Description:** `TriagePipeline` runs pre-rules → enrichment → agent → post-rules, inside one trace. Enrichment finds the top-3 similar past tickets with TF-IDF. Exposed as `POST /tickets` and `triage run --input file.jsonl`. Simulated paging is logged for SEV1/SEV2 that do not need a human.

**Acceptance criteria:**
- [x] Final severity respects the rule floor and force; `applied_rules` lists every rule that fired.
- [x] `POST /tickets` returns `PipelineOutcome` JSON (final `TriageResult` in `result`) and stores ticket + result in SQLite.
- [x] One trace per ticket with spans `rules.pre`, `enrich`, `llm`, `rules.post`.

**Verification:** pipeline tests with mocked agent; API test via TestClient.

**Dependencies:** T5

**Files:** `src/triage_hitl/pipeline.py`, `src/triage_hitl/agent/enrich.py`, `src/triage_hitl/store.py`, `src/triage_hitl/api/routes/tickets.py`, `tests/test_pipeline.py`

**Scope:** M

---

## T7: HITL gate with three triggers and queue store

**Description:** Gate evaluates the final result and returns triggers: `AI_FLAGGED`, `LOW_CONFIDENCE` (threshold from settings, stricter for SEV1 at 0.8), `RULE`, `DISAGREEMENT` (rule floor vs AI severity gap ≥ 2). Queued items go to SQLite and are published on the event bus. Paging is suppressed while a ticket waits for review.

**Acceptance criteria:**
- [x] Each trigger has its own test that queues a ticket and records the trigger and reason.
- [x] Event bus publishes `review.created` on enqueue.
- [x] Pipeline calls the gate (single hook in `pipeline.py` exposed by T6 as `on_result`).

**Verification:** gate unit tests; queue store tests; bus subscriber test.

**Dependencies:** T6

**Files:** `src/triage_hitl/hitl/gate.py`, `src/triage_hitl/hitl/queue.py`, `src/triage_hitl/hitl/events.py`, `tests/hitl/test_gate.py`, `tests/hitl/test_queue.py`

**Scope:** M

---

## T8: Live review page and label export

**Description:** Server-rendered review page that updates over SSE. Reviewer sees ticket, AI result, triggers with reasons, and similar tickets; accepts or corrects severity, category, and team. Decisions persist and export as labeled rows.

**Acceptance criteria:**
- [x] `GET /review` page, `GET /review/stream` SSE, `POST /review/{id}/decision`.
- [x] A newly queued ticket appears on an open page within 2 s without reload.
- [x] `GET /review/export.jsonl` returns decisions in the `labeled.jsonl` schema.

**Verification:** API tests for decision and export; SSE test reads one event after enqueue.

**Dependencies:** T7

**Files:** `src/triage_hitl/api/routes/review.py`, `src/triage_hitl/api/templates/review.html`, `src/triage_hitl/hitl/service.py`, `tests/api/test_review.py`

**Scope:** M

---

## T9: Seed data and demo simulator

**Description:** Synthetic seed files and commands. `triage seed` loads customers and ticket history into SQLite. `triage simulate --rate 1/s` posts demo tickets to the running API so the live queue fills.

**Acceptance criteria:**
- [x] `data/seed/customers.json` (~20 customers, mixed tiers), `data/seed/history.jsonl` (~200 resolved tickets), `data/seed/stream.jsonl` (~50 incoming tickets, including ones that hit each HITL trigger).
- [x] `triage seed` is idempotent.
- [x] `triage simulate` respects `--rate` and `--limit`.

**Verification:** seed idempotency test; simulator test against TestClient.

**Dependencies:** T6

**Files:** `data/seed/customers.json`, `data/seed/history.jsonl`, `data/seed/stream.jsonl`, `src/triage_hitl/seed/commands.py`, `tests/seed/test_seed.py`

**Scope:** M

---

## T10: Labeled dataset, metrics, eval runner

**Description:** ~150 synthetic labeled tickets with hard cases. Metrics: severity accuracy, SEV1 recall, SEV4 precision, category accuracy, HITL rate, invalid-output rate, confusion matrix. `triage eval` writes `reports/eval-<timestamp>.json` and `reports/latest.json`.

**Acceptance criteria:**
- [x] `data/labeled.jsonl` schema matches T8 export.
- [x] Metrics are pure functions with unit tests on hand-built cases.
- [x] `triage eval --mock` runs the harness without NIM.

**Verification:** metric tests; `uv run triage eval --dataset data/labeled.jsonl --mock` writes a report.

**Dependencies:** T6

**Files:** `data/labeled.jsonl`, `src/triage_hitl/evals/metrics.py`, `src/triage_hitl/evals/runner.py`, `src/triage_hitl/evals/commands.py`, `tests/evals/test_metrics.py`

**Scope:** M

---

## T11: Swarm judges and agreement

**Description:** `--swarm N` runs N LLM judges in parallel (different prompts/temperatures) that grade each triage result. Report per-ticket judge agreement and Cohen's kappa of the system vs labels and of judges vs labels.

**Acceptance criteria:**
- [x] Judges run concurrently with `asyncio.gather` and a concurrency limit.
- [x] Cohen's kappa implemented and tested against a known example.
- [x] Report includes tickets where judges disagree, for the improver.

**Verification:** kappa tests; swarm test with mocked judges.

**Dependencies:** T10

**Files:** `src/triage_hitl/evals/swarm.py`, `src/triage_hitl/evals/agreement.py`, `src/triage_hitl/agent/prompts/judge_v1.md`, `tests/evals/test_swarm.py`

**Scope:** M

---

## T12: AI improver

**Description:** Reads the latest eval report and exported human decisions, clusters failures, and asks the LLM for proposals: prompt edits (new prompt version file) or rule additions (YAML patch). Each proposal is evaluated against the dataset and kept only if it improves the target metric without lowering SEV1 recall. Nothing is applied until `triage improve --apply <id>`.

**Acceptance criteria:**
- [x] `triage improve --report reports/latest.json` writes `reports/proposals/<id>.json` with diff, rationale, and before/after metrics.
- [x] Proposals that lower SEV1 recall are rejected and recorded as rejected.
- [x] `--apply <id>` writes the prompt version or rule patch; without it, no source file changes.

**Verification:** tests with mocked LLM and mocked eval runner: accept path, reject path, no-write without `--apply`.

**Dependencies:** T7, T8, T11

**Files:** `src/triage_hitl/improver/analyze.py`, `src/triage_hitl/improver/propose.py`, `src/triage_hitl/improver/commands.py`, `src/triage_hitl/agent/prompts/improver_v1.md`, `tests/improver/test_improver.py`

**Scope:** M

---

## T13: Docs

**Description:** Documentation for setup, interviews, and daily work, written against the code as built.

**Acceptance criteria:**
- [x] `README.md`: pitch, architecture diagram (Mermaid), quickstart (Docker and local), commands, metrics table, project layout.
- [x] `docs/architecture.md` (pipeline, HITL triggers, data model, tracing) and `docs/interview-guide.md` (problem, design choices and trade-offs, metrics story, failure modes, likely questions with answers).
- [x] `docs/runbook.md` (daily review workflow, running evals, approving improver proposals, tuning thresholds/rules, troubleshooting) and `docs/adr/` with ADRs for: rules→LLM→rules, SQLite, SSE, TF-IDF enrichment, improver approval gate.

**Verification:** every command in README runs as written; links resolve.

**Dependencies:** T12

**Files:** `README.md`, `docs/architecture.md`, `docs/interview-guide.md`, `docs/runbook.md`, `docs/adr/*.md`

**Scope:** M

---

## T14: End-to-end verification

**Description:** Main session checks every spec success criterion and records the result.

**Acceptance criteria:**
- [x] Each spec success criterion marked met, not met, or not measured, with evidence.
- [x] Full test, lint, and type runs pass.

**Dependencies:** T13

**Files:** `tasks/verification.md`

**Scope:** S
