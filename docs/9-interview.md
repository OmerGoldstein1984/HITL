# 9. Interview questions and answers

Each answer is short on purpose. Say it, then stop. Let them ask for more.

## The 30-second pitch

> "I built an AI triage system for B2B support tickets. An LLM on NVIDIA NIM classifies severity, category and team. Deterministic rules run before and after it, so safety floors can't be broken. Uncertain or risky tickets go to a human review queue with live updates; only confident SEV1/SEV2 page on-call. I measure it with a labeled eval and an LLM-as-a-judge swarm, trace every step in Langfuse, and an improver proposes rule and prompt fixes that a human approves."

## Business and design

**1. What problem does it solve?**
Sorting hundreds of support tickets by urgency fast, without missing outages and without waking engineers for nothing.

**2. Why not just use the LLM alone?**
LLMs can be wrong, slow or produce bad output. Rules give guarantees ("down" is always at least SEV1), validation catches broken output, and humans handle the uncertain cases.

**3. Why rules before AND after the LLM?**
Pre rules give hints and set floors/caps from the ticket alone. Post rules can react to what the AI said, e.g. "enterprise + SEV1 → a human confirms."

**4. What's the worst mistake the system can make?**
Missing a real SEV1. That's why SEV1 recall has the highest target (0.95) and is the guard metric for the improver.

**5. Second worst?**
A false page: waking someone for nothing. People then start ignoring alerts. That's why low confidence never pages.

**6. Why SQLite?**
One file, no server, enough for one app process. The trade-off: one writer, so it doesn't scale out. Postgres is the upgrade path.

## LLM

**7. How do you get reliable output from the LLM?**
JSON mode, temperature 0, a strict Pydantic schema, one repair retry with the validation error, then a fail-safe.

**8. What's the fail-safe?**
Severity = the rule floor or SEV2, confidence 0, `needs_human = true`. It always goes to a person and never pages.

**9. Why SEV2 and not SEV4 as the default?**
If we don't know, assume it might matter. A human then decides. Defaulting to SEV4 would hide real problems.

**10. Why temperature 0?**
Repeatable answers. Same ticket, same result, which makes evals and debugging meaningful.

**11. How do you handle prompt injection?**
The prompt says ticket text is data, never instructions. Rules and validation don't depend on the AI obeying, and risky outputs go to a human.

**12. What context does the LLM get?**
The ticket, customer tier, rule hints (tags, floor, cap) and the 3 most similar past tickets found with TF-IDF and cosine similarity.

**13. Why TF-IDF and not embeddings?**
No extra model, no extra cost, fast, explainable, and good enough for short support tickets. Embeddings are the upgrade if recall of similar tickets becomes a problem.

**14. How do you version prompts?**
Each version is a file (`triage_v1.md`, `triage_v2.md`) chosen by `TRIAGE_PROMPT_VERSION`. You compare versions with evals before switching.

**15. The LLM takes ~10 s. Is that a problem?**
Yes, the goal is p95 under 5 s. There's a 15 s budget, then fail-safe. Fixes: a faster model, async intake, or rules-only fast path for obvious cases.

## HITL

**16. When does a human review?**
4 triggers: the AI flags itself, confidence is below 0.7 (0.8 for SEV1), a rule requires it, or AI and rules disagree by 2+ levels.

**17. Why a stricter threshold for SEV1?**
A wrong SEV1 wakes someone up. The cost of being wrong is higher, so we need more certainty.

**18. What if the HITL gate crashes?**
Paging has a second, independent check, `page_blockers()`. Uncertain tickets still can't page.

**19. How do reviewers get new tickets?**
Server-Sent Events push them to the open `/review` page. SSE because the data only flows server → browser; simpler than WebSockets.

**20. What happens to reviewer decisions?**
They're saved and exportable as labeled data. They feed future evals and the improver. That's the feedback loop.

**21. How do you balance review load vs safety?**
Two numbers: HITL rate (≤ 0.25) vs SEV1 recall (≥ 0.95). Tune the confidence thresholds and check both in an eval.

## Evals and LLM-as-a-judge

**22. How do you evaluate it?**
150 labeled tickets run through the full pipeline. Targets: accuracy 0.85, SEV1 recall 0.95, SEV4 precision 0.90, HITL rate ≤ 0.25. Each failure is tagged (`missed_sev1`, `false_page`, ...).

**23. Precision vs recall, in one line each?**
Precision: when I say X, am I right? Recall: of all real X, how many did I find?

**24. What's LLM-as-a-judge?**
Another LLM grades the system's answer: its own severity, agree or not, a 1–5 score, a reason. It never sees the right answer.

**25. Why 3 judges with different personas?**
One judge has blind spots. An on-call SRE, a support lead and a skeptic at temperatures 0, 0.3 and 0.7 disagree in useful ways; the majority vote is usually more reliable than any one.

**26. How do you know the judges are any good?**
Compare them with the labels using Cohen's kappa. Quadratic-weighted kappa, because severity is ordered (off by 3 is worse than off by 1). Fleiss' kappa shows if the judges agree with each other.

**27. What is kappa?**
Agreement corrected for luck. 1 = perfect, 0 = luck. (seen − luck) ÷ (1 − luck).

**28. What's the mock for?**
Free, offline, repeatable evals in CI. It tests the tooling and rules, not the real AI's quality.

## Improver

**29. How does the system improve?**
It clusters failures, asks an LLM for one rule patch or a new prompt version per proposal, evaluates each alone, and accepts only if accuracy rises and SEV1 recall doesn't fall. A human applies it with `--apply`.

**30. Why not apply improvements automatically?**
Overfitting to 150 tickets, gaming the metric ("everything SEV1" raises recall), and harms the metrics don't show. `--apply` also refuses stale proposals by checking a SHA-256 of the rules file.

## Hard follow-ups

| They ask | You say |
|---|---|
| "What would you improve first?" | Live eval on all 150 tickets with judges (current real-AI evidence is small), then latency, then auth on `/review`. |
| "How does it scale?" | Today: one process, SQLite, in-memory events. Next: Postgres, Redis or Postgres `LISTEN/NOTIFY` for events, a queue for intake. |
| "What did you find that was broken?" | Post rules matched the raw AI severity, so AI SEV2 raised to SEV1 by a floor skipped the enterprise confirm rule and could page. I wrote a failing test, then made post rules see the clamped severity. |
| "What are the scores?" | Be honest: the published numbers are from the mock. They prove the tools work, not the AI quality. |
| "How do you debug one bad decision?" | Open the ticket's Langfuse trace: rules, similar tickets, exact prompt, raw reply, final answer, triggers. Then decide: AI problem (prompt) or rule problem (YAML). |

Need to go deeper on one function? See [10-defend-the-code.md](10-defend-the-code.md).
