# Triage-HITL

**AI support-ticket triage with a human in the loop.** An LLM classifies every incoming ticket by severity, category and owning team. Deterministic rules fence the model in, uncertain or risky cases go to a live human review page, and only confident emergencies page the on-call engineer. Every decision is traced, every model change is measured against a labeled eval set, and an AI "improver" proposes fixes that a human must approve.

> Personal portfolio project. All companies, customers and tickets are synthetic.

| Read this | For |
|---|---|
| [docs/PROJECT.md](docs/PROJECT.md) | The full write-up: business problem, flow, code map, every term, design trade-offs, results |
| [docs/project.html](docs/project.html) | A one-page visual overview (open in a browser) |
| [docs/CODE-GUIDE.md](docs/CODE-GUIDE.md) | How to read the code: reading order, key lines, patterns, interview Q&A, drills |
| [spec/SPEC.md](spec/SPEC.md) | The original spec and success criteria |
| [HANDOFF.md](HANDOFF.md) | Current status and open items |

## The problem in one paragraph

A B2B SaaS company gets hundreds of support tickets a day. Someone has to decide, for each one, *how bad is it* (SEV1 outage .. SEV4 question), *what is it* (outage, billing, security, ...) and *who owns it* (platform, payments, identity, ...). Missing an outage costs customers and SLA credits; paging an engineer at 3 a.m. for a how-to question burns the team out. The system must **never miss an emergency and never cry wolf**, while sending as few tickets as possible to humans.

## How it works

```mermaid
flowchart LR
    T[Ticket<br/>POST /tickets] --> PRE[Pre-rules<br/>keywords, tier]
    PRE --> ENR[Enrich<br/>TF-IDF similar tickets]
    ENR --> LLM[LLM triage<br/>NVIDIA NIM, JSON, temp 0]
    LLM --> POST[Post-rules<br/>floor / cap / require human]
    POST --> GATE{HITL gate}
    GATE -- trigger fired --> Q[Review queue<br/>live page via SSE]
    GATE -- confident SEV1/SEV2 --> PAGE[Page on-call]
    GATE -- confident SEV3/SEV4 --> DONE[Route to team]
    Q --> HUMAN[Human accepts / corrects]
    HUMAN --> LABELS[Labeled data]
    LABELS --> EVAL[Evals + judge swarm]
    EVAL --> IMP[AI improver proposals]
    IMP -- human --apply --> PRE
```

1. **Pre-rules** (YAML) read the raw ticket: outage words set a SEV1 floor, enterprise customers are never below SEV3, how-to questions are capped at SEV4.
2. **Enrichment** finds the 3 most similar resolved tickets (TF-IDF + cosine, a tiny RAG) and adds them to the prompt.
3. **LLM triage** on NVIDIA NIM returns strict JSON. It is validated with Pydantic; one repair retry; on failure or timeout (15 s) a **fail-safe** result (rule floor or SEV2, confidence 0) goes to a human.
4. **Post-rules** clamp the AI severity into the rule floor/cap and force review for enterprise SEV1, security and legal keywords.
5. **HITL gate** sends the ticket to a human if any of 4 triggers fires: the AI flagged itself, low confidence (0.7, or 0.8 for SEV1), a rule demands it, or the AI and rules disagree by 2+ levels.
6. **Paging** (simulated) happens only for a confident, unflagged SEV1/SEV2. A ticket waiting for a human is never auto-paged.
7. **Feedback loop**: human decisions export as labeled data; `triage eval` scores the system; a swarm of LLM judges measures agreement; `triage improve` proposes rule/prompt fixes, measures each one, and applies only what a human approves.

## Tech stack

Python 3.12 · FastAPI · Pydantic v2 · SQLModel/SQLite · NVIDIA NIM (OpenAI-compatible API) · Langfuse v2 tracing · Server-Sent Events · Typer CLI · Docker Compose · GitHub Actions CI/CD · pytest (324 tests) · mypy strict · ruff.

## Run it

Offline, no API key (mock LLM):

```bash
uv sync
uv run triage eval --mock --swarm 3     # score the system on 150 labeled tickets + 3 mock judges
uv run triage improve --mock            # propose and measure fixes
```

Full stack with Docker (needs an NVIDIA key from build.nvidia.com):

```bash
cp .env.example .env                    # set NVIDIA_API_KEY
docker compose up --build
docker compose exec app triage seed
docker compose exec app triage simulate --rate 1/s
```

| URL | What |
|---|---|
| `http://localhost:8000/review` | Live human review page |
| `http://localhost:8000/docs` | API (OpenAPI) |
| `http://localhost:3000` | Langfuse traces (demo login in `.env.example`) |

End-to-end checks against a running stack: `python scripts/e2e/run_all.py`.

Developer gates:

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

## Commands

| Command | What it does |
|---|---|
| `triage seed` | Load demo customers and resolved history (idempotent) |
| `triage simulate --rate 1/s` | Stream demo tickets into the running app |
| `triage run --input file.jsonl` | Triage a JSONL file without the web app |
| `triage eval [--mock] [--swarm N]` | Run the labeled eval set, write `reports/latest.json` |
| `triage improve [--mock]` | Propose and measure prompt/rule fixes |
| `triage improve --apply <id>` | Apply one proposal a human approved |

## Settings (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `NVIDIA_API_KEY` | unset | Needed for real LLM calls (503 without it) |
| `TRIAGE_NIM_MODEL` | `nvidia/nemotron-3.5-lightning-30b-a3b` | Model id |
| `TRIAGE_PROMPT_VERSION` | `v1` | Uses `agent/prompts/triage_<version>.md` |
| `TRIAGE_CONFIDENCE_THRESHOLD` | `0.7` | Below this a human reviews |
| `TRIAGE_SEV1_CONFIDENCE_THRESHOLD` | `0.8` | Stricter bar for SEV1 |
| `TRIAGE_DB_PATH` | `data/triage.db` | SQLite file |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_HOST` | demo | Tracing is a no-op unless both keys are set |

## Put it online

CI (`.github/workflows/ci.yml`) runs lint, types and tests on every push. CD (`.github/workflows/cd.yml`) builds the image on `main` and, if deploy secrets exist, deploys over SSH.

1. Copy `.env` to `.env.production` and replace every demo value (`local-demo`, `change-me`) with a strong secret, e.g. `openssl rand -hex 32`. Add `LANGFUSE_NEXTAUTH_URL`.
2. Dry run the upload: `DRY_RUN=1 bash scripts/sync-github-env.sh .env.production production`.
3. Upload: `bash scripts/sync-github-env.sh .env.production production` (secrets become GitHub secrets, the rest variables).
4. For server deploys add `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, `DEPLOY_SSH_KNOWN_HOSTS`. Without `DEPLOY_HOST` CD only publishes the image.
5. Roll back by running CD manually with an older `image_tag` (e.g. `sha-1a2b3c4`).

**Security:** the review page has no auth. Put it behind a reverse proxy with login before exposing it. Never commit `.env` or real keys.

## Repository map

```
src/triage_hitl/
  pipeline.py        the core flow, one ticket end to end
  models/            domain types: Ticket, Severity, TriageResult, ReviewItem, Settings
  rules/             rules.yaml + deterministic rule engine
  agent/             LLM agent, prompts/, TF-IDF enrichment, NIM client
  hitl/              gate, SQLite review queue, event bus, review service
  api/               FastAPI routes + review page template
  evals/             metrics, runner, mock LLM, judge swarm, agreement stats
  improver/          failure analysis, proposals, apply
  observability/     Langfuse tracing + JSON logs
  seed/              synthetic demo data + simulator
  store.py           SQLite persistence
data/                labeled eval set (150 tickets) + seed data
scripts/e2e/         end-to-end checks against a running stack
tests/               unit and integration tests
deploy/              production compose file
```
