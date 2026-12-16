# HANDOFF — Triage-HITL (2026-12-16)

## Goal
Support-escalation triage: rules -> TF-IDF enrichment -> NVIDIA NIM LLM (JSON, temp 0, fail-safe to HITL) -> rules floor/cap -> HITL gate -> simulated paging. Live SSE review page, labeled + swarm evals, Langfuse traces, AI improver gated on human `--apply`. Docker Compose + seed data. Docs for interviews and daily work.

## State
- All tasks T1–T14 done. Verification against `spec/SPEC.md`: 9 MET, 4 NOT MET, 2 NOT MEASURED (summary in `docs/PROJECT.md` section 12).
- Gates (last run 2026-12-16): pytest 326 passed / 1 deselected (live), mypy strict clean (43 files), ruff check + format clean.
- Docs: `README.md` (overview, setup, commands, going online), `docs/PROJECT.md` (full write-up: business, flow, code map, glossary, trade-offs), `docs/project.html` (visual one-pager). Old docs/, tasks/ and per-folder READMEs were removed on 2026-12-16.
- 2026-12-16 cleanup: comments removed, one-line docstrings on key functions; deduped fail-safe (`agent/triage.py::fail_safe_result`), confidence threshold (`Settings.threshold_for`), UTC helper (`models.as_utc`), prompt loading + JSON extraction (`agent/prompting.py`); CLI dispatch simplified.
- Last fixes: `triage run` default input -> `data/seed/stream.jsonl`; `.env.example` blank-key comment (503); `seed --help` text.

## How to run (Windows)
Long paths break DLL loads. Run everything from the junction
`C:\Users\omerg\AppData\Local\Temp\claude\s\217153693217\scratchpad\proj` (may need recreating if the temp scratchpad was cleared: `New-Item -ItemType Junction -Path <short> -Target <project root>`).
- `uv run --no-sync python -m pytest -q`
- `uv run --no-sync python -m mypy src`
- `uv run --no-sync ruff check src tests` / `ruff format --check src tests`
- CLI: `uv run --no-sync python -m triage_hitl.cli <cmd>`
- Never `uv sync` / `uv add` (new deps need user approval). Never print NVIDIA_API_KEY.

## Open items (next steps)
1. DONE 2026-12-09: Docker flow verified (criterion 3c MET). Compose reads NVIDIA_API_KEY only from `.env`; to pass it from the host env without writing it, use an override file with `services: app: environment: [NVIDIA_API_KEY]`. Possible follow-up: add that passthrough to docker-compose.yml itself.
2. `eval` and `improve` always write to `./reports/`; no flag to change it.
3. NOT MET: live p95 ~15 s vs <5 s target (2 of 4 live tickets hit LLM_BUDGET_S=15); mock accuracy 0.727 vs 0.85, SEV1 recall 0.55 vs 0.95, SEV4 precision 0.882 vs 0.90.
4. Improver limits: proposals measured one at a time (applying one makes others stale); no cost cap on live improve (~150 NIM calls per proposal); human decisions only via JSONL export.
5. Review page: item queued between page load and SSE connect is missed until reload; live update can replace a card being edited.
6. httpx2 dev dependency still not formally approved by user.

## Constraints (spec Boundaries)
No secrets or `.env` committed; no real customer data; never auto-page on low confidence; improver never applies without human approval; ask before adding dependencies.
