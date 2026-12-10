# Spec: Triage-HITL — V1

## Objective

Support engineers triage customer escalations by hand. Critical outages get buried, low-severity noise pages on-call, and context is re-gathered on every ticket.

Triage-HITL automates the first pass:

1. An AI agent (NVIDIA NIM) classifies, enriches, and routes each ticket.
2. Live HITL: as each ticket is triaged, it goes to a human reviewer in real time when any of three triggers fire:
   - **AI decides:** the agent sets `needs_human=true` itself (ambiguous, missing info, conflicting signals) or its confidence is below threshold.
   - **Rules decide:** a YAML rule marks the case for human review (e.g. enterprise customer + SEV1, security keyword, legal/data-loss mention).
   - **Disagreement:** the rule engine's severity floor and the AI's severity differ by two or more levels.
   The review page updates live (server-sent events) and shows which trigger fired and why.
3. Labeled evals and swarm judges prove accuracy.
4. Every step is traced (Langfuse) and every AI output is a typed class.
5. An AI improver proposes prompt and rule fixes from eval failures and human corrections.
6. Docs explain the system for interviews and day-to-day work.

Users:

- **Support engineer:** submits or receives tickets, reviews HITL queue.
- **On-call engineer:** gets paged only for real SEV1/SEV2.
- **Maintainer:** runs evals, reviews improver proposals.

## Assumptions

1. Python 3.12 backend service, no frontend framework. The review page is server-rendered HTML.
2. NVIDIA NIM via its OpenAI-compatible endpoint (`https://integrate.api.nvidia.com/v1`). Model is configurable; default `nvidia/nemotron-3.5-lightning-30b-a3b` (`meta/llama-3.3-70b-instruct` was retired by NVIDIA on 2026-08-26).
3. Langfuse Cloud or self-hosted, keys from env. Tracing is a no-op without keys.
4. SQLite for the review queue and ticket history. No Postgres in V1.
5. Tickets arrive by HTTP POST or a JSONL file. No Zendesk/Jira connector in V1.
6. Synthetic labeled dataset (~150 tickets) generated and hand-checked. No real customer data.
7. Paging is simulated (logged event), not a real PagerDuty call.
8. Everything runs with `docker compose up`: the app, plus self-hosted Langfuse and its Postgres. The app's own store stays SQLite on a volume.
9. Seed data: a `seed` command loads demo customers, past ticket history (for enrichment), the labeled eval set, and a stream of incoming demo tickets. `seed` loads customers and history; `simulate` then posts the demo stream through the real pipeline so the live HITL queue fills (needs the running app and an NVIDIA key).

## Tech Stack

- Python 3.12, `uv` for env and deps
- FastAPI, Uvicorn, Jinja2
- Pydantic v2, pydantic-settings
- `openai` SDK pointed at NIM
- `langfuse` Python SDK
- SQLModel on SQLite
- PyYAML for rules
- Server-sent events (`sse-starlette`) for the live review page
- Docker + Docker Compose (app, Langfuse, Langfuse Postgres)
- pytest, pytest-asyncio, respx (HTTP mocks), ruff, mypy

## Commands

```
Run all:   cp .env.example .env && docker compose up --build
Seed:      docker compose exec app triage seed   (or: uv run triage seed)
Demo feed: uv run triage simulate --rate 1/s   (streams demo tickets into the live queue)
Install:   uv sync
Dev:       uv run uvicorn triage_hitl.api.app:app --reload
Test:      uv run pytest -q
Coverage:  uv run pytest --cov=triage_hitl --cov-report=term-missing
Lint:      uv run ruff check . --fix && uv run ruff format .
Types:     uv run mypy src
Triage:    uv run triage run --input data/seed/stream.jsonl
Evals:     uv run triage eval --dataset data/labeled.jsonl --swarm 3
Improver:  uv run triage improve --report reports/latest.json
```

## Project Structure

```
src/triage_hitl/
  models/        core-models: Ticket, TriageResult, ReviewDecision, EvalRecord, Settings
  observability/ Langfuse wrapper, logging
  rules/         rule engine + rules.yaml
  agent/         NIM client, prompts/, enrichment
  hitl/          gate (AI / rule / disagreement triggers), queue store, live event bus, review service
  seed/          seed loader and demo ticket simulator
  api/           FastAPI app, routes, templates/
  evals/         metrics, runner, swarm judges
  improver/      failure analysis, proposal generation, accept/reject loop
  cli.py         `triage` entry point
data/            seed/ (customers, history, demo stream), labeled.jsonl (synthetic)
Dockerfile, docker-compose.yml, .env.example
reports/         eval and improver outputs (gitignored)
tests/           mirrors src/ layout
docs/            architecture.md, interview-guide.md, runbook.md, adr/
spec/            capability map and this spec
tasks/           plan.md, todo.md
```

## Code Style

ruff defaults, line length 100, full type hints, mypy strict on `src/`. AI output is always a Pydantic class, never a raw dict.

```python
class Severity(StrEnum):
    SEV1 = "sev1"  # customer-facing outage
    SEV2 = "sev2"
    SEV3 = "sev3"
    SEV4 = "sev4"  # noise / question


class TriageResult(BaseModel):
    ticket_id: str
    severity: Severity
    category: Category
    team: str
    summary: str = Field(max_length=500)
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str
    applied_rules: list[str] = []
    needs_human: bool = False          # set by the AI itself
    needs_human_reason: str | None = None


class HitlTrigger(StrEnum):
    AI_FLAGGED = "ai_flagged"          # model set needs_human
    LOW_CONFIDENCE = "low_confidence"
    RULE = "rule"                      # a rule demanded review
    DISAGREEMENT = "disagreement"      # rules vs AI severity gap >= 2
```

Naming: modules `snake_case`, classes `PascalCase`, one public service class per package.

## Testing Strategy

- pytest. Tests in `tests/` mirroring `src/`.
- Unit tests for models, rules, gate, and metrics. No network.
- NIM and Langfuse calls mocked with respx in unit tests.
- One opt-in live test per external service, marked `@pytest.mark.live`, skipped without keys.
- Evals are not unit tests. They run through the CLI and write `reports/*.json`.
- Coverage target: 85% on `src/` excluding `cli.py`.

## Boundaries

- **Always:** validate every LLM response into a Pydantic class; retry once on validation failure, then route to HITL. Trace every LLM call. Run tests and ruff before marking a task done.
- **Ask first:** adding dependencies beyond the stack above, changing the `TriageResult` schema, changing severity definitions, letting the improver write files.
- **Never:** commit API keys or `.env`. Use real customer data. Auto-page on a low-confidence result. Let the improver apply a change without human approval.

## Success Criteria

1. `POST /tickets` returns a `TriageResult` in under 5 s p95 against NIM.
2. On `data/labeled.jsonl`: severity accuracy ≥ 85%, SEV1 recall ≥ 95%, SEV4 noise precision ≥ 90%.
3. HITL routes ≤ 25% of tickets, and every SEV1 under 0.8 confidence goes to a human.
3a. Each of the three HITL triggers (AI flag, rule, disagreement) has a test that routes a ticket to the queue, and the queue item records which trigger fired.
3b. A ticket that needs review appears on the open review page within 2 s of triage, without a page reload.
3c. On a clean machine, `docker compose up --build`, then `triage seed`, then `triage simulate` gives a working app, a filled review queue, and traces visible in local Langfuse.
4. Swarm eval runs 3 judges in parallel and reports per-ticket agreement and Cohen's kappa against labels.
5. Every triage produces one Langfuse trace with spans for rules, LLM call, and gate.
6. Human review decisions persist and are exported as new labeled rows.
7. The improver produces at least one proposal with before/after eval scores, and nothing changes until approved via `triage improve --apply <id>`.
8. README gets a new user from clone to first triaged ticket in under 10 minutes. The interview guide covers architecture, trade-offs, metrics, and failure modes.
9. `uv run pytest`, `ruff check`, and `mypy src` all pass.

## Out of Scope (Deferred)

- Zendesk/Jira/Slack connectors: integration work, not core to proving triage.
- Real PagerDuty paging: simulated is enough for V1.
- Vector DB for enrichment: V1 uses keyword/TF-IDF similarity over SQLite history.
- Fine-tuning a model: prompt and rule improvement first.
- Multi-tenant auth on the review page: single-user local tool in V1.
- Postgres for the app store and deployment to cloud.

## Open Questions

1. You chose "Different tech stack" with no details. This version adds Docker Compose and SSE only. Any other stack change?
2. NIM model: resolved. Default is `nvidia/nemotron-3.5-lightning-30b-a3b`; override with `TRIAGE_NIM_MODEL`.
