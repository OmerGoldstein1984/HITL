# Triage-HITL: full project write-up

A production-shaped AI system that triages B2B support tickets with an LLM, keeps humans in control of risky decisions, and measures and improves itself. This document explains the business, the flow, the code, every term, and the trade-offs, so the project can be presented end to end.

Contents

1. [Business problem](#1-business-problem)
2. [Solution at a glance](#2-solution-at-a-glance)
3. [The flow, step by step](#3-the-flow-step-by-step)
4. [Human in the loop](#4-human-in-the-loop)
5. [Evals and LLM judges](#5-evals-and-llm-judges)
6. [The AI improver](#6-the-ai-improver)
7. [Observability](#7-observability)
8. [Code map: the functions that matter](#8-code-map-the-functions-that-matter)
9. [Data](#9-data)
10. [Testing and quality gates](#10-testing-and-quality-gates)
11. [Deployment](#11-deployment)
12. [Results, honestly](#12-results-honestly)
13. [Design decisions and trade-offs](#13-design-decisions-and-trade-offs)
14. [Glossary](#14-glossary)
15. [Presenting it (FDE angle)](#15-presenting-it-fde-angle)

---

## 1. Business problem

A B2B SaaS company (software sold to other companies) receives hundreds of support tickets a day. For each ticket someone must decide:

| Question | Field | Values |
|---|---|---|
| How bad is it? | `severity` | `sev1` .. `sev4` |
| What kind of problem? | `category` | `outage`, `performance`, `bug`, `billing`, `security`, `data_loss`, `account_access`, `feature_request`, `how_to`, `other` |
| Who fixes it? | `team` | `platform`, `payments`, `identity`, `data`, `security`, `support` |

This sorting is **triage**.

### Severity levels

| Level | Meaning | Action |
|---|---|---|
| SEV1 | Outage or data loss for many users | Page on-call now |
| SEV2 | Core feature broken with no workaround, or one enterprise customer blocked | Page on-call |
| SEV3 | Limited impact, or a workaround exists | Normal backlog |
| SEV4 | Question, how-to, feature request, noise | Answer when there is time |

### What mistakes cost

| Mistake | Effect |
|---|---|
| Emergency filed as minor (missed SEV1) | Site stays down, churn, SLA credits for enterprise contracts |
| Minor filed as emergency (false page) | Engineers woken for nothing, alert fatigue, real alerts get ignored |
| Slow triage | Customers wait, support backlog grows |

So the two product requirements are: **never miss an emergency** and **never cry wolf**, while keeping the share of tickets sent to humans low enough that automation is still worth it.

### Success targets (from the spec)

| Metric | Target | Why |
|---|---|---|
| Severity accuracy | ≥ 0.85 | Overall correctness |
| SEV1 recall | ≥ 0.95 | Catch emergencies (the costliest miss) |
| SEV4 precision | ≥ 0.90 | "Noise" really is noise, so it is safe to deprioritize |
| HITL rate | ≤ 0.25 | Humans review at most a quarter of tickets |
| Every SEV1 below 0.8 confidence goes to a human | always | Safety rule |
| `POST /tickets` p95 | < 5 s | Responsiveness |

### Users

| Who | Uses |
|---|---|
| On-call engineer | Receives pages for confident SEV1/SEV2 |
| Support reviewer | Works the `/review` queue: accept or correct |
| AI engineer | Runs evals, reads reports, approves improver proposals, edits rules |
| Manager | Reads scores to decide whether the AI can be trusted |

---

## 2. Solution at a glance

```
ticket ─► pre-rules ─► enrich ─► LLM ─► post-rules ─► HITL gate ─┬─► review queue ─► human ─► labels
                                                                 ├─► page on-call (confident SEV1/2)
                                                                 └─► done (confident SEV3/4)

labels + eval set ─► triage eval (+ judge swarm) ─► report ─► triage improve ─► proposal ─► human --apply
```

The design principle is **layered safety**: the LLM does the understanding, deterministic rules set hard limits, validation rejects malformed output, a fail-safe handles errors, and a human decides anything uncertain. No single layer has to be perfect.

---

## 3. The flow, step by step

All of this happens in `TriagePipeline.process` (`src/triage_hitl/pipeline.py`). Each step is a span in one Langfuse trace.

### 3.1 Intake

`POST /tickets` (`api/routes/tickets.py`) accepts `subject`, `body`, `customer_id` and optional `customer_tier`. If the tier is missing it is looked up in the customer table. `TicketIn.to_ticket` fills an id and timestamp.

### 3.2 Pre-rules (`rules.pre`)

`RuleEngine.pre` evaluates `stage: pre` rules from `rules/rules.yaml`. They only see the ticket:

| Rule | When | Then |
|---|---|---|
| `outage-keywords` | "down", "outage", "500 error", "cannot log in", ... | severity floor SEV1 |
| `enterprise-tier` | customer is enterprise | floor SEV3, tag `enterprise` |
| `noise-patterns` | "password reset", "how do i", "feature request", ... | cap SEV4, tag `noise` |

Keywords match whole words, case-insensitive. Several floors or caps combine by "most severe wins". Rules are validated by Pydantic on load (unknown fields, empty conditions, and duplicate ids are errors).

### 3.3 Enrichment (`enrich`)

`Enricher.similar` (`agent/enrich.py`) finds the top 3 resolved past tickets with cosine similarity ≥ 0.1 over TF-IDF vectors. It is plain Python, no vector DB. The index is cached and rebuilt only when the history table size changes. This is a minimal **RAG**: retrieved examples go into the prompt so the model can follow precedent.

### 3.4 LLM triage (`llm`)

`TriageAgent.classify` (`agent/triage.py`):

1. `render_messages` fills the versioned prompt `agent/prompts/triage_v1.md` (system part + user part split at `<!-- user -->`) with the ticket, tier, rule tags, floor/cap, and similar tickets.
2. Calls NVIDIA NIM through the `openai` SDK (`agent/client.py`), `temperature=0`, `response_format=json_object`.
3. `parse_output` strips markdown fences/prose and validates the JSON into `LlmTriageOutput` (enums, known team, confidence 0..1, summary ≤ 500 chars).
4. If invalid: **one repair retry** that sends the validation error back to the model.
5. If still invalid, or the API fails: `fail_safe_result` returns severity = rule floor or SEV2, confidence 0, `needs_human=True`. It never raises except for missing configuration.

The pipeline wraps the call in a **15 s budget** (`LLM_BUDGET_S`). A timeout, or any unexpected exception from the classifier, also yields the fail-safe. Only a configuration error (`NimConfigError`, no API key) propagates, and the API turns it into a 503.

The prompt tells the model to ignore instructions inside the ticket (prompt-injection defense) and not to default to high confidence (calibration).

### 3.5 Post-rules (`rules.post`)

`RuleEngine.post` runs `stage: post` rules, which also see the AI's category and severity:

| Rule | When | Then |
|---|---|---|
| `enterprise-sev1-confirm` | enterprise and SEV1 | require human |
| `security-keywords` | "breach", "leaked", "unauthorized access", ... | require human, tag `security` |
| `data-loss-legal` | "deleted data", "data loss", legal words | require human |

`RuleEngine.apply` then clamps the AI severity into [floor, cap]. If a floor and cap conflict, the floor wins (safety first) and `conflict:floor_over_cap` is recorded.

### 3.6 HITL gate (`gate`)

See section 4. Produces a list of `TriggerHit`s; if non-empty, the ticket is queued for review.

### 3.7 Paging

`page_blockers` lists reasons not to page. A final SEV1/SEV2 is paged (a `page.simulated` log event) only if there are no triggers, the AI did not flag itself, no rule requires a human, and confidence is above the threshold. This check is independent of the gate, so the "never page on low confidence" guarantee holds even if the gate were removed.

### 3.8 Persistence and response

The ticket and its latest triage are saved to SQLite (`store.py`). The API returns a `PipelineOutcome`: final result, raw AI severity, rule outcomes, similar tickets, triggers, paged flag, trace id, latency.

---

## 4. Human in the loop

### 4.1 The four triggers (`hitl/gate.py::evaluate`)

| Trigger | Fires when |
|---|---|
| `ai_flagged` | The model set `needs_human=true` (or the fail-safe fired) |
| `low_confidence` | Confidence below 0.7, or below 0.8 when the final severity is SEV1 |
| `rule` | A post-rule demanded review (enterprise SEV1, security, legal) |
| `disagreement` | Raw AI severity is 2+ levels away from a rule floor or cap |

Triggers are de-duplicated and ordered. If the gate hook crashes, the pipeline turns the error into a `rule` trigger so the ticket is still not paged (fail closed).

### 4.2 The review queue (`hitl/queue.py`)

`ReviewQueue` stores items in a SQLite `reviews` table. `enqueue` creates an item or refreshes the pending item for the same ticket. `resolve` uses a single conditional `UPDATE ... WHERE status='pending'`, so two reviewers cannot both resolve one item (the second gets HTTP 409).

### 4.3 Live page (`api/routes/review.py`, `hitl/service.py`, `hitl/events.py`)

- `GET /review` renders pending items with similar past tickets.
- `GET /review/stream` is a **Server-Sent Events** stream. The queue publishes `review.created` / `review.resolved` on an in-process `EventBus`; each browser tab is a subscriber with a bounded buffer (slow tabs drop old events instead of blocking).
- `POST /review/{id}/decision` accepts a form or JSON: `accept` keeps the AI answer, `correct` overrides severity/category/team.
- `GET /review/export.jsonl` exports every decision in the labeled-dataset schema, so human corrections become new eval data.

---

## 5. Evals and LLM judges

### 5.1 Labeled evals (`evals/runner.py`, `evals/metrics.py`)

`triage eval` runs the real pipeline (no DB writes, nothing queued) over `data/labeled.jsonl` (150 synthetic tickets with expected severity, category, team, including deliberately hard cases). It writes `reports/eval-<UTC>.json` and `reports/latest.json` with:

- headline metrics and pass/fail against targets
- per-severity precision, recall, F1 and a 4×4 confusion matrix
- HITL rate, invalid-output rate, pages, p50/p95 latency
- per-ticket rows and a `failures` list with failure kinds: `wrong_severity`, `missed_sev1`, `false_page`, `invalid_output`, `wrong_category`, `wrong_team`

`--mock` swaps the LLM for `MockClassifier`, a deterministic keyword classifier, so the whole loop runs offline and in CI.

### 5.2 Judge swarm (`evals/swarm.py`, `evals/agreement.py`)

`--swarm N` adds N **LLM-as-a-judge** graders. Judges cycle through three personas (`oncall_sre`, `support_lead`, `skeptic`) and temperatures (0, 0.3, 0.7) so they disagree in useful ways. Each judge returns its own severity verdict for each ticket.

Agreement statistics (pure stdlib):

| Statistic | Answers |
|---|---|
| Cohen's kappa (system vs labels) | Does the system agree with gold labels beyond chance? |
| Quadratic-weighted kappa | Same, but a 3-level miss counts far more than a 1-level miss |
| Majority vote accuracy / kappa | Is the judges' consensus trustworthy? |
| Mean pairwise judge kappa, Fleiss' kappa | Do the judges agree with each other? Low agreement means the label itself is ambiguous |
| Judge disagreements | Tickets where judges split; candidates for human relabeling |

Why judges at all: labeled data is scarce and expensive. Judges scale review to unlabeled traffic, and their agreement tells you when to trust them.

---

## 6. The AI improver

`triage improve` closes the loop (`improver/`):

1. **Analyze** (`analyze.py`): cluster the report's failures by `severity_pair` (expected→got), `rule_override`, `category_pair`, `tier`, `judge_disagreement`, and optionally `human_correction` (from exported review decisions).
2. **Propose** (`propose.py`): an LLM (or `MockProposer`) receives the metrics, clusters, current `rules.yaml` and prompt, and returns up to 5 proposals: `rule_change` (add/replace/remove a rule) or `prompt_edit` (a new prompt version).
3. **Validate**: a rule patch must load through the real `RuleEngine`; a prompt edit must be a new version (`v2`, `v3`...), render with the known placeholders, and keep `$subject` and `$body`.
4. **Measure**: each candidate is evaluated on the labeled set with `run_eval`.
5. **Decide** (`decide`): accept only if the target metric (default severity accuracy) improves **and** the guard metric, SEV1 recall, does not drop.
6. **Record**: `reports/proposals/<id>.json` with rationale, diff, before/after metrics, verdict.
7. **Apply**: nothing changes until a human runs `triage improve --apply <id>`, which writes the patched `rules.yaml` (refusing if it changed since the proposal, checked by SHA-256) or the new `triage_vN.md` (activated by setting `TRIAGE_PROMPT_VERSION`). Rejected or already-applied proposals are refused.

`apply_rule_patch` edits YAML text in place, keeping comments and layout, so diffs stay reviewable.

---

## 7. Observability

- **Tracing** (`observability/tracing.py`): one Langfuse trace per ticket with spans `rules.pre`, `enrich`, `llm` (a generation with model, input, output, token usage), `rules.post`, `gate`. If Langfuse keys are missing or the client errors, a no-op tracer keeps the app running; each Langfuse error type is logged once.
- **Logs** (`observability/logging.py`): one JSON object per line with structured fields (`ticket_id`, `severity`, `triggers`, `paged`, `trace_id`, `latency_ms`). Key events: `page.simulated`, `page.suppressed`, `review.queued`, `review.resolved`, `NIM call done`.

---

## 8. Code map: the functions that matter

| File | Function / class | Role |
|---|---|---|
| `pipeline.py` | `TriagePipeline.process` | The whole flow for one ticket |
| `pipeline.py` | `page_blockers` | Paging safety check |
| `pipeline.py` | `build_pipeline` | Wires the production pipeline |
| `models/__init__.py` | `Ticket`, `TriageResult`, `Severity`, `ReviewItem`, `Settings.threshold_for` | Domain vocabulary |
| `rules/engine.py` | `RuleEngine.pre/post/apply` | Deterministic guardrails |
| `agent/triage.py` | `TriageAgent.classify`, `render_messages`, `parse_output`, `fail_safe_result` | LLM call, validation, retry, fallback |
| `agent/prompting.py` | `load_prompt_file`, `extract_json` | Shared prompt loading and JSON extraction |
| `agent/enrich.py` | `Enricher.similar` | TF-IDF retrieval |
| `hitl/gate.py` | `evaluate`, `GateHook` | HITL triggers and enqueue |
| `hitl/queue.py` | `ReviewQueue.enqueue/resolve/decisions` | Review persistence, exactly-once resolve |
| `hitl/service.py` | `ReviewService.decide/stream/export_lines` | Review logic, independent of FastAPI |
| `hitl/events.py` | `EventBus`, `Subscription` | In-process pub/sub for SSE |
| `api/routes/*.py` | `create_ticket`, `review_page`, `review_stream`, `decide` | HTTP surface |
| `evals/runner.py` | `run_eval`, `failure_kinds`, `write_report` | Eval runs |
| `evals/metrics.py` | `compute_metrics`, `check_targets` | Scores vs targets |
| `evals/swarm.py` | `run_swarm`, `summarize_swarm`, `LlmJudge`, `MockJudge` | Judge swarm |
| `evals/agreement.py` | `cohen_kappa`, `weighted_kappa`, `fleiss_kappa` | Agreement math |
| `improver/analyze.py` | `analyze` | Failure clustering |
| `improver/propose.py` | `generate_proposals`, `apply_rule_patch`, `decide` | Proposal, measurement, gate |
| `improver/commands.py` | `improve` | CLI incl. `--apply` |
| `store.py` | `save_triage`, `get_triage`, `list_history` | SQLite persistence |
| `seed/commands.py` | `seed`, `simulate` | Demo data and live traffic simulator |
| `cli.py` | `app` | `triage` CLI entry |

Each important function carries a one-line docstring describing its role in the flow.

---

## 9. Data

| File | Content |
|---|---|
| `data/labeled.jsonl` | 150 labeled eval tickets (generated by `evals/dataset_gen.py`, deterministic) |
| `data/seed/customers.json` | Demo customers with tiers |
| `data/seed/history.jsonl` | Resolved past tickets used by enrichment |
| `data/seed/stream.jsonl` | Demo traffic for `triage simulate` (includes incident clusters reported by several customers) |

All of it is synthetic: fictional companies, no real customer data.

---

## 10. Testing and quality gates

- **326 unit/integration tests** (pytest, async) covering rules, agent retry/fail-safe paths (mocked HTTP with `respx`), gate triggers, queue concurrency, SSE delivery within 2 s, metrics, kappa math, improver patching, CLI.
- **mypy strict** across the package, **ruff** lint and format.
- **e2e scripts** (`scripts/e2e/`): smoke, triage + rules, the full review flow over SSE, and the offline CLI loop inside the container.
- `pytest -m live` runs the opt-in tests that call the real NIM API.

---

## 11. Deployment

- `docker-compose.yml`: the app, Langfuse 2 and its Postgres, for local use.
- `deploy/docker-compose.prod.yml`: production compose.
- `.github/workflows/ci.yml`: lint, types, tests on every push.
- `.github/workflows/cd.yml`: build and push the image on `main`; optional SSH deploy; manual rollback by image tag.
- `scripts/sync-github-env.sh`: uploads `.env.production` to GitHub secrets/variables (with a dry-run mode).

---

## 12. Results, honestly

| Metric | Mock classifier (n=150) | Live NIM sample (n=12) | Target |
|---|---|---|---|
| Severity accuracy | 0.727 | 0.75 | ≥ 0.85 |
| SEV1 recall | 0.55 | 1.0 (3 SEV1s only) | ≥ 0.95 |
| SEV4 precision | 0.882 | 1.0 (2 predicted) | ≥ 0.90 |
| HITL rate | 0.14 | 0.25 | ≤ 0.25 |
| Latency p95 | n/a | ~15 s | < 5 s |

The safety targets hold: every SEV1 below 0.8 confidence goes to a human, every trigger is tested, review items reach the open page within 2 s. The quality targets are not met yet: the mock is a keyword baseline, and the live sample is too small to prove anything. The latency target is missed because the hosted model takes ~10 s per call. The point of the eval and improver tooling is exactly to measure and close these gaps; the next steps would be a larger live eval, a faster model, and running the improver against live results.

---

## 13. Design decisions and trade-offs

| Decision | Why | Cost |
|---|---|---|
| Rules around the LLM, not instead of it | LLM handles language; rules give auditable hard limits the business can edit in YAML | Rules can be wrong; the `disagreement` trigger surfaces conflicts |
| Floor beats cap | A missed outage costs more than an extra review | Some noise gets escalated |
| Fail-safe instead of raising | One bad reply must not drop a ticket | Fail-safe tickets add to HITL load |
| One repair retry | Cheap fix for most malformed JSON | Up to 2 LLM calls per ticket |
| Temperature 0 + JSON mode | Repeatable, parseable output | Less diverse reasoning |
| TF-IDF instead of embeddings | No extra service or model, deterministic, good enough for short tickets | Misses synonyms |
| SQLite | Zero ops for a demo, one file | Single node only |
| In-process event bus for SSE | No Redis needed | Only works with one app process |
| Mock LLM and mock judges | Offline, free, deterministic CI for the whole loop | Mock numbers do not reflect the real model |
| Improver never auto-applies | Changing triage behavior is a business decision | Slower iteration |
| Guard metric (SEV1 recall) | Prevents "accuracy up, emergencies missed" | Rejects some net-positive changes |

---

## 14. Glossary

| Term | Meaning here |
|---|---|
| **Triage** | Deciding severity, category and team for a ticket |
| **SEV1..SEV4** | Severity levels, 1 = most severe |
| **Tier** | Customer plan: `free`, `pro`, `enterprise` |
| **SLA** | Contractual uptime/response promise; breaches cost money |
| **Page / on-call** | Alerting the engineer on duty; simulated here as a log event |
| **HITL** | Human-in-the-loop: humans decide uncertain or risky cases |
| **Trigger** | A reason to send a ticket to a human (4 kinds) |
| **Review queue** | Pending human decisions, shown live at `/review` |
| **LLM** | Large language model, here a NVIDIA Nemotron model |
| **NIM** | NVIDIA Inference Microservices, an OpenAI-compatible hosted API |
| **Prompt / prompt version** | The model instructions, versioned as `triage_vN.md` |
| **System / user message** | Fixed instructions vs this ticket's data |
| **Temperature** | Randomness of the model; 0 = most likely answer |
| **JSON mode** | Asking the API for a JSON object only |
| **Validation** | Pydantic schema check of the model reply |
| **Repair retry** | Sending the validation error back once for a corrected reply |
| **Fail-safe** | Safe default when the model fails: floor or SEV2, confidence 0, human review |
| **Confidence / calibration** | The model's self-reported certainty, and how well it matches real accuracy |
| **Prompt injection** | Instructions hidden in a ticket that try to steer the model |
| **Guardrail** | Anything that stops bad AI output from causing harm |
| **Floor / cap / force** | Minimum / maximum / fixed severity set by rules |
| **Pre / post rules** | Rules before the LLM (ticket only) / after it (also see AI output) |
| **Enrichment / RAG** | Adding retrieved similar tickets to the prompt |
| **TF-IDF** | Word weighting: frequent in this ticket, rare overall |
| **Cosine similarity** | 0..1 similarity between two weighted word vectors |
| **Eval** | Running the system on labeled data and scoring it |
| **Gold label** | The correct answer for an eval ticket |
| **Accuracy** | Correct / total |
| **Precision** | Of predicted X, how many really are X |
| **Recall** | Of real X, how many were found |
| **F1** | Harmonic mean of precision and recall |
| **Confusion matrix** | Expected vs predicted counts |
| **p50 / p95** | Median and 95th-percentile latency |
| **Mock** | Deterministic offline stand-in for the LLM |
| **LLM-as-a-judge** | An LLM grading another model's output |
| **Persona** | A judge's point of view, set in its prompt |
| **Swarm** | Several judges grading the same items |
| **Majority vote** | Most common judge verdict |
| **Cohen's kappa** | Agreement between two raters beyond chance (1 perfect, 0 chance) |
| **Weighted kappa** | Kappa where bigger ordinal misses count more |
| **Fleiss' kappa** | Agreement among 3+ raters |
| **Trace / span / generation** | One ticket's recording / one step / one LLM call (Langfuse) |
| **SSE** | Server-Sent Events: server pushes updates to the browser over HTTP |
| **Improver** | The loop that proposes, measures, and (with approval) applies fixes |
| **Proposal** | One suggested `rule_change` or `prompt_edit` with before/after metrics |
| **Guard metric** | A metric that must not get worse (SEV1 recall) |

---

## 15. Presenting it (FDE angle)

**One-liner:** "An LLM triage system for support tickets that never pages on a guess: rules fence the model, uncertain cases go to a live human queue, and every change is measured on labeled data before a human applies it."

What it shows for a Forward Deployed Engineer role:

- **Translating business risk into system design.** The asymmetric cost of a missed SEV1 vs a false page drove the floor-over-cap rule, the stricter SEV1 threshold, the guard metric, and paging blockers.
- **Shipping LLMs safely.** Structured output, validation, repair retry, timeouts, fail-safe defaults, prompt-injection instructions, human review.
- **Making AI measurable.** Labeled evals with business targets, per-class metrics, judge swarms with agreement statistics, honest reporting of misses.
- **Closing the loop with the customer's people.** Reviewers' corrections become eval data; the improver turns failures into proposals; humans keep the final say.
- **Production hygiene.** Typed code, 326 tests, tracing, structured logs, Docker, CI/CD, secrets handling, rollback.

Questions to be ready for:

| Question | Short answer |
|---|---|
| Why not just fine-tune? | Little labeled data; rules + prompt versions are faster to change and audit. Labels collected via HITL make fine-tuning possible later. |
| How do you know the AI is good enough? | Eval targets per business risk; SEV1 recall is the gate metric; judges and human review cover unlabeled traffic. |
| What if the LLM is down? | Fail-safe result, ticket goes to a human, nothing is paged on a guess. |
| How would you scale it? | Postgres instead of SQLite, Redis pub/sub for SSE across processes, a queue in front of the LLM, embeddings for retrieval. |
| What would you do next? | Larger live eval, faster model for p95, run the improver on live failures, auth on the review page. |
