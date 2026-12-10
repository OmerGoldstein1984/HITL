# Triage-HITL

**A robot helper that reads customer messages, decides how bad each problem is, and asks a person when it isn't sure.**

👉 **New here? Read [docs/explained-for-kids.md](docs/explained-for-kids.md) first.** It explains everything in 5 minutes, in simple words.

📚 **Then the full docs: [docs/README.md](docs/README.md).** Business, AI words, LLM, HITL, evals and AI judges, the improver, the code map, daily recipes and interview answers. All in simple words.

## In short

- A customer message (a **ticket**) comes in.
- **Rules** check it, the **AI** guesses how bad it is (SEV1 = on fire, SEV4 = just a question), and the rules check again.
- **Not sure?** A person checks it on the review page.
- **Sure, and very bad?** The engineer on duty gets called.
- Every step is recorded, and the robot is tested and improved. A person approves every change.

## Start it with Docker

You need Docker and an NVIDIA key from build.nvidia.com.

```bash
cp .env.example .env
# Open .env and set NVIDIA_API_KEY. Change APP_PORT / LANGFUSE_PORT if 8000 or 3000 is taken.
docker compose up --build
```

In a second terminal, add demo data and send demo messages:

```bash
docker compose exec app triage seed                 # demo customers + old messages
docker compose exec app triage simulate --rate 1/s  # sends demo messages, one per second
```

Then open:

| What | Address |
|---|---|
| Review page (updates by itself) | `http://localhost:8000/review` |
| Try the API | `http://localhost:8000/docs` |
| Is it alive? | `http://localhost:8000/health` |
| Langfuse (the step recordings) | `http://localhost:3000`, login `admin@example.com` / `local-demo-password` |

To check that everything works end to end, run `python scripts/e2e/run_all.py`. It runs 36 cases and prints what each case tests. The list of cases is in [scripts/e2e/README.md](scripts/e2e/README.md).

The Langfuse login and keys in `.env.example` are **demo values. Never use them on a real server.**

## Start it without Docker

You need Python 3.12 and `uv`.

```bash
uv sync
cp .env.example .env        # set NVIDIA_API_KEY
uv run triage seed
uv run uvicorn triage_hitl.api.app:app --reload
# second terminal:
uv run triage simulate --rate 1/s
```

Try it with no key and no internet (a fake AI):

```bash
uv run triage eval --mock --swarm 3
uv run triage improve --mock
```

## Commands

Run them as `uv run triage ...`, or `docker compose exec app triage ...` inside Docker.

| Command | What it does |
|---|---|
| `triage seed` | Loads demo customers and old messages. Safe to run twice. |
| `triage simulate --rate 1/s` | Sends demo messages to the running app. |
| `triage run --input file.jsonl` | Sorts every message in a file, without the web app. |
| `triage eval` | Tests the AI on 150 messages with known answers. Saves `reports/latest.json`. Add `--swarm 3` for 3 AI judges, `--mock` for the fake AI. |
| `triage improve` | Suggests better rules or instructions and tests each one. Changes nothing yet. |
| `triage improve --apply <id>` | Uses one suggestion a person picked. |

For developers:

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

## Settings (in `.env`)

| Setting | Default | Meaning |
|---|---|---|
| `NVIDIA_API_KEY` | not set | The key for the AI. Needed for real sorting. |
| `TRIAGE_NIM_MODEL` | `nvidia/nemotron-3.5-lightning-30b-a3b` | Which AI brain to use. |
| `TRIAGE_PROMPT_VERSION` | `v1` | Which instructions file: `src/triage_hitl/agent/prompts/triage_<version>.md`. |
| `TRIAGE_CONFIDENCE_THRESHOLD` | `0.7` | Less sure than this, a person checks. |
| `TRIAGE_SEV1_CONFIDENCE_THRESHOLD` | `0.8` | Higher bar for SEV1. |
| `TRIAGE_DB_PATH` | `data/triage.db` | Where the database file lives. |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` | demo keys, `http://localhost:3000` | Recording is off unless both keys are set. |

## Rules

The rules live in `src/triage_hitl/rules/rules.yaml`. Edit them there; no code needed.

- **pre** rules run before the AI: scary words like "down" mean at least SEV1; big (enterprise) customers are never below SEV3; questions are at most SEV4.
- **post** rules run after the AI: an enterprise SEV1, a security word or a legal word always goes to a person.

## How good is it?

The numbers below come from the **fake AI**, which only matches words. They test the tools, not the real AI.

| Score | Fake AI | Goal |
|---|---|---|
| Right box (accuracy) | 0.727 | 0.85 or more |
| Emergencies caught (SEV1 recall) | 0.55 | 0.95 or more |
| "Just a question" really is one (SEV4 precision) | 0.882 | 0.90 or more |
| Sent to a person (HITL rate) | 0.14 | 0.25 or less |

The real AI takes about 10 seconds per message. It gets 15 seconds; if it is slower, or fails, a person checks the message.

## Put it online (GitHub)

GitHub tests every change (`.github/workflows/ci.yml`). When you merge to `main`, it builds the app and can install it on your server (`.github/workflows/cd.yml`).

Do these once, in order:

1. Put the project on GitHub: `git init`, then `gh repo create`.
2. Make a copy of `.env` called `.env.production`. Replace every demo value (anything with `local-demo` or `change-me`) with a strong new one, for example from `openssl rand -hex 32`. Add `LANGFUSE_NEXTAUTH_URL`, the web address of Langfuse.
3. Test the upload first. It shows what would go where and changes nothing: `DRY_RUN=1 bash scripts/sync-github-env.sh .env.production production`
4. Upload for real: `bash scripts/sync-github-env.sh .env.production production`. Passwords and keys become GitHub **secrets**; the rest become **variables**.
5. To install on a server, also add these GitHub secrets: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, `DEPLOY_SSH_KNOWN_HOSTS`. Without `DEPLOY_HOST`, GitHub only builds the app image.

To go back to an older version, run the CD workflow by hand and set `image_tag` to an older one, like `sha-1a2b3c4`.

**Safety:** the review page has no login. Put a web server with a password in front of it (like nginx or Caddy) before anyone else can reach it. **Never commit `.env` or a real key.**

## Folders

```
src/triage_hitl/
  rules/           rules.yaml + the rule checker
  agent/           talks to the AI; prompts/ has the AI's instructions
  pipeline.py      the main steps: rules -> AI -> rules -> person check -> call engineer
  hitl/            the "ask a person" part and the review list
  api/             the web app and review page
  store.py         the database
  evals/           the AI tests and judges
  improver/        suggests and applies fixes
data/              150 test messages with answers, demo data
reports/           test results and suggestions
tests/             tests for the code
deploy/            the server setup for going online
docs/              simple guides, start with docs/README.md
```

All data is made up.
