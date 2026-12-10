# Seed data

All data here is synthetic. Companies, people, and incidents are invented; there is no real
customer data.

| File | What it is | Used by |
|---|---|---|
| `customers.json` | 20 demo customers (`cus_001`..`cus_020`): 6 enterprise, 7 pro, 7 free. | `triage seed` |
| `history.jsonl` | ~200 resolved past tickets (`HistoryTicket` rows) with a resolution summary each. Includes clusters of near-duplicate reports of the same incident, so enrichment finds similar tickets. | `triage seed` (enrichment) |
| `stream.jsonl` | ~50 incoming demo tickets (`TicketIn` rows, ids `stream_001`..) for the live demo: clear outages, noise, and cases built to hit each HITL trigger. | `triage simulate` |

Each `stream.jsonl` row has a documentation-only `_expect` object: the HITL `triggers` the
row is designed to hit (`ai_flagged`, `low_confidence`, `rule`, `disagreement`; empty means
none), whether it should `page`, the keyword/tier `rules` expected to fire, and a `note`.
`triage simulate` strips every key starting with `_` before posting. AI-dependent triggers
(`ai_flagged`, `low_confidence`, `disagreement`) are intentions, not guarantees.

Regenerate (deterministic) with `uv run python -m triage_hitl.seed.generate`.
