"""`triage` CLI shell.

Each command lazily imports `triage_hitl.<package>.commands` and calls the function
with the same name as the command, passing the options as keyword arguments.
Later tasks own those `commands.py` modules; this file stays unchanged.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import typer

app = typer.Typer(
    help="Triage-HITL: AI ticket triage with live human review.", no_args_is_help=True
)


def _dispatch(package: str, command: str, **kwargs: Any) -> None:
    module_name = f"triage_hitl.{package}.commands"
    try:
        module = importlib.import_module(module_name)
        func = getattr(module, command)
    except ModuleNotFoundError as exc:
        # Only a missing commands module (or its package) means "not implemented";
        # a missing third-party import inside an implemented module must surface.
        if exc.name not in {module_name, f"triage_hitl.{package}"}:
            raise
        func = None
    except AttributeError:
        func = None
    if func is None:
        typer.echo(f"{command}: not implemented yet", err=False)
        raise typer.Exit(code=1)
    func(**kwargs)


@app.command()
def run(
    input: Path = typer.Option(
        Path("data/seed/stream.jsonl"), "--input", help="Tickets JSONL file."
    ),
) -> None:
    """Triage every ticket in a JSONL file."""
    _dispatch("agent", "run", input=input)


@app.command()
def seed() -> None:
    """Load demo customers and resolved ticket history into the database."""
    _dispatch("seed", "seed")


@app.command()
def simulate(
    rate: str = typer.Option("1/s", "--rate", help="Ticket rate, e.g. 1/s or 10/m."),
    limit: int | None = typer.Option(None, "--limit", help="Stop after N tickets."),
    url: str = typer.Option("http://localhost:8000", "--url", help="App base URL."),
) -> None:
    """Stream demo tickets into the live review queue."""
    _dispatch("seed", "simulate", rate=rate, limit=limit, url=url)


@app.command("eval")
def eval_(
    dataset: Path = typer.Option(Path("data/labeled.jsonl"), "--dataset", help="Labeled JSONL."),
    swarm: int = typer.Option(0, "--swarm", help="Number of parallel judges (0 = off)."),
    mock: bool = typer.Option(False, "--mock", help="Use a mock LLM, no network."),
) -> None:
    """Run labeled evals and write reports/*.json."""
    _dispatch("evals", "eval", dataset=dataset, swarm=swarm, mock=mock)


@app.command()
def improve(
    report: Path = typer.Option(Path("reports/latest.json"), "--report", help="Eval report."),
    apply: str | None = typer.Option(None, "--apply", help="Apply an approved proposal by id."),
    mock: bool = typer.Option(False, "--mock", help="Mock proposer and mock eval, no network."),
    decisions: Path | None = typer.Option(
        None, "--decisions", help="Exported human decisions (labeled.jsonl schema)."
    ),
) -> None:
    """Propose prompt and rule fixes, or apply an approved one."""
    _dispatch("improver", "improve", report=report, apply=apply, mock=mock, decisions=decisions)


if __name__ == "__main__":
    app()
