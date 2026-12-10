"""Tiny helpers shared by the e2e scripts. Standard library only, so the scripts run
with any Python 3.10+ on the host, no install needed.

Every check prints one line:

    PASS  <case id>  <what is tested>
          expect: ...   got: ...

Target: E2E_BASE_URL if set, else http://localhost:<APP_PORT>, where APP_PORT comes
from the environment or the repo's .env (the port docker compose publishes), else 8000.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def _app_port() -> str:
    """APP_PORT from the environment, else from .env (only that key is read)."""
    if os.environ.get("APP_PORT"):
        return os.environ["APP_PORT"]
    env_file = ROOT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("APP_PORT="):
                return line.split("=", 1)[1].strip().strip('"') or "8000"
    return "8000"


BASE_URL = os.environ.get("E2E_BASE_URL", f"http://localhost:{_app_port()}").rstrip("/")
TIMEOUT_S = float(os.environ.get("E2E_TIMEOUT_S", "60"))

# Windows consoles default to a legacy code page; model output may hold any character.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
    GREEN = RED = YELLOW = DIM = RESET = ""


@dataclass
class Response:
    status: int
    body: str
    headers: dict[str, str]

    def json(self) -> Any:
        return json.loads(self.body)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # keep 303 visible to the test


_opener = urllib.request.build_opener(_NoRedirect)


def request(
    method: str,
    path: str,
    *,
    json_body: Any = None,
    form: dict[str, str] | None = None,
    timeout: float = TIMEOUT_S,
) -> Response:
    """HTTP call that never raises on 4xx/5xx: the status is part of what we test."""
    data: bytes | None = None
    headers: dict[str, str] = {}
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        from urllib.parse import urlencode

        data = urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(BASE_URL + path, data=data, method=method, headers=headers)
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return Response(resp.status, resp.read().decode(), dict(resp.headers))
    except urllib.error.HTTPError as exc:
        return Response(exc.code, exc.read().decode(errors="replace"), dict(exc.headers))


def new_id(prefix: str = "E2E") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@dataclass
class Report:
    """Collects case results and prints them as they happen."""

    title: str
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    failures: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        print(f"\n=== {self.title}  ({BASE_URL}) ===")

    def check(self, case: str, what: str, ok: bool, expect: str, got: Any) -> bool:
        tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"{tag}  {case:<6} {what}")
        print(f"{DIM}      expect: {expect}\n      got:    {got}{RESET}")
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.failures.append(f"{case} {what}")
        return ok

    def skip(self, case: str, what: str, why: str) -> None:
        print(f"{YELLOW}SKIP{RESET}  {case:<6} {what}\n{DIM}      why:    {why}{RESET}")
        self.skipped += 1

    def note(self, text: str) -> None:
        print(f"{DIM}      {text}{RESET}")

    def finish(self) -> int:
        print(
            f"--- {self.title}: {self.passed} passed, {self.failed} failed, {self.skipped} skipped"
        )
        return 1 if self.failed else 0


def app_is_up() -> bool:
    try:
        return request("GET", "/health", timeout=5).status == 200
    except OSError:
        return False


def require_app(report: Report) -> None:
    if not app_is_up():
        print(
            f"{RED}App not reachable at {BASE_URL}.{RESET} Start it first:\n"
            "  docker compose up -d --build\n"
            "  docker compose exec app triage seed"
        )
        sys.exit(2)


def llm_available() -> bool:
    """True if POST /tickets can reach the LLM. A body that fails validation is not
    enough (422 comes before the LLM), so send a tiny real ticket."""
    resp = request(
        "POST",
        "/tickets",
        json_body={
            "id": new_id("E2E-PROBE"),
            "subject": "probe",
            "body": "e2e probe ticket, ignore",
            "customer_id": "cus_e2e",
            "customer_tier": "free",
        },
    )
    return resp.status == 201


def triage(
    subject: str, body: str, customer_id: str = "cus_e2e", tier: str | None = "free"
) -> tuple[str, Response]:
    """POST one ticket with a fresh id. Returns (ticket id, response)."""
    ticket_id = new_id()
    payload: dict[str, Any] = {
        "id": ticket_id,
        "subject": subject,
        "body": body,
        "customer_id": customer_id,
    }
    if tier is not None:
        payload["customer_tier"] = tier
    return ticket_id, request("POST", "/tickets", json_body=payload)


def trigger_names(outcome: dict[str, Any]) -> list[str]:
    return [t["trigger"] for t in outcome.get("triggers", [])]


def short(outcome: dict[str, Any]) -> str:
    """One-line view of a pipeline outcome for the 'got:' line."""
    r = outcome["result"]
    line = (
        f"severity={r['severity']} (ai said {outcome['raw_ai_severity']}), "
        f"confidence={r['confidence']}, rules={r['applied_rules']}, "
        f"triggers={trigger_names(outcome)}, paged={outcome['paged']}"
    )
    reason = r.get("needs_human_reason") or ""
    if reason.startswith(("llm_error", "invalid_output")):
        # The AI timed out or answered badly: the pipeline used its safe default.
        line += f"  [AI fail-safe used: {reason}]"
    return line
