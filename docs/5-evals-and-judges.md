# 5. Evals and LLM-as-a-judge

## Simple

How do we know the robot is good? **We give it a test.**

- **The eval** is the exam: 150 tickets where we already know the right answer.
- **The judges** are 3 AI teachers who also grade the robot's answers, each with a different personality.

## The eval (the exam)

```mermaid
flowchart LR
    A[("data/labeled.jsonl<br/>150 tickets + right answers")] --> B["Run each ticket through<br/>the real pipeline"]
    B --> C["Compare AI answer<br/>vs right answer"]
    C --> D["Scores + list of mistakes"]
    D --> E[("reports/latest.json<br/>+ reports/eval-<time>.json")]
```

Command:

```bash
uv run triage eval --mock             # fake AI: free, offline, 1 second
uv run triage eval                    # real AI: needs NVIDIA_API_KEY, ~150 calls
uv run triage eval --swarm 3          # also run 3 AI judges
```

**Mock vs real.** The mock (`evals/mock.py`) is a fake AI that only matches words. Use it to test the tools and the rules for free. Its scores say **nothing** about the real AI.

## The scores

| Score | Simple | Formula | Goal |
|---|---|---|---|
| `severity_accuracy` | Right level | right ÷ all | ≥ 0.85 |
| `sev1_recall` | Emergencies caught | real SEV1 found ÷ all real SEV1 | ≥ 0.95 |
| `sev4_precision` | "Noise" really is noise | real SEV4 among those called SEV4 ÷ all called SEV4 | ≥ 0.90 |
| `hitl_rate` | Sent to a person | sent to person ÷ all | ≤ 0.25 |
| category / team accuracy | Right kind / right team | right ÷ all | no goal |
| `invalid_output_rate` | AI broke the form | fail-safe used ÷ all | low |
| latency p50 / p95 | Typical / slow time | middle / slowest 5% | p95 under 5 s (spec) |

**Why recall for SEV1 and precision for SEV4?**

- **SEV1 recall:** missing an outage is the worst mistake. Recall counts what we **missed**.
- **SEV4 precision:** calling a real problem "noise" means nobody ever looks at it. Precision counts what we **wrongly** threw in the noise box.

**Example.** 20 real SEV1 tickets. The AI catches 19 → recall = 19 ÷ 20 = **0.95** ✅.

## Mistake types (failures)

Every wrong ticket is tagged in the report:

| Tag | Meaning |
|---|---|
| `missed_sev1` | Real SEV1, AI said less. **Worst.** |
| `false_page` | Paged, but it wasn't SEV1/SEV2 |
| `wrong_severity` | Wrong level |
| `wrong_category` | Wrong kind |
| `wrong_team` | Wrong team |
| `invalid_output` | The AI's form was broken twice, so the fail-safe was used |

## LLM-as-a-judge (the AI teachers)

**Simple:** labels are expensive (a person must write each one). So we also ask other AIs to grade the answers.

**How each judge works** (`evals/swarm.py`, prompt `prompts/judge_v1.md`):

1. The judge sees the ticket and the system's answer. **It never sees the right answer.**
2. It decides the severity on its own first.
3. Then it grades the system: agree yes/no, a score 1 to 5, and a short reason.

| Score | Meaning |
|---|---|
| 5 | Fully right |
| 4 | Right level, small mistake in category/team |
| 3 | Off by one level, no harm |
| 2 | Off by one with harm (missed or false page), or off by two |
| 1 | Dangerously wrong (outage called noise) |

**The 3 judges (the swarm):**

| Judge | Personality | Temperature |
|---|---|---|
| `oncall_sre` | Fears missed outages most | 0.0 |
| `support_lead` | Thinks about how many users, tier, workarounds | 0.3 |
| `skeptic` | "Customers exaggerate." Judges facts, not tone | 0.7 |

Different personalities and temperatures make them disagree in **useful** ways. If all 3 were the same, you'd get one opinion 3 times.

## Kappa: do they agree more than luck?

**Simple:** two people flipping coins agree half the time by luck. Kappa removes the luck.

| Kappa | Means |
|---|---|
| 1.0 | Always agree |
| 0.6 – 0.8 | Good agreement |
| 0.4 – 0.6 | Medium |
| 0 | Same as luck |
| below 0 | Worse than luck |

Formula: κ = (agreement seen − agreement by luck) ÷ (1 − agreement by luck).

| Kind | Used for |
|---|---|
| **Cohen's kappa** | Two graders: system vs right answers, each judge vs right answers |
| **Quadratic-weighted kappa** (`qw-kappa`) | Same, but off by 3 levels is punished much more than off by 1. Fits severity, which has an order. |
| **Fleiss' kappa** | All 3 judges together: do they agree with each other? |
| **Majority vote** | The level most judges picked. Often better than any one judge. |

## Reading the eval output

```
kappa vs labels             kappa  qw-kappa    acc
system                      0.616     0.688
j1_oncall_sre t=0           0.489     0.748  0.627
majority                    0.667     0.765  0.764
judge agreement: pairwise kappa 0.528, ..., fleiss kappa 0.521
judge disagreements: 78 tickets (6 without majority)
failures: 60 tickets (false_page 3, missed_sev1 9, ...)
```

How to read it (these numbers are from the **mock**):

- **system kappa 0.616:** the system agrees with the answers moderately well, beyond luck.
- **majority 0.667 > system:** the judges together beat the system. A sign the system can improve.
- **fleiss 0.521:** judges often disagree with each other, so some tickets are truly hard.
- **judge disagreements: 78:** those tickets go to the improver as "look here".
- **missed_sev1 9:** the most important number to bring down.

## Why judges AND labels?

| Labels (answer sheet) | Judges |
|---|---|
| Exact truth | Opinion |
| Costly, slow to make | Cheap, any ticket, any time |
| Only on the 150 test tickets | Can grade live tickets with no labels |

We check the judges **against** the labels. If a judge agrees well with the labels, we can trust it more on new tickets that have no labels.

## Say it in an interview

> "Evals run the full pipeline on 150 labeled tickets and check 4 targets: accuracy 0.85, SEV1 recall 0.95, SEV4 precision 0.90, HITL rate under 0.25. I chose recall for SEV1 because a missed outage is the costliest error. On top, an LLM-as-a-judge swarm of 3 personas at different temperatures grades each answer without seeing the label; I measure them with Cohen's, quadratic-weighted and Fleiss' kappa, so I know how far to trust the judges before using them on unlabeled traffic."
