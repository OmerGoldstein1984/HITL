# 8. Daily work: recipes

Commands use `uv run triage ...` on your computer. In Docker use `docker compose exec app triage ...`.

## Start the day

| Check | How | Good looks like |
|---|---|---|
| App alive | Open `http://localhost:8000/health` | `{"status": "ok"}` |
| Waiting reviews | Open `http://localhost:8000/review` | Short list |
| AI working | Open Langfuse `http://localhost:3000` | Recent `triage` traces, few `llm.retry` |

## "Why did the AI pick this?"

1. `GET http://localhost:8000/tickets/<ticket_id>` shows the saved result, triggers, `paged` and `trace_id`.
2. In Langfuse, open that trace. You see every step: which rules fired, which similar tickets were used, the exact prompt, the AI's answer.
3. Ask: was it the **AI** (wrong answer in `llm`) or a **rule** (correct `llm`, changed in `rules.post`)?

## Change a rule

Example: "Tickets saying `checkout broken` should be at least SEV2."

1. Edit `src/triage_hitl/rules/rules.yaml`:
   ```yaml
   - id: checkout-broken
     stage: pre
     description: Broken checkout loses money; at least SEV2.
     when:
       keywords_any:
         - checkout broken
     then:
       severity_floor: sev2
   ```
2. Add a test case in `tests/rules/test_engine.py` (copy a `PreCase` line).
3. Check:
   ```bash
   uv run pytest tests/rules -q
   uv run triage eval --mock
   ```
4. Compare the scores with before. SEV1 recall must not drop.
5. Restart the app. Rules load at start.

Rule tips:
- `pre` rules see only the ticket. `post` rules also see the AI's category and severity.
- `severity` and `category` conditions are allowed only in `post` rules.
- Keywords match whole words, any case, in subject and body.

## Change the AI instructions (prompt)

1. Copy `src/triage_hitl/agent/prompts/triage_v1.md` to `triage_v2.md`. Never edit a version that's in use: old results would no longer match.
2. Change `triage_v2.md`. Keep the `<!-- user -->` line and the `$placeholders`.
3. Test with the real AI (the mock ignores prompts):
   ```bash
   TRIAGE_PROMPT_VERSION=v2 uv run triage eval
   ```
4. Compare with the v1 report. Keep v2 only if it's better and SEV1 recall didn't drop.
5. Set `TRIAGE_PROMPT_VERSION=v2` in `.env`, restart.

## Change how often people are asked

| Setting | Lower it | Raise it |
|---|---|---|
| `TRIAGE_CONFIDENCE_THRESHOLD` (0.7) | Fewer reviews, more risk | More reviews, safer |
| `TRIAGE_SEV1_CONFIDENCE_THRESHOLD` (0.8) | Fewer SEV1 reviews | Safer SEV1 pages |

After a change, run an eval and check `hitl_rate` (goal ≤ 0.25) and `sev1_recall`.

## Change the AI model

Set `TRIAGE_NIM_MODEL` in `.env`. Then run a full real eval with judges before you trust it:

```bash
uv run triage eval --swarm 3
```

Look at accuracy, SEV1 recall, `invalid_output_rate` (does the new model fill in the form right?) and latency p95.

## Weekly improvement loop

```bash
curl -s http://localhost:8000/review/export.jsonl > decisions.jsonl   # what reviewers decided
uv run triage eval --swarm 3                                          # exam + judges
uv run triage improve --decisions decisions.jsonl                     # suggestions
# read reports/proposals/*.json: reason, diff, before/after scores
uv run triage improve --apply <id>                                    # use one you approve
uv run triage eval                                                    # confirm
```

Apply **one** fix at a time, then re-run the eval: fixes are tested alone, not together.

## Before you commit

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src
uv run pytest -q
```

On this Windows machine, `pytest` and `mypy` may fail with `DLL load failed ... The filename or extension is too long`. Use `uv run python -m pytest -q` and `uv run python -m mypy src`.

## Ship it

- Push a branch and open a PR. CI runs lint, types, tests, a mock eval and a Docker build.
- Merge to `main`. CD builds the image and deploys to the server, if `DEPLOY_HOST` is set.
- Something broke? Run the CD workflow by hand with `image_tag` set to the last good version, like `sha-1a2b3c4`.

First-time setup is in the main [README](../README.md), section "Put it online".

## When something goes wrong

| You see | Likely cause | Fix |
|---|---|---|
| `POST /tickets` answers 503 | No `NVIDIA_API_KEY` | Set it in `.env`, restart |
| Many tickets with confidence 0 and `invalid_output` or `llm_error` | AI down, slow or bad answers | Check NIM status and Langfuse `llm` steps. Tickets are safe: they all go to people. |
| Langfuse shows nothing | Keys missing or wrong | Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`. The app keeps working without it. |
| Review page doesn't update live | More than one app worker | Run one worker (the EventBus is in memory) |
| Review page empty after Docker restart | `docker compose down -v` deleted the data volume | Don't use `-v` unless you want to wipe data |
| A real outage wasn't paged | It went to review (unsure or a rule) | Expected. Check the review queue. |
| Too many pages for small things | A pre rule floor is too broad (e.g. "down" in "sales are down") | Narrow the rule's keywords, add a test, run an eval |
| Deploy fails: `required variable ... is missing a value` | A secret not set on GitHub | Run `scripts/sync-github-env.sh` again |
| Deploy refuses `local-demo` or `change-me` | Demo values in production | Replace them with strong values |
