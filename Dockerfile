# syntax=docker/dockerfile:1.7
# Triage-HITL app image: FastAPI + Uvicorn on port 8000, non-root, SQLite at /data.

ARG PYTHON_IMAGE=python:3.12-slim

# --- uv binary (pinned) --------------------------------------------------------
FROM ghcr.io/astral-sh/uv:0.9.17 AS uv

# --- builder: resolve and install deps into /app/.venv -------------------------
FROM ${PYTHON_IMAGE} AS builder

COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first (cached layer while only src/ changes).
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

# Then the project itself, installed non-editable so the venv is self-contained.
COPY pyproject.toml uv.lock .python-version ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- runtime ---------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /data /app/data /app/reports \
    && chown app:app /data /app/data /app/reports

WORKDIR /app

COPY --from=builder --chown=app:app /app/.venv /app/.venv

# Seed files (data/seed/, data/labeled.jsonl) land in /app/data, which is the
# relative path `data/...` from WORKDIR. data/ may not exist yet, so copy it via a
# bind mount instead of COPY (COPY fails on a missing source).
RUN --mount=type=bind,source=.,target=/ctx \
    if [ -d /ctx/data ]; then cp -r /ctx/data/. /app/data/; fi \
    && chown -R app:app /app/data

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TRIAGE_DB_PATH=/data/triage.db

USER app

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

CMD ["uvicorn", "triage_hitl.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
