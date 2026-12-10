"""Eval runner, mock classifier and `triage eval` command. No network, no main db."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import typer

from triage_hitl.agent.triage import INVALID_OUTPUT, TEAMS, TriageContext
from triage_hitl.evals import commands
from triage_hitl.evals.mock import MockClassifier
from triage_hitl.evals.runner import (
    DatasetError,
    EvalReport,
    build_eval_pipeline,
    load_dataset,
    run_eval,
    write_report,
)
from triage_hitl.models import (
    Category,
    CustomerTier,
    EvalRecord,
    Settings,
    Severity,
    Ticket,
    TriageResult,
)
from triage_hitl.observability import NoopTracer, TraceHandle
from triage_hitl.pipeline import TriagePipeline, build_pipeline

DATASET = Path(__file__).resolve().parents[2] / "data" / "labeled.jsonl"

REPORT_KEYS = {
    "run_id",
    "started_at",
    "finished_at",
    "duration_s",
    "dataset",
    "model",
    "prompt_version",
    "mock",
    "concurrency",
    "metrics",
    "tickets",
    "failures",
}


def record(
    idx: int,
    expected: Severity,
    *,
    category: Category = Category.BUG,
    team: str = "platform",
    tier: CustomerTier = CustomerTier.PRO,
    notes: str | None = None,
) -> EvalRecord:
    return EvalRecord(
        id=f"eval_{idx:03d}",
        customer_id="cust_test",
        customer_tier=tier,
        subject=f"ticket {idx}",
        body="Something about the product.",
        expected_severity=expected,
        expected_category=category,
        expected_team=team,
        notes=notes,
        source="synthetic",
    )


class ScriptedClassifier:
    """Answers per ticket id; tracks how many calls run at once."""

    def __init__(self, answers: dict[str, dict[str, object]], delay_s: float = 0.0) -> None:
        self.answers = answers
        self.delay_s = delay_s
        self.active = 0
        self.max_active = 0

    async def classify(
        self,
        ticket: Ticket,
        context: TriageContext | None = None,
        trace: TraceHandle | None = None,
    ) -> TriageResult:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay_s)
        finally:
            self.active -= 1
        fields: dict[str, object] = {
            "severity": Severity.SEV3,
            "category": Category.BUG,
            "team": "platform",
            "confidence": 0.95,
        }
        fields.update(self.answers.get(ticket.id, {}))
        return TriageResult.model_validate(
            {"ticket_id": ticket.id, "summary": "s", "rationale": "r", **fields}
        )


def scripted_pipeline(classifier: ScriptedClassifier) -> TriagePipeline:
    return build_pipeline(Settings(), agent=classifier, tracer=NoopTracer(), persist=False)


# --- Dataset loading ---------------------------------------------------------


def test_load_dataset_rejects_bad_lines(tmp_path: Path) -> None:
    good = record(1, Severity.SEV3).model_dump_json()
    path = tmp_path / "bad.jsonl"
    path.write_text(good + "\n" + '{"id": "eval_002"}\n', encoding="utf-8")
    with pytest.raises(DatasetError, match="line 2"):
        load_dataset(path)

    path.write_text("not json\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="line 1"):
        load_dataset(path)


def test_load_dataset_rejects_duplicates_empty_and_missing(tmp_path: Path) -> None:
    line = record(1, Severity.SEV3).model_dump_json()
    path = tmp_path / "dup.jsonl"
    path.write_text(f"{line}\n{line}\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="duplicate"):
        load_dataset(path)

    path.write_text("\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="no records"):
        load_dataset(path)

    with pytest.raises(DatasetError, match="not found"):
        load_dataset(tmp_path / "missing.jsonl")


# --- Runner ------------------------------------------------------------------


async def test_run_eval_rows_metrics_and_order() -> None:
    records = [record(i, Severity.SEV3) for i in range(1, 6)]
    classifier = ScriptedClassifier({}, delay_s=0.01)
    report = await run_eval(records, scripted_pipeline(classifier), concurrency=2)

    assert isinstance(report, EvalReport)
    assert [t.id for t in report.tickets] == [r.id for r in records]
    assert classifier.max_active <= 2
    assert report.metrics.n == 5
    assert report.metrics.severity_accuracy == 1.0
    assert report.failures == []
    assert report.concurrency == 2
    assert report.dataset.records == 5
    assert len(report.dataset.sha256) == 64
    row = report.tickets[0]
    assert row.severity_correct and row.category_correct and row.team_correct
    assert row.expected_severity is Severity.SEV3 and row.got_severity is Severity.SEV3
    assert row.hard is False


async def test_failures_list_kinds() -> None:
    records = [
        record(1, Severity.SEV1, category=Category.OUTAGE),  # missed SEV1 (got SEV3)
        record(2, Severity.SEV3),  # false page: got SEV2 at high confidence
        record(3, Severity.SEV2),  # invalid output fail-safe
        record(4, Severity.SEV3, category=Category.BILLING, team="payments"),  # wrong cat/team
        record(5, Severity.SEV3, notes="hard: sarcasm; test"),  # correct
    ]
    classifier = ScriptedClassifier(
        {
            "eval_001": {"category": Category.OUTAGE},
            "eval_002": {"severity": Severity.SEV2},
            "eval_003": {
                "severity": Severity.SEV2,
                "category": Category.OTHER,
                "team": "support",
                "confidence": 0.0,
                "needs_human": True,
                "needs_human_reason": INVALID_OUTPUT,
            },
        }
    )
    report = await run_eval(records, scripted_pipeline(classifier))
    by_id = {f.ticket_id: f for f in report.failures}

    assert set(by_id) == {"eval_001", "eval_002", "eval_003", "eval_004"}
    assert by_id["eval_001"].kinds == ["wrong_severity", "missed_sev1"]
    assert by_id["eval_002"].kinds == ["wrong_severity", "false_page"]
    assert by_id["eval_002"].paged is True
    assert "invalid_output" in by_id["eval_003"].kinds
    assert "wrong_severity" not in by_id["eval_003"].kinds  # fail-safe SEV2 == label
    assert by_id["eval_004"].kinds == ["wrong_category", "wrong_team"]
    assert by_id["eval_001"].body == records[0].body
    assert by_id["eval_001"].expected_severity is Severity.SEV1
    assert by_id["eval_001"].got_severity is Severity.SEV3

    assert report.metrics.invalid_output_rate == pytest.approx(0.2)
    assert report.metrics.paged == 1
    assert report.tickets[4].hard is True
    assert report.tickets[2].needs_human_reason == INVALID_OUTPUT


async def test_mock_pipeline_never_touches_store(tmp_path: Path) -> None:
    settings = Settings(db_path=tmp_path / "should_not_exist.db")
    pipeline = build_eval_pipeline(settings, mock=True)
    assert pipeline.engine is None
    report = await run_eval([record(1, Severity.SEV4)], pipeline, mock=True)
    assert report.mock is True
    assert report.model == "mock"
    assert not (tmp_path / "should_not_exist.db").exists()


def test_write_report(tmp_path: Path) -> None:
    report = asyncio.run(
        run_eval(
            [record(1, Severity.SEV3)],
            build_eval_pipeline(Settings(), mock=True),
            mock=True,
        )
    )
    path = write_report(report, tmp_path / "reports")
    latest = tmp_path / "reports" / "latest.json"
    assert path.name.startswith("eval-") and path.suffix == ".json"
    assert path.read_text(encoding="utf-8") == latest.read_text(encoding="utf-8")
    assert set(json.loads(path.read_text(encoding="utf-8"))) == REPORT_KEYS
    # a second run in the same second gets its own file
    again = write_report(report.model_copy(update={"run_id": "other"}), tmp_path / "reports")
    assert again != path


# --- Mock classifier ---------------------------------------------------------


async def test_mock_classifier_is_deterministic_and_valid() -> None:
    mock = MockClassifier()
    records = load_dataset(DATASET)
    first = [await mock.classify(r.to_ticket()) for r in records]
    second = [await mock.classify(r.to_ticket()) for r in records]
    assert first == second
    assert all(r.team in TEAMS for r in first)
    assert len({r.severity for r in first}) == 4  # uses every severity


async def test_mock_full_dataset_metrics_are_non_trivial() -> None:
    records = load_dataset(DATASET)
    report = await run_eval(
        records, build_eval_pipeline(Settings(), mock=True), concurrency=8, mock=True
    )
    m = report.metrics
    assert m.n == len(records)
    assert m.severity_accuracy is not None and 0.5 < m.severity_accuracy < 1.0
    assert m.category_accuracy is not None and 0.4 < m.category_accuracy < 1.0
    assert report.failures
    assert m.invalid_output_rate == 0.0


# --- Command -----------------------------------------------------------------


def _small_dataset(path: Path) -> Path:
    records = [
        record(1, Severity.SEV4, category=Category.HOW_TO, team="support"),
        record(2, Severity.SEV3),
    ]
    path.write_text("".join(r.model_dump_json() + "\n" for r in records), encoding="utf-8")
    return path


def test_eval_command_mock_writes_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    dataset = _small_dataset(tmp_path / "labeled.jsonl")
    commands.eval(dataset=dataset, swarm=0, mock=True)

    reports = sorted((tmp_path / "reports").glob("eval-*.json"))
    assert len(reports) == 1
    data = json.loads((tmp_path / "reports" / "latest.json").read_text(encoding="utf-8"))
    assert set(data) == REPORT_KEYS
    assert data["mock"] is True
    assert data["dataset"]["path"] == str(dataset)
    out = capsys.readouterr().out
    assert "severity_accuracy" in out
    assert "sev1_recall" in out
    assert "latest.json" in out


def test_eval_command_swarm_adds_swarm_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    commands.eval(dataset=_small_dataset(tmp_path / "l.jsonl"), swarm=3, mock=True)
    assert "swarm: 3 judges" in capsys.readouterr().out
    data = json.loads((tmp_path / "reports" / "latest.json").read_text(encoding="utf-8"))
    assert set(data) == REPORT_KEYS | {"swarm"}


def test_eval_command_bad_dataset_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{}\n", encoding="utf-8")
    with pytest.raises(typer.Exit) as exc:
        commands.eval(dataset=bad, swarm=0, mock=True)
    assert exc.value.exit_code != 0
    assert not (tmp_path / "reports").exists()


def test_eval_command_without_key_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    with pytest.raises(typer.Exit) as exc:
        commands.eval(dataset=_small_dataset(tmp_path / "l.jsonl"), swarm=0, mock=False)
    assert exc.value.exit_code != 0
