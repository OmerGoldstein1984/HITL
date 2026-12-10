# 7. Code map

All code is in `src/triage_hitl/`. Tests in `tests/` use the same folder names.

## Read in this order (1 hour)

| # | File | Why | Look for |
|---|---|---|---|
| 1 | `models/__init__.py` | The shapes of all data | `Severity`, `Ticket`, `TriageResult`, `HitlTrigger`, `Settings` |
| 2 | `rules/rules.yaml` | The safety rules, in plain words | `stage: pre` and `stage: post` |
| 3 | `pipeline.py` | **The heart.** Every ticket goes through here | `TriagePipeline.process()`, `page_blockers()` |
| 4 | `agent/prompts/triage_v1.md` | What we tell the AI | Severity definitions, output JSON |
| 5 | `agent/triage.py` | Talking to the AI | `TriageAgent.classify()`, `_fail_safe()` |
| 6 | `hitl/gate.py` | When a person must check | `evaluate()` |
| 7 | `evals/metrics.py` | How we score the AI | `TARGETS`, `sev1_recall()` |
| 8 | `evals/swarm.py` | AI judges | `PERSONAS`, `run_swarm()` |
| 9 | `improver/propose.py` | Self-improvement | `decide()` |

## The whole folder

```
src/triage_hitl/
  models/__init__.py   Data shapes (Pydantic) and Settings (reads .env)
  pipeline.py          TriagePipeline: rules -> enrich -> LLM -> rules -> gate -> page -> store
  cli.py               The `triage` command: run, seed, simulate, eval, improve
  store.py             SQLite tables: customers, tickets, triages, history

  rules/
    engine.py          RuleEngine: pre(), post(), apply() (force > cap > floor)
    rules.yaml         The rules themselves

  agent/
    client.py          Makes the OpenAI-style client for NVIDIA NIM
    triage.py          TriageAgent: prompt -> AI -> validate -> retry once -> fail-safe
    enrich.py          TF-IDF: find 3 similar past tickets
    commands.py        `triage run`
    prompts/
      triage_v1.md     Instructions for sorting
      judge_v1.md      Instructions for the AI judges
      improver_v1.md   Instructions for the improver

  hitl/
    gate.py            The 4 triggers, and GateHook that queues tickets
    queue.py           ReviewQueue: the `reviews` table (enqueue, resolve, export)
    events.py          EventBus: tells open review pages about changes
    service.py         ReviewService: what the review page calls

  api/
    app.py             FastAPI app
    routes/health.py   GET /health
    routes/tickets.py  POST /tickets, GET /tickets/{id}
    routes/review.py   GET /review, /review/stream (live), /review/export.jsonl,
                       POST /review/{id}/decision
    templates/         review.html

  evals/
    runner.py          Runs the pipeline on labeled tickets, finds failures
    metrics.py         Accuracy, precision, recall, F1, HITL rate, goals
    agreement.py       Cohen, weighted and Fleiss kappa, majority vote
    swarm.py           The 3 AI judges
    mock.py            Fake AI for free, offline tests
    commands.py        `triage eval`

  improver/
    analyze.py         Groups failures into patterns (clusters)
    propose.py         Asks the AI for fixes, tests each, decide()
    commands.py        `triage improve`, `--apply`

  observability/
    tracing.py         Langfuse tracer (or a do-nothing tracer if no keys)
    logging.py         JSON logs

  seed/                Demo data: `triage seed`, `triage simulate`
```

## How a ticket moves through the code

```mermaid
flowchart TD
    A["api/routes/tickets.py<br/>POST /tickets"] --> B["pipeline.py<br/>TriagePipeline.process()"]
    B --> C["rules/engine.py<br/>RuleEngine.pre()"]
    C --> D["agent/enrich.py<br/>Enricher.similar()"]
    D --> E["agent/triage.py<br/>TriageAgent.classify()"]
    E --> F["rules/engine.py<br/>post() then apply()"]
    F --> G["hitl/gate.py<br/>GateHook -> evaluate()"]
    G -->|triggers| H["hitl/queue.py<br/>ReviewQueue.enqueue()"]
    H --> I["hitl/events.py<br/>EventBus -> /review/stream"]
    G --> J["pipeline.py<br/>page_blockers() -> page or not"]
    J --> K["store.py<br/>save ticket + triage"]
```

## Things that surprise new people

- **The gate is loaded by name.** `default_hooks()` in `pipeline.py` imports `triage_hitl.hitl.gate` at runtime. If that import fails, the app only logs a warning and runs with no review queue. `page_blockers()` still stops unsure pages.
- **One worker only.** The `EventBus` lives in memory. Two app processes would not see each other's events.
- **Rules are data, not code.** Change `rules.yaml`, restart the app. No Python needed.
- **Post rules see the severity after pre rules.** If the AI says SEV2 and a pre rule raises it to SEV1, post rules see SEV1.
- **The tracer never breaks the app.** No Langfuse keys, or Langfuse down? Tracing turns off, sorting continues.
- **Ticket text is untrusted.** The prompt tells the AI never to follow instructions inside a ticket.

## Tests

| Folder | Tests |
|---|---|
| `tests/rules/` | Every rule, clamping, YAML errors |
| `tests/test_pipeline.py` | The full flow with a fake AI: paging, timeouts, fail-safe |
| `tests/agent/` | Prompt, JSON parsing, retry, enrichment. `test_live.py` calls the real AI (skipped without a key) |
| `tests/hitl/` | Triggers, queue, events |
| `tests/api/` | The web endpoints |
| `tests/evals/` | Metrics, kappa, judges, runner |
| `tests/improver/` | Analyze, propose, decide, apply |

Run all: `uv run pytest -q`. On this Windows machine use `uv run python -m pytest -q`.
