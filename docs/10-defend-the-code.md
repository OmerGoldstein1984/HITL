# 10. Defend the code

For each main function you get:

- **Does:** what it does, its input → output.
- **Why this way:** the design choice.
- **Not chosen:** the alternative, and why not.
- **If it fails:** what happens.
- **Proof:** the test that shows it (`file::test`).
- **Attack → answer:** the hard question, and a short reply.

Short on time? Read the [10 principles](#the-10-principles) at the end. Every answer comes back to one of them.

---

## Part 1: The pipeline (`pipeline.py`)

### `TriagePipeline.process(ticket)`

**Does:** one ticket → `PipelineOutcome` (final result, raw AI severity, pre/post rule outcomes, similar tickets, triggers, `paged`, `trace_id`, `latency_ms`). Steps: `rules.pre` → `enrich` → LLM → `rules.post` + `apply` → hooks (gate) → page decision → save.

**Why this way:** one function, fixed order, each step in its own Langfuse span. You can read the whole flow top to bottom in one screen, and every step is visible in the trace.

**Not chosen:** a framework (LangChain, LangGraph) or an agent loop. The flow is fixed and linear; a framework adds abstraction and hides the steps. An agent that "decides what to do next" is unpredictable, which is wrong for paging.

**If it fails:** it raises only for configuration errors (`NimConfigError`: no API key). LLM errors, timeouts and broken hooks all become safe results that go to a human.

**Proof:** `tests/test_pipeline.py::test_one_trace_with_named_spans`, `test_floor_raises_severity`, `test_cap_lowers_severity`.

**Attack → answer:**
> *"Why not an agent?"* Triage is a classification with a known flow. An agent adds steps I can't predict or test; here every ticket takes the same path, so evals mean something.

> *"It also saves to the DB. Isn't that too much for one function?"* Saving is optional (`store_engine=None` in evals). The steps are small helpers; `process()` is just the order.

---

### `_classify()` (the 15 s budget)

**Does:** calls `agent.classify()` inside `asyncio.wait_for(..., timeout=15.0)`. On timeout → `fail_safe_result(ticket, pre, "llm_error: TimeoutError")`.

**Why this way:** the agent handles bad output and API errors itself, but a hung call would block forever. The pipeline owns the overall time limit, so any classifier (real, mock, test fake) gets the same limit.

**Not chosen:** only the HTTP client timeout. That limits one request, not the retry plus the repair round.

**If it fails:** that *is* the failure path. The ticket gets the rule floor or SEV2, confidence 0, `needs_human`.

**Proof:** `tests/test_pipeline.py::test_timeout_returns_fail_safe`, `test_timeout_without_floor_defaults_to_sev2`.

**Attack → answer:**
> *"15 s is slow."* Yes, the target is p95 < 5 s. The budget is a ceiling, not the goal; real calls take ~10 s today. Fix: faster model or async intake.

---

### `fail_safe_result(ticket, pre, reason)`

**Does:** returns a result with severity = pre-rule floor, else SEV2; category `other`; team `support`; confidence 0; `needs_human = true`; reason recorded.

**Why this way:** "unknown" must be **safe**, not **quiet**. SEV2 is serious enough that someone looks, and `needs_human` + confidence 0 guarantee it never pages.

**Not chosen:** SEV4 (would hide real outages), SEV1 (would page for every API hiccup), raising an exception (the ticket would be lost).

**Proof:** `tests/test_pipeline.py::test_timeout_returns_fail_safe`; `tests/agent/test_triage.py::test_bad_twice_returns_fail_safe_with_floor`.

**Attack → answer:**
> *"Same code exists in the agent too."* Yes, `_fail_safe()` in the agent covers model errors, this covers the pipeline timeout. Same shape, so metrics (`invalid_output_rate`) count both. It could be one shared helper; it's a small duplication.

---

### `page_blockers(result, post, triggers, settings)`

**Does:** returns a list of reasons **not** to page: `hitl_triggers`, `ai_needs_human`, `rule_requires_human`, `low_confidence`. Empty list = page (if SEV1/SEV2).

**Why this way:** defense in depth. The gate is a hook loaded at runtime. If it's missing or broken, this function still blocks unsure pages, because it checks the raw facts itself.

**Not chosen:** trust the gate alone. One bug in one module would page people at night.

**Proof:** `tests/test_pipeline.py::test_never_pages_when_a_human_is_needed_even_without_gate`, `test_no_page_when_triggers`, `test_pages_sev1_sev2_without_triggers`.

**Attack → answer:**
> *"That's duplicated logic with the gate."* On purpose: two independent checks for the one action that wakes a human. The cost is a few lines; the risk it removes is a false page.

---

### `_run_hooks()` and `default_hooks()`

**Does:** runs each `ResultHook` (today: the HITL gate). A hook that raises becomes a `rule` trigger `"hitl hook error: <Type>"`. `default_hooks()` imports `triage_hitl.hitl.gate` by name; missing → warning, no hooks.

**Why this way:** the pipeline doesn't depend on the HITL package. Hooks are a plug-in point: you could add a "notify Slack" or "auto-assign" hook without touching `process()`. Failing hooks **fail closed**: the ticket goes to a human.

**Not chosen:** call `gate.evaluate()` directly (tight coupling, harder to test with fakes); swallow hook errors (a broken gate would silently let everything through).

**Proof:** `tests/test_pipeline.py::test_failing_hook_becomes_rule_trigger_and_blocks_paging`, `test_hooks_triggers_collected_and_see_final_and_raw`.

**Attack → answer:**
> *"A missing gate only logs a warning. Isn't that dangerous?"* Yes, it's a known gap: the review queue would be empty. Paging is still safe thanks to `page_blockers()`. The fix is to fail startup in production when no gate loads.

---

## Part 2: Rules (`rules/engine.py`)

### `RuleEngine.pre(ticket)` / `post(ticket, result, pre)`

**Does:** `pre` runs `stage: pre` rules on the ticket only → `RuleOutcome` (floor, cap, force, `require_human`, tags, rule ids). `post` runs `stage: post` rules on the ticket + the AI result, after pre floors/caps are applied, and returns pre merged with post.

**Why this way:** rules in YAML are **data**: product people can read and change them, and the improver can propose patches as YAML. Pure functions, no I/O, so they're fast and easy to test. Merging is "most severe wins", the safe direction.

**Not chosen:** rules in Python (only developers can change them; the improver can't safely edit code); a rules engine library (too heavy for ~6 rules).

**If it fails:** bad YAML fails at load with `RuleConfigError` naming the file and rule. The app doesn't start with broken rules.

**Proof:** `tests/rules/test_engine.py::test_default_pre_rules`, `test_default_post_rules`, `test_post_rules_see_severity_after_pre_floor`, `test_invalid_yaml_raises`.

**Attack → answer:**
> *"Keyword rules are brittle. 'Sales are down' becomes SEV1."* True, it's a known false positive. The rule is a **floor for safety**; a false SEV1 costs a review, a missed SEV1 costs an outage. The fix is narrower outage phrases, which the improver can propose and an eval can check.

> *"Why do post rules see the clamped severity?"* Found a bug: AI SEV2 raised to SEV1 by a floor skipped `enterprise-sev1-confirm` and could page. Post rules guard the **final** severity, so they must see it. Fixed with a failing test first.

---

### `RuleEngine.apply(result, pre, post)`

**Does:** returns a copy of the AI result with severity clamped: **force** wins; else **cap** lowers, then **floor** raises. A floor more severe than a cap wins and adds `conflict:floor_over_cap`. Merges `applied_rules`.

**Why this way:** a fixed, documented order means one answer for any combination. Floor last = safety beats noise reduction. Returns a copy, so the raw AI answer stays available for the gate and evals.

**Not chosen:** "last rule wins" (depends on file order, easy to break); letting the AI see the rules and obey (no guarantee).

**Proof:** `tests/rules/test_engine.py::test_apply_clamps` (7 cases), `test_floor_beats_noise_cap`; `tests/test_pipeline.py::test_force_wins`.

**Attack → answer:**
> *"Force overrides the floor. Couldn't a force rule hide an outage?"* Yes, by design force is absolute, so it's used only in post rules with tight conditions. The default rules have no force; any new one goes through review and an eval.

---

## Part 3: The LLM (`agent/`)

### `TriageAgent.classify(ticket, context, trace)`

**Does:** renders the prompt → calls NIM (JSON mode, temperature 0) → `parse_output()`. Bad output → retry **once**, sending the bad reply and the validation error back. Still bad → `_fail_safe(..., "invalid_output")`. API error → `_fail_safe(..., "llm_error: <Type>")`. Each call is a Langfuse generation (`llm`, `llm.retry`) with model, input, output, token usage.

**Why this way:** "never raises for model problems" keeps the pipeline simple. The repair retry with the actual error fixes most format slips cheaply. Only one retry: a second failure usually means the model is confused, and more retries add latency.

**Not chosen:** function calling / tool use (NIM model support varies; JSON mode + Pydantic is portable); unlimited retries (latency); a framework like Instructor (one more dependency for ~30 lines).

**If it fails:** API errors aren't retried here: the OpenAI SDK already retries 2 times (network errors, 408/409/429, 5xx; `NIM_MAX_RETRIES` in `agent/client.py`). Then fail-safe. The SDK's per-request timeout is 30 s, but the pipeline's 15 s budget cuts in first.

**Proof:** `tests/agent/test_triage.py::test_bad_then_good_retries_once_with_error`, `test_bad_twice_returns_fail_safe_with_floor`, `test_persistent_http_500_returns_llm_error`, `test_trace_records_retry_and_api_error`.

**Attack → answer:**
> *"Why OpenAI's SDK for NVIDIA?"* NIM exposes an OpenAI-compatible API. One well-tested client, and switching providers is a base URL + model name.

> *"Temperature 0 isn't fully deterministic."* Right, servers can still vary slightly. It's as repeatable as we can get, and evals measure real behaviour anyway.

---

### `parse_output(text)` and `LlmTriageOutput`

**Does:** strips code fences or prose around one JSON object, then validates with Pydantic: severity one of 4, category one of 10, team one of 6, confidence 0–1, summary clipped to 500 chars, extra keys ignored, labels normalized (`"SEV1"` → `sev1`). `needs_human` with no reason → `"unspecified"`.

**Why this way:** be **lenient on format** (models wrap JSON in fences) but **strict on meaning** (an unknown team is an error, not a guess). Errors become the repair message.

**Not chosen:** mapping unknown teams to `support` silently. That would hide a confused model; a retry gets the real answer.

**Proof:** `tests/agent/test_triage.py::test_output_in_code_fences_parses`, `test_labels_are_normalized_and_extra_keys_ignored`, `test_unknown_team_triggers_retry`, `test_needs_human_without_reason_gets_placeholder`.

**Attack → answer:**
> *"Confidence is self-reported. Why trust it?"* We don't fully. It's one signal: rules, the disagreement trigger and the SEV1 stricter threshold back it up, and evals show whether high confidence is actually right.

---

### `Enricher.similar(ticket, k=3, min_score=0.1)`

**Does:** TF-IDF vectors (smoothed idf `ln((1+n)/(1+df))+1`, L2-normalized) over resolved history; cosine score; returns top `k` with score ≥ 0.1, skipping the ticket itself. The index rebuilds when the history size changes. Thread-safe with a lock.

**Why this way:** gives the LLM "how did we handle this before" with no extra model, no vector DB, no cost, plain Python, fully explainable (you can see which words matched).

**Not chosen:** embeddings + a vector database. Better at synonyms ("can't sign in" ≈ "login fails"), but adds a model call, cost, and a service. Overkill for a few hundred short tickets.

**If it fails:** no history or no overlap → empty list; the prompt says "none". Reviewer page: errors are swallowed, since similar tickets are only a hint.

**Proof:** `tests/agent/test_enrich.py::test_near_duplicate_ranks_first`, `test_unrelated_ticket_gets_nothing`, `test_index_rebuilds_when_history_size_changes`.

**Attack → answer:**
> *"Size-based rebuild misses an edited ticket."* Yes: same count, changed text → stale index until the next add. History is append-only here, so it's acceptable; a version counter would fix it.

---

## Part 4: HITL (`hitl/`)

### `evaluate(raw, final, post, settings)` (`hitl/gate.py`)

**Does:** returns the triggers, in a fixed order, deduplicated:
1. `ai_flagged`: `raw.needs_human`.
2. `low_confidence`: `raw.confidence` < threshold; the threshold is 0.8 if the **final** severity is SEV1, else 0.7.
3. `rule`: one per `post.require_human`.
4. `disagreement`: raw AI is ≥ 2 levels less severe than the floor, or ≥ 2 more severe than the cap.

**Why this way:** a pure function, so it's easy to test every edge. It uses **raw** for what the AI said (its confidence, its severity) and **final** for what we'll act on (the SEV1 threshold). A gap of 1 is normal clamping; 2+ means the AI and rules see different tickets.

**Not chosen:** one global threshold (a wrong SEV1 costs more than a wrong SEV3); ML-based uncertainty (no training data yet).

**Proof:** `tests/hitl/test_gate.py::test_sev1_threshold_follows_final_severity`, `test_confidence_at_threshold_is_not_low`, `test_gap_of_one_is_not_disagreement`, `test_order_is_deterministic_and_deduped`.

**Attack → answer:**
> *"Why 0.7 and 0.8?"* Starting points from the spec. They're settings; you tune them with evals by watching HITL rate vs SEV1 recall.

---

### `GateHook.__call__()` (`hitl/gate.py`)

**Does:** runs `evaluate()`; if there are triggers, enqueues the ticket. No store → logs a warning, still returns the triggers. Enqueue error → logged, triggers kept.

**Why this way:** the **decision** (triggers) never depends on the **storage** working. Even if the DB write fails, the ticket is still held back from paging.

**Proof:** `tests/hitl/test_gate.py::test_hook_enqueues_and_publishes`, `test_hook_without_store_still_returns_triggers`; `tests/hitl/test_pipeline_gate.py::test_sev1_below_080_routes_to_queue_and_is_not_paged`.

**Attack → answer:**
> *"If enqueue fails, nobody reviews it."* True: it's blocked from paging but invisible in the queue. The log has `review enqueue failed` with the ticket id; alerting on that log is the production fix.

---

### `ReviewQueue.enqueue()` / `resolve()` (`hitl/queue.py`)

**Does:** `enqueue` creates a pending review, or **updates** the existing pending one for the same ticket (no duplicates on re-triage), then publishes `review.created`. `resolve` is a **conditional UPDATE** (`WHERE id = ? AND status = 'pending'`): of two reviewers clicking at once, exactly one wins; the other gets `ReviewAlreadyResolvedError`. Then publishes `review.resolved`.

**Why this way:** the DB is the source of truth; events are just notifications. The conditional update is the simplest correct way to stop double decisions, no locks needed.

**Not chosen:** read-then-write ("is it pending? then update"): two requests can both read "pending". A separate message broker: more moving parts.

**Proof:** `tests/hitl/test_queue.py::test_enqueue_is_idempotent_per_ticket`, `test_resolve_twice_raises`, `test_resolve_rejects_decision_for_another_review`, `test_decision_exports_as_labeled_record`.

**Attack → answer:**
> *"Resolving a SEV1 doesn't page."* Correct, a known gap. Today the reviewer pages manually. The fix: on `review.resolved` with SEV1/SEV2, call the pager.

---

### `EventBus` (`hitl/events.py`)

**Does:** in-process publish/subscribe. Each SSE client gets a bounded queue (100). Full → the **oldest** event is dropped. `publish` never blocks and never raises, and works from any thread.

**Why this way:** the pipeline must never wait for a slow browser. Dropping old events is safe because the page can reload from the DB.

**Not chosen:** Redis pub/sub or Postgres `LISTEN/NOTIFY`. Needed for many workers, but an extra service for a one-process app.

**If it fails:** a dead subscriber is removed on the next publish. A slow one loses old events, not new ones.

**Proof:** `tests/hitl/test_events.py::test_overflow_drops_oldest`, `test_publish_from_another_thread_is_delivered`, `test_publish_to_a_dead_loop_never_raises`.

**Attack → answer:**
> *"This doesn't scale past one worker."* Right, it's the main scaling limit, and documented. Swap the bus for Redis or `LISTEN/NOTIFY`; the queue code calls `bus.publish()`, so only the bus changes.

> *"Why SSE and not WebSockets?"* Data flows one way, server → browser. SSE is plain HTTP, the browser's built-in `EventSource` reconnects by itself, and the server side is one small library (`sse-starlette`).

---

## Part 5: Evals (`evals/`)

### `run_eval()` and `failure_kinds()` (`evals/runner.py`)

**Does:** runs the **real pipeline** (real rules, real gate, no DB) on every labeled ticket, max 4 at once (semaphore), keeps order, and tags each mistake: `wrong_severity`, `missed_sev1`, `false_page`, `wrong_category`, `wrong_team`, `invalid_output`. Writes `reports/eval-<UTC>.json` and `reports/latest.json`, with the dataset's SHA-256.

**Why this way:** testing the **whole pipeline**, not just the LLM, is what matters: users see the final answer after rules. The dataset hash makes reports comparable ("same exam?").

**Not chosen:** evaluating the LLM alone (misses rule bugs, like the enterprise SEV1 one); running sequentially (150 × 10 s = 25 min).

**Proof:** `tests/evals/test_runner.py::test_run_eval_rows_metrics_and_order`, `test_failures_list_kinds`, `test_mock_pipeline_never_touches_store`.

**Attack → answer:**
> *"150 synthetic tickets is small."* Yes. Enough to catch regressions and compare versions, not to claim production accuracy. Reviewer decisions export in the same format to grow it with real data.

---

### `compute_metrics()` (`evals/metrics.py`)

**Does:** pure functions over rows: accuracy (severity, category, team), per-severity precision/recall/F1, `sev1_recall`, `sev4_precision`, `hitl_rate`, `invalid_output_rate`, p50/p95 latency, confusion matrix, target checks. Any ratio with a 0 denominator → `None`, never a crash.

**Why this way:** metrics tied to **business costs**: SEV1 recall (missed outage), SEV4 precision (real problem buried as noise), HITL rate (reviewer workload). `hitl_rate` also counts AI and rule flags, so it's right even without the gate.

**Not chosen:** one overall accuracy (hides the SEV1 misses that matter most); macro-F1 as the headline (hard to explain to the business).

**Proof:** `tests/evals/test_metrics.py`.

**Attack → answer:**
> *"Why not optimize F1?"* Errors don't cost the same. A missed SEV1 is far worse than a SEV3/SEV4 mix-up, so SEV1 recall has its own target and is the improver's guard.

---

### `run_swarm()` and the judges (`evals/swarm.py`)

**Does:** N judges × every ticket, concurrently (semaphore, default 4). Each judge = persona + temperature (`oncall_sre` 0.0, `support_lead` 0.3, `skeptic` 0.7). A judge sees the ticket and the system's answer, **never the label**, and returns severity, agree, score 1–5, reason. Bad output / API error → an invalid verdict, not a crash. Labels are used **afterwards** to score system, judges and majority with kappa, and to list disagreements.

**Why this way:** judges must be independent of the answer key, or they just copy it. Different personas and temperatures give diverse opinions, so the majority vote is stronger than one judge. Scoring the judges against labels tells you how much to trust them on unlabeled tickets.

**Not chosen:** one judge (single point of bias); the same model judging with the same prompt (self-agreement, not a second opinion); human-only grading (slow, expensive).

**Proof:** `tests/evals/test_swarm.py::test_judge_prompt_never_contains_gold_label`, `test_judge_specs_vary_persona_and_temperature`, `test_swarm_records_crashing_judge_as_invalid`, `test_swarm_respects_concurrency_limit`.

**Attack → answer:**
> *"The judges use the same model as the system. Isn't that biased?"* Partly, yes: same model, similar blind spots. Personas and temperatures reduce it; a different judge model is a settings change (`judge_specs(n, model)`). Kappa against labels shows the bias.

---

### `cohen_kappa()`, `weighted_kappa()`, `fleiss_kappa()` (`evals/agreement.py`)

**Does:** agreement corrected for chance. `weighted_kappa` uses quadratic weights `((i−j)/(k−1))²` over the ordered severities. `fleiss_kappa` handles 3+ raters with missing votes. Edge cases return `None` or 1.0 instead of dividing by zero.

**Why this way:** written by hand (~100 lines) with no numpy/sklearn: small, readable, tested against textbook examples. Quadratic weights because severity is **ordered**: SEV1→SEV4 is much worse than SEV1→SEV2.

**Not chosen:** scikit-learn (a large dependency for 3 formulas); plain % agreement (inflated by luck when one class dominates).

**Proof:** `tests/evals/test_swarm.py::test_cohen_kappa_textbook_examples`, `test_weighted_kappa`, `test_majority_fleiss_and_pairwise`.

---

## Part 6: Improver (`improver/`)

### `analyze(report, decisions)` (`improver/analyze.py`)

**Does:** pure and deterministic: groups failures into clusters (`severity_pair`, `rule_override`, `category_pair`, `tier`, `judge_disagreement`, `human_correction`) with a few examples each.

**Why this way:** the LLM gets **patterns**, not 60 raw mistakes, so it proposes targeted fixes. `rule_override` separates "the rule caused it" from "the model caused it", which tells you whether to fix YAML or the prompt.

**Proof:** `tests/improver/test_improver.py::test_clusters_name_the_rules_and_severity_pairs`, `test_clusters_include_judge_disagreements_and_human_corrections`.

---

### `generate_proposals()` and `decide(before, after)` (`improver/propose.py`)

**Does:** measures a baseline, asks the LLM (JSON mode, temperature 0) for up to 5 proposals (`rule_change` = one add/modify/remove patch; `prompt_edit` = a full new prompt version), validates each (rules must load in `RuleEngine`), evaluates each **alone, in memory**, then `decide()`: **accept** only if `severity_accuracy` rises **and** `sev1_recall` doesn't fall. Bad replies become `rejected` records, never exceptions. Writes nothing to source files.

**Why this way:** one change per proposal = you know what caused the score change. The guard metric stops "better on average, worse on outages". In-memory evaluation = proposing is always safe.

**Not chosen:** auto-apply (overfitting, metric gaming, no accountability); fine-tuning the model (needs much more data, can't be reviewed as a diff); changing several things at once (can't tell what helped).

**Proof:** `tests/improver/test_improver.py::test_decide`, `test_reject_path_when_sev1_recall_drops`, `test_generate_proposals_writes_nothing`, `test_parse_reply_never_raises`.

**Attack → answer:**
> *"Each fix is tested alone. Two accepted fixes could conflict."* Yes. Apply one, re-run the eval, then re-run the improver. Testing combinations grows fast; one at a time keeps it explainable.

> *"Isn't the improver overfitting to 150 tickets?"* That's the risk, which is why a human reads every proposal, and why reviewer decisions should keep growing the dataset.

---

### `_apply(pid, ...)` (`improver/commands.py`, `triage improve --apply <id>`)

**Does:** refuses if: the id is unknown or malformed, the proposal was rejected, it was already applied, it has no content, **`rules.yaml` changed since the proposal was made** (SHA-256 check), or the new rules/prompt don't validate. A new prompt is added as a new version file but **not activated**; you switch `TRIAGE_PROMPT_VERSION` yourself.

**Why this way:** a proposal was tested against one exact file. If the file changed, the test result no longer means anything: "optimistic concurrency" with a hash. New prompts are opt-in so you can eval before switching.

**Proof:** `tests/improver/test_improver.py::test_apply_refuses_rejected_unknown_and_stale`, `test_apply_writes_rule_patch_to_the_rules_file`, `test_apply_prompt_adds_a_version_without_activating_it`.

---

## Part 7: Architecture decisions

| Decision | Chosen | Instead of | Why | Cost (be honest) |
|---|---|---|---|---|
| Safety | Rules → LLM → rules | LLM alone | Guarantees the LLM can't break | Rules need upkeep, can false-positive |
| Flow | Fixed pipeline | Agent / framework | Predictable, testable, traceable | Less flexible for new steps |
| Output | JSON mode + Pydantic + 1 repair | Function calling, free text | Portable across providers, strict | One extra call on bad output |
| Unknowns | Fail-safe to a human | Raise / default SEV4 | Nothing lost, nothing hidden | More reviews when the LLM is down |
| Paging | Two independent checks | Gate only | One bug can't page at night | Small duplicated logic |
| Context | TF-IDF, plain Python | Embeddings + vector DB | No cost, no service, explainable | Misses synonyms |
| Storage | SQLite | Postgres | One file, zero ops | One writer, one process |
| Live updates | SSE + in-memory bus | WebSockets, Redis | One-way, plain HTTP, no extra service | One worker only |
| Quality | Labeled eval + judge swarm + kappa | Manual spot checks | Repeatable, business metrics | Synthetic data, judges share the model |
| Change | Improver proposes, human applies | Auto-apply, fine-tuning | Reviewable diffs, guard metric | Slower, needs a person |
| CI | Mock LLM | Real LLM in CI | Free, fast, no secrets in CI | CI doesn't measure real AI quality |
| Observability | Langfuse, optional | None / required | See every decision; app works without it | Another service to run |

## The 10 principles

Every answer above comes back to one of these:

1. **The LLM is one step, not the system.** Rules, validation and people around it.
2. **Fail closed.** Unknown, broken or slow → a human, never a page.
3. **Two locks on paging.** The action that wakes people gets independent checks.
4. **Safe beats quiet.** Default to SEV2, floors beat caps.
5. **Data, not code, for what changes often.** Rules in YAML, prompts in versioned files.
6. **Pure functions where it matters.** Rules, gate, metrics, analysis: easy to test.
7. **Measure what costs money.** SEV1 recall, false pages, reviewer load.
8. **Judges never see the answer key.** Then check the judges against it.
9. **Humans approve changes.** The improver proposes; a person applies.
10. **Simple until proven otherwise.** SQLite, TF-IDF, in-memory bus, each with a clear upgrade path.
