# Capability Map: Triage-HITL — V1

Support-escalation triage with an AI first pass, a human-in-the-loop for ambiguous cases, labeled evals that prove accuracy, and an AI improver that learns from results.

| Module id | Responsibility | Depends on |
|---|---|---|
| core-models | Pydantic classes for tickets, triage results, review decisions, eval records. Config loading. The shared contract for every other module. | — |
| observability | Langfuse tracing wrapper, structured logging, a no-op mode when Langfuse keys are absent. | core-models |
| rule-engine | Deterministic YAML rules: keyword/customer-tier severity floors, noise suppression, routing overrides. Runs before and after the LLM. | core-models |
| triage-agent | NVIDIA NIM call (OpenAI-compatible API) that classifies severity, category, team, and summary as a typed `TriageResult` with confidence. Context enrichment from similar past tickets. | core-models, observability, rule-engine |
| hitl | Live HITL gate with three triggers (AI flag/low confidence, rule, AI-vs-rule disagreement), SQLite review queue, SSE event bus, FastAPI endpoints and a live review page. Human decisions stored as labels. | core-models, triage-agent |
| seed | Seed loader (customers, ticket history, labeled set) and demo ticket simulator for the live queue. | core-models, triage-agent |
| infra | Dockerfile, docker-compose (app + self-hosted Langfuse + Postgres), `.env.example`, health checks. | core-models |
| evals | Labeled JSONL dataset, metrics (accuracy, critical recall, noise precision, HITL rate), and swarm evals: several LLM judges score each result in parallel, with agreement reporting. | core-models, triage-agent |
| improver | AI improver: reads eval failures and human corrections, proposes prompt and rule changes as a diff, re-runs evals to accept or reject each proposal. Never applies changes without approval. | evals, hitl, rule-engine |
| docs | README, architecture doc, interview guide, day-to-day runbook, ADRs. | all |

Build order:

1. core-models
2. observability, rule-engine, infra (parallel)
3. triage-agent
4. hitl, evals, seed (parallel)
5. improver
6. docs (drafted alongside, finalized last)
