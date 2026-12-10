# 6. The improver: the robot suggests its own fixes

## Simple

After the exam (eval), the robot looks at its mistakes and says: "I think this new rule would help." Then it **tests** the idea on the exam again. If the score goes up and no emergencies are missed, the idea is **kept as a suggestion**. A **person** reads it and decides whether to use it.

The robot **never changes itself** without a person saying yes.

## The loop

```mermaid
flowchart TD
    A["triage eval<br/>reports/latest.json"] --> B["1. Analyze<br/>group mistakes into patterns"]
    H["Human decisions<br/>/review/export.jsonl"] -.->|--decisions| B
    B --> C["2. Propose<br/>LLM suggests up to 5 fixes"]
    C --> D["3. Test each fix alone<br/>run the eval again, in memory"]
    D --> E{"4. Decide<br/>accuracy up AND<br/>SEV1 recall not down?"}
    E -->|yes| ACC["accepted"]
    E -->|no| REJ["rejected, with the reason"]
    ACC --> F["Saved: reports/proposals/&lt;id&gt;.json"]
    REJ --> F
    F --> G["5. A person reads it"]
    G -->|"triage improve --apply &lt;id&gt;"| W["Written to rules.yaml<br/>or prompts/triage_vN.md"]
    W --> A
```

## Step by step

**1. Analyze** (`improver/analyze.py`). Group mistakes into patterns ("clusters"):

| Cluster | Means |
|---|---|
| `severity_pair` | e.g. "SEV1 tickets called SEV2" happened 9 times |
| `rule_override` | A rule changed the AI's answer, and the final answer is wrong. The rule is the problem, not the AI. |
| `category_pair` | e.g. "billing called bug" |
| `tier` | Mistakes per customer tier |
| `judge_disagreement` | The AI judges disagreed with the system |
| `human_correction` | A reviewer changed the AI's answer |

**2. Propose** (`improver/propose.py`, prompt `prompts/improver_v1.md`). The LLM sees the scores, the clusters with examples, the current rules and prompt. It suggests fixes of 2 kinds:

| Kind | What changes | Example |
|---|---|---|
| `rule_change` | Add, modify or remove **one** rule in `rules.yaml` | Add rule `widespread-failure`: "every request fails" → floor SEV1 |
| `prompt_edit` | A **new** prompt version, e.g. `triage_v2.md` | Clearer SEV1 vs SEV2 definitions |

**3. Test** each fix **alone**, against the current setup, on the same 150 tickets. Nothing is written to disk.

**4. Decide** (`decide()` in `improver/propose.py`):

- ✅ **Accepted** if the target score (`severity_accuracy`) goes **up** **and** `sev1_recall` does **not** go down.
- ❌ **Rejected** otherwise, with the reason, e.g. `lowers sev1_recall 0.550 -> 0.500`.

`sev1_recall` is the **guard metric**: a fix that catches fewer emergencies is never accepted, even if it's right more often overall.

**5. Apply.** A person reads the proposal (diff, reason, before/after scores) and runs:

```bash
uv run triage improve --apply <id>
```

`--apply` refuses if:

| Refuses when | Why |
|---|---|
| The proposal was rejected | Only accepted fixes can be applied |
| It was already applied | No double changes |
| `rules.yaml` changed since the proposal was made | The fix was tested on an older file (checked with a SHA-256 fingerprint). Run `triage improve` again. |
| The new rules or prompt don't validate | Never write a broken file |

Rules take effect on the next app start. A new prompt is used when you set `TRIAGE_PROMPT_VERSION=v2`.

## Commands

```bash
uv run triage eval --mock                       # 1. take the exam
uv run triage improve --mock                    # 2. get suggestions (fake AI, free)
uv run triage improve                           # or with the real AI
uv run triage improve --decisions decisions.jsonl   # also learn from reviewers
ls reports/proposals/                           # 3. read the suggestions
uv run triage improve --apply <id>              # 4. use one
uv run triage eval --mock                       # 5. check the new score
```

## Why a person must approve

| Risk | Without a person |
|---|---|
| **Overfitting** | A fix that only works on these 150 tickets, not on real ones |
| **Gaming** | A rule like "everything is SEV1" raises recall but pages everyone |
| **Hidden harm** | Better accuracy, but a new kind of mistake the scores don't show |

The tests catch some of this. A person catches the rest.

## Known limits

- Each fix is tested **alone**. Two accepted fixes might not work well **together**. Re-run the eval after applying one.
- A real `triage improve` makes about 150 AI calls per suggestion, and has no spending limit.
- Reviewer decisions reach the improver only through a download (`/review/export.jsonl` → `--decisions`).

## Say it in an interview

> "The improver closes the loop: it clusters eval failures and human corrections, asks an LLM for targeted rule patches or new prompt versions, and evaluates each one in isolation against the baseline. A proposal is accepted only if severity accuracy rises and SEV1 recall doesn't drop; even then nothing changes until a human runs `--apply`, which also refuses stale proposals by checking a SHA-256 of the rules file."
