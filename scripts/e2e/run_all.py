"""Run every e2e script in order and print one summary.

    docker compose up -d --build
    python scripts/e2e/run_all.py            # all
    python scripts/e2e/run_all.py 01 03      # only some

Exit code: 0 if no case failed (skips are fine), 1 otherwise.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = sorted(p for p in HERE.glob("[0-9][0-9]_*.py"))


def main() -> int:
    wanted = sys.argv[1:]
    chosen = [p for p in SCRIPTS if not wanted or p.name[:2] in wanted]
    results: list[tuple[str, int]] = []
    for script in chosen:
        code = subprocess.call([sys.executable, str(script)], cwd=HERE)
        results.append((script.name, code))
    print("\n=== summary ===")
    for name, code in results:
        status = {0: "ok", 2: "app not running"}.get(code, "FAILED")
        print(f"  {name:<22} {status}")
    return 0 if all(code == 0 for _, code in results) else 1


if __name__ == "__main__":
    sys.exit(main())
