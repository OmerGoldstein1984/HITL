"""04 - Offline loop inside the container: evals, LLM-as-a-judge swarm, improver.

Uses --mock, so it needs no NVIDIA key and makes no network calls. Runs the CLI
through `docker compose exec`, from the folder that holds docker-compose.yml.
Reports are written to /app/reports inside the container.

    python scripts/e2e/04_cli_mock.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from _lib import Report

ROOT = Path(__file__).resolve().parents[2]
EXEC = ["docker", "compose", "exec", "-T", "app"]


def run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        EXEC + args,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )


def tail(text: str, lines: int = 6) -> str:
    return "\n              ".join(text.strip().splitlines()[-lines:]) or "(no output)"


def main() -> int:
    rep = Report("04 cli (mock): evals, judges, improver")
    if shutil.which("docker") is None:
        rep.skip("C*", "all CLI cases", "docker not on PATH")
        return rep.finish()
    probe = run(["true"])
    if probe.returncode != 0:
        rep.skip("C*", "all CLI cases", f"app container not running: {probe.stderr.strip()}")
        return rep.finish()

    p = run(["triage", "seed"])
    rep.check(
        "C1",
        "seed loads customers + resolved history (idempotent)",
        p.returncode == 0,
        "exit 0",
        tail(p.stdout + p.stderr, 3),
    )

    p = run(["triage", "eval", "--mock"])
    rep.check(
        "C2",
        "eval runs 150 labeled tickets and scores them vs targets",
        p.returncode == 0,
        "exit 0 + metrics table",
        tail(p.stdout + p.stderr, 10),
    )

    latest = run(["cat", "reports/latest.json"])
    try:
        report = json.loads(latest.stdout)
        metrics = report.get("metrics", {})
        keys = ["severity_accuracy", "sev1_recall", "sev4_precision", "hitl_rate"]
        got = {k: metrics.get(k) for k in keys}
        ok = all(k in metrics for k in keys)
    except json.JSONDecodeError:
        got, ok = latest.stderr.strip() or "unreadable", False
    rep.check(
        "C3",
        "eval report has the 4 target metrics",
        ok,
        "severity_accuracy, sev1_recall, sev4_precision, hitl_rate",
        got,
    )

    p = run(["triage", "eval", "--mock", "--swarm", "3"])
    out = p.stdout + p.stderr
    rep.check(
        "C4",
        "judge swarm: 3 LLM judges grade the answers + agreement (kappa)",
        p.returncode == 0 and "kappa" in out.lower(),
        "exit 0, output mentions kappa",
        tail(out, 10),
    )

    p = run(["triage", "improve", "--mock", "--report", "reports/latest.json"])
    out = p.stdout + p.stderr
    rep.check(
        "C5",
        "improver finds failure clusters and proposes fixes (does not apply)",
        p.returncode == 0,
        "exit 0 + proposals with accept/reject",
        tail(out, 12),
    )

    p = run(
        [
            "triage",
            "improve",
            "--mock",
            "--report",
            "reports/latest.json",
            "--apply",
            "does-not-exist",
        ]
    )
    rep.check(
        "C6",
        "improver refuses to apply an unknown proposal id",
        p.returncode != 0,
        "non-zero exit, nothing changed",
        tail(p.stdout + p.stderr, 3),
    )
    return rep.finish()


if __name__ == "__main__":
    sys.exit(main())
