# 4. HITL: when a person decides

## Simple

**HITL** means **H**uman **I**n **T**he **L**oop: a person stays in charge.

The robot does the easy work. When it's **unsure**, or the ticket is **risky**, it hands the ticket to a person. And it **never** wakes an engineer with an unsure guess.

## The 4 reasons a person must check (triggers)

| Trigger | Simple | Real rule | Example |
|---|---|---|---|
| `ai_flagged` | The AI says "please check" | The AI set `needs_human = true` | "Ticket can be read two ways" |
| `low_confidence` | The AI isn't sure enough | Confidence below `0.7`, or below `0.8` when the final answer is SEV1 | AI says SEV1 at 0.75 |
| `rule` | A rule says "always ask a person" | A post rule has `require_human` | Enterprise SEV1, a security word ("breach", "leaked"), a legal word ("lawyer", "GDPR") |
| `disagreement` | Rules and AI disagree a lot | AI is 2+ levels below the rule floor, or 2+ above the cap | Ticket says "down" (floor SEV1), AI says SEV3 |

Code: `evaluate()` in `hitl/gate.py`.

Why a higher bar for SEV1: a wrong SEV1 wakes someone up. So we want to be extra sure.

Why disagreement needs a gap of 2: a gap of 1 is normal (rules fix it quietly). A gap of 2 means the AI and the rules see the ticket very differently, so a person should look.

## Paging: when is the engineer called?

```mermaid
flowchart TD
    A["Final answer after rules"] --> B{"Any trigger?"}
    B -->|yes| Q["Goes to the review queue"]
    B -->|no| C
    Q --> C{"page_blockers() finds a reason?<br/>trigger, AI needs_human,<br/>rule needs human, low confidence"}
    C -->|yes| N["❌ NOT paged<br/>a person decides first"]
    C -->|no| D{"SEV1 or SEV2?"}
    D -->|yes| P["🚨 PAGED"]
    D -->|no| N2["Normal list"]
```

**Two locks, not one.** The gate (`hitl/gate.py`) finds triggers. `page_blockers()` (`pipeline.py`) checks again, on its own. So even if the gate fails to load, an unsure ticket still never pages.

In this demo, a page is a log line: `page.simulated`. In a real company it would call PagerDuty or Opsgenie.

## The review page (`/review`)

```mermaid
sequenceDiagram
    participant P as Pipeline
    participant Q as Review queue (database)
    participant B as EventBus
    participant UI as /review page
    actor R as Reviewer
    P->>Q: enqueue ticket + triggers
    Q->>B: "review.created"
    B-->>UI: live update (SSE)
    UI-->>R: new card appears
    R->>UI: Accept AI, or Save correction
    UI->>Q: POST /review/{id}/decision
    Q->>B: "review.resolved"
    B-->>UI: card disappears on every open page
```

What the reviewer sees on each card: the ticket, the AI's answer and reason, the triggers (why it's here), and similar past tickets.

What the reviewer can do:

| Button | Meaning |
|---|---|
| **Accept AI** | The AI was right. Keep its severity, category, team. |
| **Save correction** | Change severity, category or team. Add notes. Empty fields keep the AI's value. |

**Live updates (SSE).** SSE = Server-Sent Events. The server pushes new cards to the open page without reloading. Simpler than WebSockets, because data only flows one way (server → browser).

## Why human decisions are gold

Every decision is saved. `GET /review/export.jsonl` downloads all of them in the same format as the test answers (`data/labeled.jsonl`). So:

- They become **new test data** for evals.
- The **improver** reads them (`triage improve --decisions file.jsonl`) to find where the AI is wrong.

This is the **feedback loop**: the AI is unsure → a person decides → the decision teaches the system.

## Trade-offs

| Too many sent to people | Too few sent to people |
|---|---|
| Reviewers drown in work | Wrong answers slip through, false pages |
| The AI saves no time | People stop trusting it |
| Goal: HITL rate **25% or less** | Goal: SEV1 recall **95%+**, few false pages |

Tune it with `TRIAGE_CONFIDENCE_THRESHOLD` and `TRIAGE_SEV1_CONFIDENCE_THRESHOLD`, then run an eval to see what changed.

## Known limits

- The review page has **no login**. Put it behind a web server with a password before others can reach it.
- When a reviewer confirms a SEV1, the app does **not** page automatically. The reviewer must call the on-call person.
- The review queue updates only in one app process (in-memory EventBus).

## Say it in an interview

> "HITL here has 4 triggers: the model flags itself, confidence is under a threshold that's stricter for SEV1, a deterministic rule requires review, or the model and rules disagree by 2+ levels. Paging has a second, independent check, so a low-confidence SEV1 can never page even if the gate breaks. Reviewer decisions are exported as labeled data, which closes the loop into evals and the improver."
