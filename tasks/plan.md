# Implementation Plan: Triage-HITL — V1

Source spec: `spec/SPEC.md` (module map: `spec/capability-map.md`)

## Overview

Build a Python service that triages support escalations in three steps: rules, then an NVIDIA NIM agent, then rules again. A live human review queue catches cases flagged by the AI, by rules, or by AI-vs-rule disagreement. Labeled evals and swarm judges measure accuracy. An AI improver proposes prompt and rule fixes. Everything runs under Docker Compose with self-hosted Langfuse, and docs cover interviews and daily operation.

## Architecture Decisions

- **Pipeline order: rules → LLM → rules.** Pre-rules set severity floors and context; the LLM classifies; post-rules enforce overrides and HITL triggers. Rules stay deterministic and testable; the LLM handles language.
- **Typed AI output.** The NIM call uses JSON mode and validates into `TriageResult`. One retry on validation failure, then the ticket goes to HITL with trigger `ai_flagged` and reason `invalid_output`.
- **One HITL gate, three triggers.** `hitl/gate.py` returns `list[HitlTrigger]`. Any non-empty list queues the ticket. The queue item stores every trigger and its reason.
- **Live updates via SSE.** An in-process async event bus publishes `review.created` and `review.resolved`. The review page subscribes with `EventSource`. One app worker in V1, so no Redis.
- **Shared contract first.** Task 1 freezes the models, the CLI shell, and the API router layout. Later tasks fill in their own files only, so parallel agents do not edit the same file.
  - `cli.py` declares every command (`run`, `seed`, `simulate`, `eval`, `improve`) and lazily imports `triage_hitl.<module>.commands`. Each later task owns its `commands.py`.
  - `api/app.py` includes routers from `api/routes/{health,tickets,review}.py`. Task 1 creates them as stubs; later tasks own them.
- **Enrichment without a vector DB.** TF-IDF cosine similarity over ticket history in SQLite, written in plain Python.
- **Dependencies added beyond the spec:** `typer` (CLI). Nothing else.

## Dependency Graph

```
T1 scaffold + core models
 ├── T2 rule engine ─────────────┐
 ├── T3 observability ───────────┤
 ├── T4 docker infra             │
 │                               ▼
 │                 T5 NIM triage agent
 │                               │
 │                 T6 pipeline + enrichment + POST /tickets
 │                    ├── T7 HITL gate + queue
 │                    │      └── T8 live review page + label export
 │                    ├── T9 seed + simulator
 │                    └── T10 eval dataset + metrics
 │                           └── T11 swarm judges
 │                                  └── T12 AI improver  (also needs T7, T2)
 └──────────────────────────────── T13 docs (after T12)
                                   T14 end-to-end verification
```

## Agent Waves

Each task runs as one agent. Agents in the same wave run in parallel and own disjoint files.

| Wave | Tasks | Why grouped |
|---|---|---|
| 1 | T1 | Freezes the shared contract |
| 2 | T2, T3, T4 | Independent; disjoint files |
| 3 | T5 | Needs rules + tracing |
| 4 | T6 | Needs the agent |
| 5 | T7, T9, T10 | All need the pipeline; disjoint files |
| 6 | T8, T11 | T8 needs the queue; T11 needs metrics |
| 7 | T12 | Needs evals, swarm, HITL labels, rules |
| 8 | T13 | Docs describe the finished system |
| 9 | T14 | Final check, run by the main session |

## Task List

Full task details: `tasks/todo.md`.

### Phase 1: Foundation
- [x] T1: Scaffold project, core models, CLI shell, API shell
- [x] T2: Rule engine with YAML rules
- [x] T3: Observability wrapper (Langfuse + logging)
- [x] T4: Docker Compose infra

### Checkpoint A: Foundation
- [x] `uv run pytest -q`, `ruff check .`, `mypy src` pass
- [x] `docker compose config` validates

### Phase 2: Core triage path
- [x] T5: NIM triage agent with typed output
- [x] T6: Pipeline, enrichment, and `POST /tickets`

### Checkpoint B: Core path
- [x] A ticket POSTed to the API returns a `TriageResult` (NIM mocked in tests)

### Phase 3: Human-in-the-loop, data, evals
- [x] T7: HITL gate with three triggers and queue store
- [x] T8: Live review page and label export
- [x] T9: Seed data and demo simulator
- [x] T10: Labeled dataset, metrics, eval runner
- [x] T11: Swarm judges and agreement

### Checkpoint C: HITL + evals
- [x] Seeded app shows a live queue; an eval report is written to `reports/`

### Phase 4: Improvement and docs
- [x] T12: AI improver
- [x] T13: Docs (README, architecture, interview guide, runbook, ADRs)
- [x] T14: End-to-end verification against spec success criteria

### Checkpoint D: Complete
- [x] All spec success criteria checked
- [x] Ready for human review

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| No NIM API key in the build environment | High | Unit tests mock NIM with respx. Live tests are opt-in. Evals can run with `--mock` to validate the harness. |
| Llama output fails JSON validation | Med | JSON mode, schema in prompt, one retry, then HITL. Counted as a metric. |
| Parallel agents edit the same file | Med | T1 freezes shared files; each later task owns named files only. |
| Self-hosted Langfuse in Compose is heavy | Med | Pin a Langfuse v2 image (single container + Postgres). App runs with tracing off if Langfuse is down. |
| Synthetic labels too easy, so accuracy looks inflated | Med | Dataset includes hard cases: sarcasm, mixed signals, missing info, enterprise noise. Docs state the limitation. |
| Real accuracy targets not reachable without a live model | Med | T14 reports measured numbers honestly, or states they were not measured. |

## Open Questions

- None blocking. A NIM API key (`NVIDIA_API_KEY`) is needed to measure real accuracy in T14.
