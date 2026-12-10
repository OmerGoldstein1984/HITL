"""`triage improve`: propose fixes from an eval report, or apply one a human approved.

    triage improve --report reports/latest.json [--decisions d.jsonl] [--mock]
        -> reports/proposals/<id>.json per proposal, a summary on stdout.
           No source file is changed.
    triage improve --apply <id>
        -> writes that proposal's rules.yaml or new prompt version file.
           Refuses rejected, unknown, already applied, or stale proposals.

Prompt versions are selected by `TRIAGE_PROMPT_VERSION` (`Settings.prompt_version`,
default `v1`). Applying a prompt proposal only adds `triage_<version>.md`; it is not
used until that setting names it.

Exit codes: 0 on success; 1 for a missing/invalid report, missing API key without
`--mock`, or a refused `--apply`.
"""

from __future__ import annotations

import asyncio
import re
from importlib import resources
from pathlib import Path
from typing import Final

import typer
from pydantic import ValidationError

from triage_hitl.agent.client import NimConfigError
from triage_hitl.evals.runner import DatasetError, load_dataset
from triage_hitl.improver.analyze import (
    AnalysisError,
    FailureSummary,
    analyze,
    load_decisions,
    load_report,
)
from triage_hitl.improver.propose import (
    DEFAULT_MAX_PROPOSALS,
    DEFAULT_TARGET,
    GUARD_METRIC,
    EvalFn,
    LlmProposer,
    MockProposer,
    PatchError,
    ProposalRecord,
    Proposer,
    generate_proposals,
    make_eval_fn,
    rules_engine_from_text,
    sha256_text,
    validate_prompt,
)
from triage_hitl.models import Settings, utcnow
from triage_hitl.observability import configure_logging, flush_tracer, get_tracer
from triage_hitl.rules.engine import RuleConfigError

__all__ = ["DEFAULT_DATASET", "default_prompts_dir", "default_rules_path", "improve"]

DEFAULT_DATASET: Final = Path("data/labeled.jsonl")
_ID_RE: Final = re.compile(r"^(rule|prompt|invalid)-[0-9a-f]{8}$")


def default_rules_path() -> Path:
    """The packaged `rules.yaml` (the source file in an editable install)."""
    return Path(str(resources.files("triage_hitl.rules").joinpath("rules.yaml")))


def default_prompts_dir() -> Path:
    return Path(str(resources.files("triage_hitl.agent").joinpath("prompts")))


def _fail(message: str) -> typer.Exit:
    typer.echo(f"improve: {message}", err=True)
    return typer.Exit(code=1)


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def improve(  # the name is fixed by cli.py's dispatch
    report: Path,
    apply: str | None,
    mock: bool = False,
    decisions: Path | None = None,
    *,
    dataset: Path = DEFAULT_DATASET,
    proposals_dir: Path | None = None,
    rules_path: Path | None = None,
    prompts_dir: Path | None = None,
    settings: Settings | None = None,
    proposer: Proposer | None = None,
    eval_fn: EvalFn | None = None,
    target_metric: str = DEFAULT_TARGET,
    max_proposals: int = DEFAULT_MAX_PROPOSALS,
) -> None:
    """CLI entry (`triage improve`). Test seams are keyword-only."""
    proposals_dir = proposals_dir or report.parent / "proposals"
    rules_path = rules_path or default_rules_path()
    prompts_dir = prompts_dir or default_prompts_dir()
    if apply is not None:
        _apply(apply, proposals_dir, rules_path, prompts_dir)
        return

    try:
        eval_report = load_report(report)
        human = load_decisions(decisions) if decisions is not None else []
    except AnalysisError as exc:
        raise _fail(str(exc)) from exc
    summary = analyze(eval_report, human)

    settings = settings or Settings()
    key = settings.nvidia_api_key.get_secret_value().strip() if settings.nvidia_api_key else ""
    needs_llm = not mock and (proposer is None or eval_fn is None)
    if needs_llm and not key:
        raise _fail("NVIDIA_API_KEY is not set; set it or pass --mock")

    configure_logging("ERROR")
    if eval_fn is None:
        try:
            records = load_dataset(dataset)
        except DatasetError as exc:
            raise _fail(str(exc)) from exc
        eval_fn = make_eval_fn(records, settings, mock=mock)
    if proposer is None:
        proposer = MockProposer() if mock else LlmProposer(None, settings, get_tracer(settings))

    try:
        proposals = asyncio.run(
            generate_proposals(
                summary,
                proposer=proposer,
                eval_fn=eval_fn,
                rules_path=rules_path,
                prompts_dir=prompts_dir,
                prompt_version=settings.prompt_version,
                target_metric=target_metric,
                max_proposals=max_proposals,
                mock=mock,
            )
        )
    except (NimConfigError, RuleConfigError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    finally:
        if not mock:
            flush_tracer()

    proposals_dir.mkdir(parents=True, exist_ok=True)
    for p in proposals:
        path = proposals_dir / f"{p.id}.json"
        if path.is_file() and _was_applied(path):
            continue  # keep the record of an applied proposal
        path.write_text(p.model_dump_json(indent=2) + "\n", encoding="utf-8")
    typer.echo(format_run(summary, proposals, proposals_dir, target_metric))


def format_run(
    summary: FailureSummary,
    proposals: list[ProposalRecord],
    proposals_dir: Path,
    target_metric: str,
) -> str:
    lines = [
        f"improve: report {summary.report_run_id}  prompt={summary.prompt_version}  "
        f"failures {summary.n_failures}/{summary.n}  human decisions {summary.human_decisions}",
        "top failure clusters:",
    ]
    lines += [f"  {c.count:>3}  {c.key}  ({c.description})" for c in summary.clusters[:6]]
    if proposals:
        base = proposals[0].before
        lines += [
            "",
            f"baseline: {target_metric} {_fmt(base.get(target_metric))}  "
            f"{GUARD_METRIC} {_fmt(base.get(GUARD_METRIC))}",
            "",
            f"{'id':<16}{'kind':<13}{'status':<10}{target_metric:>20}{GUARD_METRIC:>16}  reason",
        ]
    for p in proposals:
        after = p.after or {}
        target = f"{_fmt(p.before.get(target_metric))}->{_fmt(after.get(target_metric))}"
        guard = f"{_fmt(p.before.get(GUARD_METRIC))}->{_fmt(after.get(GUARD_METRIC))}"
        lines.append(f"{p.id:<16}{p.kind:<13}{p.status:<10}{target:>20}{guard:>16}  {p.reason}")
    accepted = [p.id for p in proposals if p.status == "accepted"]
    lines += [
        "",
        f"proposals: {proposals_dir}  ({len(accepted)} accepted, "
        f"{len(proposals) - len(accepted)} rejected)",
        "no source files were changed. Review a proposal's diff, then: triage improve --apply <id>",
    ]
    return "\n".join(lines)


# --- Apply -------------------------------------------------------------------


def _load(path: Path) -> ProposalRecord:
    return ProposalRecord.model_validate_json(path.read_text(encoding="utf-8"))


def _was_applied(path: Path) -> bool:
    try:
        return _load(path).applied_at is not None
    except ValidationError:
        return False


def _apply(pid: str, proposals_dir: Path, rules_path: Path, prompts_dir: Path) -> None:
    path = proposals_dir / f"{pid}.json"
    if not _ID_RE.match(pid) or not path.is_file():
        raise _fail(f"proposal {pid!r} not found in {proposals_dir}")
    try:
        proposal = _load(path)
    except ValidationError as exc:
        raise _fail(f"{path}: invalid proposal file") from exc
    if proposal.status != "accepted":
        raise _fail(f"refusing to apply {pid}: it was rejected ({proposal.reason})")
    if proposal.applied_at is not None:
        raise _fail(f"proposal {pid} was already applied at {proposal.applied_at.isoformat()}")
    if proposal.new_content is None:
        raise _fail(f"proposal {pid} has no content to apply")

    if proposal.kind == "rule_change":
        current = rules_path.read_text(encoding="utf-8")
        if sha256_text(current) != proposal.base_sha256:
            raise _fail(
                f"{rules_path} changed since proposal {pid} was made; run triage improve again"
            )
        try:
            rules_engine_from_text(proposal.new_content)
        except RuleConfigError as exc:
            raise _fail(f"proposal {pid} no longer validates: {exc}") from exc
        rules_path.write_text(proposal.new_content, encoding="utf-8")
        written, note = rules_path, "rules take effect on the next pipeline start."
    elif proposal.kind == "prompt_edit" and proposal.prompt_version is not None:
        version = proposal.prompt_version
        target = prompts_dir / f"triage_{version}.md"
        try:
            validate_prompt(version, proposal.new_content, prompts_dir, current="")
        except PatchError as exc:
            raise _fail(f"refusing to apply {pid}: {exc}") from exc
        target.write_text(proposal.new_content, encoding="utf-8")
        written = target
        note = (
            f"the prompt is NOT active yet: prompts are selected by TRIAGE_PROMPT_VERSION "
            f"(Settings.prompt_version, default v1). Set TRIAGE_PROMPT_VERSION={version} "
            "to use it."
        )
    else:
        raise _fail(f"proposal {pid} has kind {proposal.kind!r}; nothing to apply")

    updated = proposal.model_copy(update={"applied_at": utcnow()})
    path.write_text(updated.model_dump_json(indent=2) + "\n", encoding="utf-8")
    typer.echo(f"applied {pid} ({proposal.kind}) -> {written}")
    typer.echo(proposal.diff.rstrip("\n"))
    typer.echo(note)
