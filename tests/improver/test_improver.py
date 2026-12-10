"""Improver tests. No network: fake proposers, fake eval functions, and the mock eval.

Every test that writes uses tmp copies of `rules.yaml` and the prompts directory;
the packaged files are hashed before and after to prove they were never touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import typer
from openai import AsyncOpenAI
from typer.testing import CliRunner

from triage_hitl.cli import app
from triage_hitl.evals.metrics import EvalMetrics, compute_metrics
from triage_hitl.evals.runner import EvalReport, build_eval_pipeline, load_dataset, run_eval
from triage_hitl.evals.swarm import build_judges
from triage_hitl.improver import commands
from triage_hitl.improver.analyze import analyze, format_summary
from triage_hitl.improver.propose import (
    Candidate,
    LlmProposer,
    MockProposer,
    PatchError,
    ProposalRecord,
    ProposeRequest,
    RulePatch,
    apply_rule_patch,
    decide,
    generate_proposals,
    parse_reply,
    rules_engine_from_text,
)
from triage_hitl.models import CustomerTier, EvalRecord, Settings, Severity
from triage_hitl.observability import LangfuseTracer, configure_logging

DATASET = Path("data/labeled.jsonl")
BASE_URL = "https://nim.test/v1"

configure_logging("ERROR")


# --- Fixtures ----------------------------------------------------------------


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"nim_base_url": BASE_URL, "nim_model": "test/model"}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def _record(
    rid: str, tier: str, subject: str, body: str, sev: str, cat: str, team: str
) -> EvalRecord:
    return EvalRecord(
        id=rid,
        customer_id="c",
        customer_tier=CustomerTier(tier),
        subject=subject,
        body=body,
        expected_severity=Severity(sev),
        expected_category=cat,  # type: ignore[arg-type]
        expected_team=team,
    )


RECORDS = [
    _record(
        "t1",
        "enterprise",
        "How do I export?",
        "How do I export a CSV of my reports?",
        "sev4",
        "how_to",
        "support",
    ),
    _record(
        "t2",
        "enterprise",
        "How to add users",
        "How do I add users to our workspace?",
        "sev4",
        "how_to",
        "support",
    ),
    _record(
        "t3",
        "pro",
        "Sales are down, how do I compare months?",
        "Our sales are down 20%. How do I build a monthly report?",
        "sev4",
        "how_to",
        "support",
    ),
    _record(
        "t4",
        "pro",
        "All API calls returning 500",
        "Every request to the API returns HTTP 500 for all of our integrations.",
        "sev1",
        "outage",
        "platform",
    ),
]


def _report(records: list[EvalRecord], judges: int = 0) -> EvalReport:
    pipeline = build_eval_pipeline(_settings(), mock=True)
    js = build_judges(judges, _settings(), mock=True) if judges else []
    return asyncio.run(run_eval(records, pipeline, mock=True, judges=js))


@pytest.fixture(scope="module")
def small_report() -> EvalReport:
    return _report(RECORDS)


@pytest.fixture
def sandbox(tmp_path: Path, small_report: EvalReport) -> Iterator[dict[str, Path]]:
    """tmp report, rules.yaml copy, prompts copy; asserts the packaged files are untouched."""
    real = _source_hashes()
    reports = tmp_path / "reports"
    reports.mkdir()
    report = reports / "latest.json"
    report.write_text(small_report.model_dump_json(), encoding="utf-8")
    rules = tmp_path / "rules.yaml"
    shutil.copy(commands.default_rules_path(), rules)
    prompts = tmp_path / "prompts"
    shutil.copytree(commands.default_prompts_dir(), prompts)
    yield {"report": report, "rules": rules, "prompts": prompts, "proposals": reports / "proposals"}
    assert _source_hashes() == real


def _hash_tree(*paths: Path) -> dict[str, str]:
    out = {}
    for root in paths:
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
        for f in files:
            out[str(f)] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


def _source_hashes() -> dict[str, str]:
    return _hash_tree(commands.default_rules_path(), commands.default_prompts_dir())


def _metrics(sev_acc: float, sev1: float) -> EvalMetrics:
    return compute_metrics([]).model_copy(
        update={"severity_accuracy": sev_acc, "sev1_recall": sev1}
    )


class FakeProposer:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.requests: list[ProposeRequest] = []

    async def propose(self, request: ProposeRequest) -> str:
        self.requests.append(request)
        return self.reply


def fake_eval(candidate: Candidate) -> Any:
    """Baseline 0.70 / 0.90. No enterprise floor: better. Free-tier cap: SEV1 recall drops.
    A prompt candidate: better."""

    async def run() -> EvalMetrics:
        text = candidate.rules_text
        if candidate.prompt is not None:
            return _metrics(0.74, 0.90)
        if "free-tier-cap" in text:
            return _metrics(0.80, 0.80)
        if "severity_floor: sev3" not in text:
            return _metrics(0.78, 0.90)
        return _metrics(0.70, 0.90)

    return run()


ENTERPRISE_PATCH = {
    "kind": "rule_change",
    "rationale": "Enterprise floor inflates sev4 questions.",
    "addresses": ["rule:enterprise-tier"],
    "rule_patch": {
        "op": "modify",
        "rule_id": "enterprise-tier",
        "rule": {
            "id": "enterprise-tier",
            "stage": "pre",
            "description": "Tag enterprise tickets.",
            "when": {"customer_tier": "enterprise"},
            "then": {"tag": "enterprise"},
        },
    },
}
FREE_CAP_PATCH = {
    "kind": "rule_change",
    "rationale": "Free tier never pages.",
    "rule_patch": {
        "op": "add",
        "rule_id": "free-tier-cap",
        "rule": {
            "id": "free-tier-cap",
            "stage": "pre",
            "description": "Cap free tier.",
            "when": {"customer_tier": "free"},
            "then": {"severity_cap": "sev2"},
        },
    },
}


def _reply(*items: dict[str, Any]) -> str:
    return json.dumps({"proposals": list(items)})


def _improve(sb: dict[str, Path], proposer: Any = None, **kwargs: Any) -> None:
    commands.improve(
        sb["report"],
        None,
        kwargs.pop("mock", False),
        None,
        rules_path=sb["rules"],
        prompts_dir=sb["prompts"],
        settings=_settings(),
        proposer=proposer,
        **kwargs,
    )


def _proposals(sb: dict[str, Path]) -> dict[str, ProposalRecord]:
    return {
        p.stem: ProposalRecord.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(sb["proposals"].glob("*.json"))
    }


def _apply(sb: dict[str, Path], pid: str) -> None:
    commands.improve(sb["report"], pid, rules_path=sb["rules"], prompts_dir=sb["prompts"])


# --- Analysis ----------------------------------------------------------------


def test_clusters_name_the_rules_and_severity_pairs(small_report: EvalReport) -> None:
    summary = analyze(small_report, max_examples=1)

    by_key = {c.key: c for c in summary.clusters}
    assert by_key["rule:enterprise-tier"].ticket_ids == ["t1", "t2"]
    assert by_key["rule:enterprise-tier"].kind == "rule_override"
    assert len(by_key["rule:enterprise-tier"].examples) == 1  # capped
    assert by_key["severity:sev4->sev3"].count == 2
    assert by_key["rule:outage-keywords"].ticket_ids == ["t3"]
    assert "t4" not in {t for c in summary.clusters for t in c.ticket_ids}  # correct ticket
    counts = [c.count for c in summary.clusters]
    assert counts == sorted(counts, reverse=True)
    # deterministic
    assert analyze(small_report, max_examples=1) == summary
    assert format_summary(summary) == format_summary(analyze(small_report, max_examples=1))
    assert "rule:enterprise-tier" in format_summary(summary)


def test_clusters_include_judge_disagreements_and_human_corrections() -> None:
    report = _report(load_dataset(DATASET)[:40], judges=3)
    assert report.swarm is not None and report.swarm.judge_disagreements
    row = report.tickets[0]
    other = next(s for s in Severity if s != row.got_severity)
    decision = _record(
        row.id,
        row.customer_tier.value,
        row.subject,
        "b",
        other.value,
        row.expected_category.value,
        row.expected_team,
    )

    summary = analyze(report, [decision])

    judged = {t for c in summary.clusters if c.kind == "judge_disagreement" for t in c.ticket_ids}
    assert judged == {d.ticket_id for d in report.swarm.judge_disagreements}
    human = [c for c in summary.clusters if c.kind == "human_correction"]
    assert [c.key for c in human] == [f"human:{row.got_severity.value}->{other.value}"]
    assert summary.human_decisions == 1


# --- Rule patches ------------------------------------------------------------


RULES = commands.default_rules_path().read_text(encoding="utf-8")


def test_rule_patch_modify_keeps_comments_and_validates() -> None:
    new = apply_rule_patch(RULES, RulePatch.model_validate(ENTERPRISE_PATCH["rule_patch"]))

    assert "# --- post" in new and "severity_floor: sev3" not in new
    engine = rules_engine_from_text(new)
    tier = next(r for r in engine.rules if r.id == "enterprise-tier")
    assert tier.then.severity_floor is None and tier.then.tag == "enterprise"
    assert [r.id for r in engine.rules] == [r.id for r in rules_engine_from_text(RULES).rules]


def test_rule_patch_add_and_remove() -> None:
    added = apply_rule_patch(RULES, RulePatch.model_validate(FREE_CAP_PATCH["rule_patch"]))
    assert rules_engine_from_text(added).rules[-1].id == "free-tier-cap"

    removed = apply_rule_patch(RULES, RulePatch(op="remove", rule_id="noise-patterns"))
    ids = [r.id for r in rules_engine_from_text(removed).rules]
    assert "noise-patterns" not in ids and len(ids) == len(rules_engine_from_text(RULES).rules) - 1


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"op": "remove", "rule_id": "nope"}, "does not exist"),
        ({"op": "add", "rule_id": "noise-patterns", "rule": {}}, "invalid rule"),
        ({"op": "modify", "rule_id": "noise-patterns"}, "needs a 'rule'"),
        (
            {
                "op": "add",
                "rule_id": "bad",
                "rule": {
                    "stage": "pre",
                    "description": "pre rules cannot see AI severity",
                    "when": {"severity": "sev1"},
                    "then": {"tag": "x"},
                },
            },
            "invalid rule",
        ),
    ],
)
def test_invalid_rule_patches_raise(patch: dict[str, Any], message: str) -> None:
    with pytest.raises(PatchError, match=message):
        apply_rule_patch(RULES, RulePatch.model_validate(patch))


# --- Parsing and decisions ---------------------------------------------------


def test_parse_reply_never_raises() -> None:
    assert len(parse_reply("not json at all")) == 1
    items = parse_reply(
        "```json\n"
        + _reply(ENTERPRISE_PATCH, {"kind": "rule_change", "rationale": "x"}, {"kind": "?"})
        + "\n```"
    )
    assert type(items[0]).__name__ == "_RuleItem"
    assert [type(i).__name__ for i in items[1:]] == ["_Invalid", "_Invalid"]


def test_decide() -> None:
    before = {"severity_accuracy": 0.7, "sev1_recall": 0.9}
    assert decide(before, {"severity_accuracy": 0.8, "sev1_recall": 0.9})[0] == "accepted"
    status, reason = decide(before, {"severity_accuracy": 0.9, "sev1_recall": 0.85})
    assert status == "rejected" and "lowers sev1_recall" in reason
    assert decide(before, {"severity_accuracy": 0.7, "sev1_recall": 0.95})[0] == "rejected"


# --- Accept / reject / invalid -----------------------------------------------


def test_accept_path_records_diff_and_metrics(sandbox: dict[str, Path]) -> None:
    proposer = FakeProposer(_reply(ENTERPRISE_PATCH))
    _improve(sandbox, proposer, eval_fn=fake_eval)

    (p,) = _proposals(sandbox).values()
    assert p.status == "accepted" and p.kind == "rule_change"
    assert p.before["severity_accuracy"] == 0.70 and p.after is not None
    assert p.after["severity_accuracy"] == 0.78
    assert "-      severity_floor: sev3" in p.diff
    assert p.target == str(sandbox["rules"])
    assert p.rationale == ENTERPRISE_PATCH["rationale"]
    assert proposer.requests[0].summary.clusters  # the summary went to the proposer


def test_reject_path_when_sev1_recall_drops(sandbox: dict[str, Path]) -> None:
    _improve(sandbox, FakeProposer(_reply(FREE_CAP_PATCH)), eval_fn=fake_eval)

    (p,) = _proposals(sandbox).values()
    assert p.status == "rejected"
    assert "lowers sev1_recall 0.900 -> 0.800" in p.reason
    assert p.after is not None and p.after["severity_accuracy"] == 0.80  # target rose anyway


def test_invalid_llm_output_is_recorded_not_raised(sandbox: dict[str, Path]) -> None:
    bad_prompt = {
        "kind": "prompt_edit",
        "rationale": "no user marker",
        "prompt_version": "v2",
        "prompt_content": "just a system prompt",
    }
    _improve(sandbox, FakeProposer("Sure! Here are ideas: {oops"), eval_fn=fake_eval)
    (p,) = _proposals(sandbox).values()
    assert p.kind == "invalid" and p.status == "rejected" and "not JSON" in p.reason

    shutil.rmtree(sandbox["proposals"])
    _improve(sandbox, FakeProposer(_reply(bad_prompt)), eval_fn=fake_eval)
    (p,) = _proposals(sandbox).values()
    assert p.kind == "prompt_edit" and p.status == "rejected"
    assert "invalid proposal" in p.reason and p.after is None


async def test_generate_proposals_writes_nothing(sandbox: dict[str, Path]) -> None:
    before = _hash_tree(sandbox["rules"], sandbox["prompts"])
    records = await generate_proposals(
        analyze(EvalReport.model_validate_json(sandbox["report"].read_text())),
        proposer=FakeProposer(_reply(ENTERPRISE_PATCH, FREE_CAP_PATCH)),
        eval_fn=fake_eval,
        rules_path=sandbox["rules"],
        prompts_dir=sandbox["prompts"],
        prompt_version="v1",
    )
    assert [r.status for r in records] == ["accepted", "rejected"]
    assert _hash_tree(sandbox["rules"], sandbox["prompts"]) == before
    assert not sandbox["proposals"].exists()


# --- Mock end to end (real mock eval, mock proposer) -------------------------


def test_mock_run_changes_no_source_file(
    sandbox: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    before = _hash_tree(sandbox["rules"], sandbox["prompts"])
    _improve(sandbox, mock=True, dataset=DATASET)

    assert _hash_tree(sandbox["rules"], sandbox["prompts"]) == before
    props = _proposals(sandbox)
    statuses = {p.id: p.status for p in props.values()}
    assert "accepted" in statuses.values()
    assert any("lowers sev1_recall" in p.reason for p in props.values())
    prompt = next(p for p in props.values() if p.kind == "prompt_edit")
    assert prompt.status == "rejected" and "ignores the prompt" in prompt.reason
    out = capsys.readouterr().out
    assert "no source files were changed" in out


# --- Apply -------------------------------------------------------------------


def test_apply_writes_rule_patch_to_the_rules_file(
    sandbox: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _improve(sandbox, FakeProposer(_reply(ENTERPRISE_PATCH)), eval_fn=fake_eval)
    (pid,) = _proposals(sandbox)

    _apply(sandbox, pid)

    new = sandbox["rules"].read_text(encoding="utf-8")
    assert new == _proposals(sandbox)[pid].new_content
    assert "severity_floor: sev3" not in new
    assert _proposals(sandbox)[pid].applied_at is not None
    assert f"applied {pid}" in capsys.readouterr().out
    with pytest.raises(typer.Exit):
        _apply(sandbox, pid)  # already applied


def test_apply_prompt_adds_a_version_without_activating_it(
    sandbox: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    v1 = (sandbox["prompts"] / "triage_v1.md").read_text(encoding="utf-8")
    system, marker, user = v1.partition("<!-- user -->")
    content = f"{system}\nTier alone never raises severity.\n\n{marker}{user}"
    item = {
        "kind": "prompt_edit",
        "rationale": "r",
        "prompt_version": "v2",
        "prompt_content": content,
    }
    _improve(sandbox, FakeProposer(_reply(item)), eval_fn=fake_eval)
    (pid,) = _proposals(sandbox)
    assert pid.startswith("prompt-") and _proposals(sandbox)[pid].status == "accepted"
    assert not (sandbox["prompts"] / "triage_v2.md").exists()

    _apply(sandbox, pid)

    assert (sandbox["prompts"] / "triage_v2.md").read_text(encoding="utf-8") == content
    assert (sandbox["prompts"] / "triage_v1.md").read_text(encoding="utf-8") == v1
    assert "TRIAGE_PROMPT_VERSION=v2" in capsys.readouterr().out


def test_apply_refuses_rejected_unknown_and_stale(sandbox: dict[str, Path]) -> None:
    _improve(sandbox, FakeProposer(_reply(ENTERPRISE_PATCH, FREE_CAP_PATCH)), eval_fn=fake_eval)
    props = _proposals(sandbox)
    rejected = next(p.id for p in props.values() if p.status == "rejected")
    accepted = next(p.id for p in props.values() if p.status == "accepted")
    before = _hash_tree(sandbox["rules"], sandbox["prompts"])

    for pid in (rejected, "rule-deadbeef", "../../etc"):
        with pytest.raises(typer.Exit) as exc:
            _apply(sandbox, pid)
        assert exc.value.exit_code == 1
    assert _hash_tree(sandbox["rules"], sandbox["prompts"]) == before

    sandbox["rules"].write_text(RULES + "\n# edited by hand\n", encoding="utf-8")
    with pytest.raises(typer.Exit):
        _apply(sandbox, accepted)  # rules.yaml changed since the proposal
    assert sandbox["rules"].read_text(encoding="utf-8").endswith("# edited by hand\n")


# --- LLM proposer ------------------------------------------------------------


class _FakeObs:
    def __init__(self, kind: str, kwargs: dict[str, Any]) -> None:
        self.kind, self.kwargs = kind, kwargs
        self.children: list[_FakeObs] = []
        self.updates: list[dict[str, Any]] = []
        self.id = kind

    def generation(self, **kwargs: Any) -> _FakeObs:
        child = _FakeObs("generation", kwargs)
        self.children.append(child)
        return child

    def update(self, **kwargs: Any) -> _FakeObs:
        self.updates.append(kwargs)
        return self

    def end(self, **kwargs: Any) -> _FakeObs:
        return self


class _FakeLangfuse:
    def __init__(self) -> None:
        self.traces: list[_FakeObs] = []

    def trace(self, **kwargs: Any) -> _FakeObs:
        self.traces.append(_FakeObs("trace", kwargs))
        return self.traces[-1]

    def flush(self) -> None:
        return None


async def test_llm_proposer_uses_json_mode_temperature_0_and_traces(
    small_report: EvalReport,
) -> None:
    sent: list[dict[str, Any]] = []
    reply = _reply(ENTERPRISE_PATCH)

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 1,
                "model": "test/model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": reply},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    client = AsyncOpenAI(
        api_key="test-key",
        base_url=BASE_URL,
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    lf = _FakeLangfuse()
    proposer = LlmProposer(client, _settings(), LangfuseTracer(lf))
    request = ProposeRequest(analyze(small_report), RULES, "sys\n<!-- user -->\n$body", "v1")

    text = await proposer.propose(request)

    assert text == reply
    body = sent[0]
    assert body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert "rule:enterprise-tier" in body["messages"][1]["content"]
    assert "enterprise-tier" in body["messages"][1]["content"]  # current rules included
    (trace,) = lf.traces
    assert trace.kwargs["name"] == "improver.propose"
    (gen,) = trace.children
    assert gen.kwargs["model"] == "test/model"
    assert gen.updates[0]["usage"] == {"input": 10, "output": 5, "total": 15}


async def test_mock_proposer_is_deterministic(small_report: EvalReport) -> None:
    prompt = (commands.default_prompts_dir() / "triage_v1.md").read_text(encoding="utf-8")
    request = ProposeRequest(analyze(small_report), RULES, prompt, "v1")
    first = await MockProposer().propose(request)
    assert first == await MockProposer().propose(request)
    kinds = [type(i).__name__ for i in parse_reply(first)]
    assert "_Invalid" not in kinds and "_PromptItem" in kinds


# --- CLI ---------------------------------------------------------------------


def test_cli_mock_run_writes_proposals_only(sandbox: dict[str, Path]) -> None:
    result = CliRunner().invoke(app, ["improve", "--report", str(sandbox["report"]), "--mock"])

    assert result.exit_code == 0, result.output
    assert "accepted" in result.output and "rejected" in result.output
    assert list(sandbox["proposals"].glob("rule-*.json"))
    # the sandbox fixture asserts the packaged rules.yaml and prompts are unchanged


def test_cli_without_key_and_without_mock_exits_1(
    sandbox: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "")
    with pytest.raises(typer.Exit):
        commands.improve(
            sandbox["report"],
            None,
            rules_path=sandbox["rules"],
            prompts_dir=sandbox["prompts"],
            settings=_settings(),
        )
    assert not sandbox["proposals"].exists()
