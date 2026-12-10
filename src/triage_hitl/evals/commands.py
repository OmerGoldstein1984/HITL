"""`triage eval`: run the labeled dataset and write `reports/eval-<UTC>.json` + `latest.json`.

Exit codes: 0 after a completed run, even if targets fail (it is a measurement);
1 for a bad dataset, or a missing `NVIDIA_API_KEY` without `--mock`.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import Final

import typer

from triage_hitl.agent.client import NimConfigError
from triage_hitl.evals.metrics import SEVERITIES
from triage_hitl.evals.runner import (
    DatasetError,
    EvalReport,
    build_eval_pipeline,
    load_dataset,
    run_eval,
    write_report,
)
from triage_hitl.evals.swarm import DEFAULT_JUDGE_CONCURRENCY, SwarmReport, build_judges
from triage_hitl.models import Settings
from triage_hitl.observability import configure_logging, flush_tracer, get_tracer

__all__ = ["DEFAULT_CONCURRENCY", "REPORTS_DIR", "eval", "format_summary"]

REPORTS_DIR: Final = Path("reports")
DEFAULT_CONCURRENCY: Final = 4


def _fmt(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def format_summary(report: EvalReport, path: Path) -> str:
    """Compact text table: headline metrics with target pass/fail, then the details."""
    m = report.metrics
    lines = [
        f"eval {report.run_id}  model={report.model}  prompt={report.prompt_version}  "
        f"mock={report.mock}",
        f"dataset {report.dataset.path} (n={report.dataset.records}, "
        f"sha256 {report.dataset.sha256[:12]})  duration {report.duration_s:.1f}s",
        "",
        f"{'metric':<22}{'value':>8}  {'target':<9}status",
    ]
    for t in m.targets:
        status = {True: "PASS", False: "FAIL", None: "n/a"}[t.passed]
        lines.append(f"{t.name:<22}{_fmt(t.value):>8}  {t.op} {t.target:<6}{status}")
    lines += [
        f"{'category_accuracy':<22}{_fmt(m.category_accuracy):>8}",
        f"{'team_accuracy':<22}{_fmt(m.team_accuracy):>8}",
        f"{'invalid_output_rate':<22}{_fmt(m.invalid_output_rate):>8}",
        f"{'paged':<22}{m.paged:>8}",
        f"{'latency_ms p50/p95':<22}{_fmt(m.latency_ms_p50, 0):>8} / {_fmt(m.latency_ms_p95, 0)}",
        "",
        f"{'severity':<10}{'prec':>7}{'recall':>8}{'f1':>7}{'n':>5}",
    ]
    for sev, s in m.per_severity.items():
        lines.append(
            f"{sev:<10}{_fmt(s.precision, 2):>7}{_fmt(s.recall, 2):>8}{_fmt(s.f1, 2):>7}"
            f"{s.support:>5}"
        )
    header = "".join(f"{s.value:>6}" for s in SEVERITIES)
    lines += ["", f"{'expected/got':<12}{header}"]
    for exp, row in m.confusion_matrix.items():
        lines.append(f"{exp:<12}" + "".join(f"{row[s.value]:>6}" for s in SEVERITIES))
    if report.swarm is not None:
        lines += ["", *_swarm_lines(report.swarm)]
    kinds = Counter(k for f in report.failures for k in f.kinds)
    detail = ", ".join(f"{k} {n}" for k, n in sorted(kinds.items())) or "none"
    lines += [
        "",
        f"failures: {len(report.failures)} tickets ({detail})",
        f"report: {path}  (and {path.parent / 'latest.json'})",
    ]
    return "\n".join(lines)


def _swarm_lines(sw: SwarmReport) -> list[str]:
    lines = [
        f"swarm: {sw.n_judges} judges, {sw.calls} calls, {sw.invalid_calls} invalid, "
        f"{sw.duration_s:.1f}s",
        f"{'kappa vs labels':<26}{'kappa':>7}{'qw-kappa':>10}{'acc':>7}",
        f"{'system':<26}{_fmt(sw.system_kappa_vs_labels):>7}"
        f"{_fmt(sw.system_weighted_kappa_vs_labels):>10}",
    ]
    for j in sw.per_judge:
        label = f"{j.name} t={j.temperature:g}"
        lines.append(
            f"{label:<26}{_fmt(j.kappa_vs_labels):>7}{_fmt(j.weighted_kappa_vs_labels):>10}"
            f"{_fmt(j.accuracy_vs_labels):>7}"
        )
    lines += [
        f"{'majority':<26}{_fmt(sw.majority_kappa_vs_labels):>7}"
        f"{_fmt(sw.majority_weighted_kappa_vs_labels):>10}"
        f"{_fmt(sw.majority_accuracy_vs_labels):>7}",
        f"judge agreement: pairwise kappa {_fmt(sw.mean_pairwise_judge_kappa)}, "
        f"pairwise agreement {_fmt(sw.mean_pairwise_judge_agreement)}, "
        f"fleiss kappa {_fmt(sw.fleiss_kappa)}",
        f"judge disagreements: {len(sw.judge_disagreements)} tickets "
        f"({sw.no_majority_tickets} without majority)",
    ]
    return lines


def eval(  # the name is fixed by cli.py's dispatch
    dataset: Path,
    swarm: int,
    mock: bool,
    *,
    reports_dir: Path = REPORTS_DIR,
    concurrency: int = DEFAULT_CONCURRENCY,
    judge_concurrency: int = DEFAULT_JUDGE_CONCURRENCY,
) -> None:
    """CLI entry (`triage eval`)."""
    try:
        records = load_dataset(dataset)
    except DatasetError as exc:
        typer.echo(f"eval: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    settings = Settings()
    key = settings.nvidia_api_key.get_secret_value().strip() if settings.nvidia_api_key else ""
    if not mock and not key:
        typer.echo("eval: NVIDIA_API_KEY is not set; set it or pass --mock", err=True)
        raise typer.Exit(code=1)

    if swarm < 0:
        typer.echo("eval: --swarm must be 0 or more", err=True)
        raise typer.Exit(code=1)

    configure_logging("ERROR")
    pipeline = build_eval_pipeline(settings, mock=mock)
    try:
        judges = (
            build_judges(swarm, settings, mock=mock, tracer=None if mock else get_tracer(settings))
            if swarm > 0
            else []
        )
        report = asyncio.run(
            run_eval(
                records,
                pipeline,
                concurrency,
                dataset_path=dataset,
                mock=mock,
                judges=judges,
                judge_concurrency=judge_concurrency,
            )
        )
    except NimConfigError as exc:
        typer.echo(f"eval: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        if not mock:
            flush_tracer()

    path = write_report(report, reports_dir)
    typer.echo(format_summary(report, path))
