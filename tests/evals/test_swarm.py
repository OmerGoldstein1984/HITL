"""Swarm judges and agreement statistics. No network: judges are fakes or mocks."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI

from triage_hitl.evals import commands
from triage_hitl.evals.agreement import (
    cohen_kappa,
    fleiss_kappa,
    item_agreement,
    majority_vote,
    mean_pairwise,
    pairs_without_none,
    percent_agreement,
    weighted_kappa,
)
from triage_hitl.evals.runner import build_eval_pipeline, load_dataset, run_eval
from triage_hitl.evals.swarm import (
    PERSONAS,
    JudgeItem,
    JudgeResult,
    JudgeSpec,
    JudgeVerdict,
    LlmJudge,
    MockJudge,
    build_judges,
    judge_specs,
    parse_verdict,
    render_judge_messages,
    run_swarm,
)
from triage_hitl.models import Category, CustomerTier, Settings, Severity, Ticket, TriageResult
from triage_hitl.observability import LangfuseTracer

DATASET = Path(__file__).resolve().parents[2] / "data" / "labeled.jsonl"
BASE_URL = "https://nim.test/v1"
S1, S2, S3, S4 = Severity.SEV1, Severity.SEV2, Severity.SEV3, Severity.SEV4
SEVS = (S1, S2, S3, S4)


# --- Cohen's kappa -----------------------------------------------------------


def _table(yy: int, yn: int, ny: int, nn: int) -> tuple[list[str], list[str]]:
    """Two raters from a 2x2 table: rows rater A (yes/no), columns rater B."""
    a = ["yes"] * (yy + yn) + ["no"] * (ny + nn)
    b = ["yes"] * yy + ["no"] * yn + ["yes"] * ny + ["no"] * nn
    return a, b


def test_cohen_kappa_textbook_examples() -> None:
    # Wikipedia "Cohen's kappa", worked example: 50 grant proposals, kappa = 0.4.
    a, b = _table(20, 5, 10, 15)
    assert percent_agreement(a, b) == pytest.approx(0.7)
    assert cohen_kappa(a, b) == pytest.approx(0.4)
    # Same article, second table: p_o = 0.60, p_e = 0.54, kappa = 0.1304.
    a, b = _table(45, 15, 25, 15)
    assert cohen_kappa(a, b) == pytest.approx(0.06 / 0.46)


def test_cohen_kappa_edge_cases() -> None:
    assert cohen_kappa([S1, S2, S3, S4], [S1, S2, S3, S4]) == 1.0
    assert cohen_kappa([S3] * 5, [S3] * 5) == 1.0  # one class only: no division by zero
    assert cohen_kappa([S3] * 4, [S3, S2, S3, S2]) == pytest.approx(0.0)
    assert cohen_kappa([S1, S2], [S2, S1]) == pytest.approx(-1.0)
    assert cohen_kappa([], []) is None
    assert percent_agreement([], []) is None
    with pytest.raises(ValueError, match="length"):
        cohen_kappa([S1], [S1, S2])


def test_weighted_kappa() -> None:
    assert weighted_kappa([S1, S2, S3, S4], [S1, S2, S3, S4], SEVS) == 1.0
    assert weighted_kappa([S2] * 3, [S2] * 3, SEVS) == 1.0
    assert weighted_kappa([], [], SEVS) is None
    # With two categories every weighting equals the unweighted kappa.
    a, b = _table(20, 5, 10, 15)
    assert weighted_kappa(a, b, ["yes", "no"]) == pytest.approx(0.4)
    assert weighted_kappa(a, b, ["yes", "no"], "linear") == pytest.approx(0.4)
    # Complete reversal of 3 ordered classes, by hand: quadratic -1.0, linear -0.5.
    assert weighted_kappa([1, 2, 3], [3, 2, 1], [1, 2, 3]) == pytest.approx(-1.0)
    assert weighted_kappa([1, 2, 3], [3, 2, 1], [1, 2, 3], "linear") == pytest.approx(-0.5)
    # Near misses cost less than far misses; unweighted kappa cannot tell them apart.
    gold = [S1, S2, S3, S4] * 3
    near = [S2, S1, S4, S3] * 3
    far = [S4, S3, S2, S1] * 3
    assert cohen_kappa(gold, near) == pytest.approx(cohen_kappa(gold, far))
    near_k, far_k = weighted_kappa(gold, near, SEVS), weighted_kappa(gold, far, SEVS)
    assert near_k is not None and far_k is not None
    assert near_k > far_k
    with pytest.raises(ValueError, match="not in categories"):
        weighted_kappa(["x"], ["y"], ["x"])


def test_majority_fleiss_and_pairwise() -> None:
    assert majority_vote([S1, S1, S2]) is S1
    assert majority_vote([S1, S2, None]) is None  # tie
    assert majority_vote([None, S3, None]) is S3
    assert majority_vote([]) is None
    assert item_agreement([S1, S1, S2]) == pytest.approx(1 / 3)
    assert item_agreement([S1, None]) is None
    assert fleiss_kappa([[S1, S1, S1], [S2, S2, S2]]) == pytest.approx(1.0)
    assert fleiss_kappa([[S1, S1, S1], [S1, S1]]) == 1.0  # one class only
    assert fleiss_kappa([[S1], [None, S2]]) is None
    # Two raters: Fleiss' kappa (Scott's pi) on a symmetric table equals Cohen's.
    a, b = _table(20, 5, 5, 20)
    assert fleiss_kappa([list(p) for p in zip(a, b, strict=True)]) == pytest.approx(
        cohen_kappa(a, b)
    )
    assert pairs_without_none([S1, None, S2], [S1, S2, None]) == ([S1], [S1])
    raters: list[list[Severity | None]] = [[S1, S2, S3], [S1, S2, S3], [S1, S2, None]]
    assert mean_pairwise(raters) == pytest.approx(1.0)
    assert mean_pairwise(raters, "agreement") == pytest.approx(1.0)
    assert mean_pairwise([[S1]]) is None


# --- Judges ------------------------------------------------------------------


def make_item(idx: int, system: Severity, body: str = "Something broke.") -> JudgeItem:
    ticket = Ticket(
        id=f"t{idx}",
        customer_id="c1",
        customer_tier=CustomerTier.PRO,
        subject=f"ticket {idx}",
        body=body,
    )
    result = TriageResult(
        ticket_id=ticket.id,
        severity=system,
        category=Category.BUG,
        team="platform",
        summary="s",
        confidence=0.8,
        rationale="r",
    )
    return JudgeItem(ticket=ticket, system=result)


class ScriptedJudge:
    """Answers a fixed severity per ticket; counts calls in flight across all instances."""

    in_flight = 0
    max_in_flight = 0

    def __init__(self, name: str, answers: dict[str, Severity | str], delay_s: float = 0.0) -> None:
        self._spec = JudgeSpec(name=name, persona="skeptic", model="fake", temperature=0.0)
        self.answers = answers
        self.delay_s = delay_s

    @property
    def spec(self) -> JudgeSpec:
        return self._spec

    async def grade(self, item: JudgeItem) -> JudgeResult:
        cls = type(self)
        cls.in_flight += 1
        cls.max_in_flight = max(cls.max_in_flight, cls.in_flight)
        try:
            await asyncio.sleep(self.delay_s)
        finally:
            cls.in_flight -= 1
        answer = self.answers.get(item.ticket.id, item.system.severity)
        if answer == "boom":
            raise RuntimeError("judge crashed")
        severity = Severity(answer)
        verdict = JudgeVerdict(
            severity=severity,
            agrees_with_system=severity == item.system.severity,
            score=5 if severity == item.system.severity else 2,
            reason="scripted",
        )
        return JudgeResult(ticket_id=item.ticket.id, judge=self._spec.name, verdict=verdict)


@pytest.fixture(autouse=True)
def _reset_counters() -> None:
    ScriptedJudge.in_flight = 0
    ScriptedJudge.max_in_flight = 0


def test_judge_specs_vary_persona_and_temperature() -> None:
    specs = judge_specs(3, "m")
    assert [s.persona for s in specs] == list(PERSONAS)
    assert len({s.temperature for s in specs}) == 3
    six = judge_specs(6, "m")
    assert len({(s.persona, s.temperature) for s in six}) == 6
    assert len({s.name for s in six}) == 6
    with pytest.raises(ValueError):
        judge_specs(0, "m")


async def test_swarm_respects_concurrency_limit() -> None:
    items = [make_item(i, S3) for i in range(8)]
    labels = {i.ticket.id: S3 for i in items}
    judges = [ScriptedJudge(f"j{n}", {}, delay_s=0.01) for n in range(3)]

    report = await run_swarm(items, labels, judges, concurrency=3)

    assert ScriptedJudge.max_in_flight == 3  # reached, never exceeded
    assert report.calls == 24
    assert report.invalid_calls == 0
    assert report.n_judges == 3
    assert [t.ticket_id for t in report.tickets] == [f"t{i}" for i in range(8)]
    assert report.system_kappa_vs_labels == 1.0
    assert report.majority_kappa_vs_labels == 1.0
    assert report.judge_disagreements == []


async def test_swarm_kappas_and_disagreements() -> None:
    items = [make_item(0, S1), make_item(1, S3), make_item(2, S4), make_item(3, S2)]
    labels = {"t0": S1, "t1": S2, "t2": S4, "t3": S2}
    judges = [
        ScriptedJudge("a", {"t0": S1, "t1": S2, "t2": S4, "t3": S2}),
        ScriptedJudge("b", {"t0": S2, "t1": S2, "t2": S4, "t3": S2}),
        ScriptedJudge("c", {"t0": S1, "t1": S2, "t2": S4, "t3": S1}),
    ]

    report = await run_swarm(items, labels, judges, concurrency=2)

    gold = [S1, S2, S4, S2]
    assert report.system_kappa_vs_labels == pytest.approx(
        round(cohen_kappa([S1, S3, S4, S2], gold) or 0, 4)
    )
    assert report.per_judge[0].kappa_vs_labels == 1.0
    assert report.per_judge[0].accuracy_vs_labels == 1.0
    assert report.majority_accuracy_vs_labels == 1.0
    assert report.no_majority_tickets == 0
    by_id = {d.ticket_id: d for d in report.judge_disagreements}
    assert set(by_id) == {"t0", "t1", "t3"}
    assert by_id["t0"].reasons == ["judges_split"]
    assert by_id["t1"].reasons == ["majority_disagrees_with_system"]
    assert by_id["t1"].majority_severity is S2
    assert by_id["t1"].expected_severity is S2
    assert by_id["t3"].reasons == ["judges_split"]
    assert [v.judge for v in by_id["t0"].votes] == ["a", "b", "c"]
    tickets = {t.ticket_id: t for t in report.tickets}
    assert tickets["t2"].unanimous and tickets["t2"].agreement == 1.0
    assert tickets["t0"].agreement == pytest.approx(round(1 / 3, 4))
    assert report.mean_pairwise_judge_agreement is not None


async def test_swarm_records_crashing_judge_as_invalid() -> None:
    items = [make_item(0, S2), make_item(1, S2)]
    labels = {"t0": S2, "t1": S2}
    judges = [ScriptedJudge("ok", {}), ScriptedJudge("bad", {"t0": "boom", "t1": "boom"})]

    report = await run_swarm(items, labels, judges)

    assert report.calls == 4
    assert report.invalid_calls == 2
    assert report.invalid_rate == 0.5
    bad = report.per_judge[1]
    assert (bad.valid, bad.invalid, bad.kappa_vs_labels) == (0, 2, None)
    assert report.tickets[0].votes == {"ok": S2, "bad": None}
    assert report.judge_disagreements == []


async def test_swarm_rejects_bad_arguments() -> None:
    items = [make_item(0, S2)]
    with pytest.raises(ValueError, match="no label"):
        await run_swarm(items, {}, [ScriptedJudge("a", {})])
    with pytest.raises(ValueError, match="concurrency"):
        await run_swarm(items, {"t0": S2}, [ScriptedJudge("a", {})], concurrency=0)
    with pytest.raises(ValueError, match="judge"):
        await run_swarm(items, {"t0": S2}, [])


# --- LLM judge (fake NIM transport) -----------------------------------------


def completion(content: str | None) -> dict[str, Any]:
    return {
        "id": "cmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "test/model",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


class FakeNim:
    def __init__(self, *responses: httpx2.Response) -> None:
        self.queue = list(responses)
        self.requests: list[dict[str, Any]] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        return self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]

    def client(self) -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="test-key",
            base_url=BASE_URL,
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler)),
        )


class FakeObservation:
    def __init__(self, kind: str, kwargs: dict[str, Any]) -> None:
        self.kind = kind
        self.kwargs = kwargs
        self.id = kind
        self.children: list[FakeObservation] = []
        self.updates: list[dict[str, Any]] = []
        self.ended: dict[str, Any] | None = None

    def _child(self, kind: str) -> Callable[..., FakeObservation]:
        def make(**kwargs: Any) -> FakeObservation:
            child = FakeObservation(kind, kwargs)
            self.children.append(child)
            return child

        return make

    def __getattr__(self, name: str) -> Any:
        if name in ("span", "generation"):
            return self._child(name)
        raise AttributeError(name)

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def end(self, **kwargs: Any) -> None:
        self.ended = kwargs


class FakeLangfuse:
    def __init__(self) -> None:
        self.traces: list[FakeObservation] = []

    def trace(self, **kwargs: Any) -> FakeObservation:
        t = FakeObservation("trace", kwargs)
        self.traces.append(t)
        return t

    def flush(self) -> None:
        return None


def llm_settings() -> Settings:
    return Settings(_env_file=None, nim_base_url=BASE_URL, nim_model="test/model")  # type: ignore[call-arg]


VERDICT = {"severity": "SEV2", "agrees_with_system": False, "score": 3, "reason": "Off by one."}


async def test_llm_judge_valid_reply_is_traced_as_generation() -> None:
    nim = FakeNim(httpx2.Response(200, json=completion(json.dumps(VERDICT))))
    lf = FakeLangfuse()
    spec = JudgeSpec(name="j1", persona="oncall_sre", model="test/model", temperature=0.3)
    judge = LlmJudge(nim.client(), llm_settings(), spec, LangfuseTracer(lf))

    result = await judge.grade(make_item(0, S3, body="All API calls fail."))

    assert result.valid and result.verdict is not None
    assert result.verdict.severity is S2
    assert result.verdict.score == 3
    body = nim.requests[0]
    assert body["temperature"] == 0.3
    assert body["response_format"] == {"type": "json_object"}
    assert PERSONAS["oncall_sre"] in body["messages"][0]["content"]
    assert "All API calls fail." in body["messages"][1]["content"]
    assert "sev3" in body["messages"][1]["content"]  # system output is shown
    (trace,) = lf.traces
    assert trace.kwargs["name"] == "eval.judge"
    (gen,) = trace.children
    assert gen.kind == "generation"
    assert gen.kwargs["name"] == "judge.j1"
    assert gen.kwargs["model_parameters"] == {"temperature": 0.3}
    assert gen.updates[-1]["usage"] == {"input": 100, "output": 20, "total": 120}
    assert gen.ended == {}


async def test_llm_judge_invalid_output_is_recorded_not_raised() -> None:
    lf = FakeLangfuse()
    spec = judge_specs(1, "test/model")[0]
    for content in ("not json", json.dumps({**VERDICT, "score": 9}), None):
        nim = FakeNim(httpx2.Response(200, json=completion(content)))
        judge = LlmJudge(nim.client(), llm_settings(), spec, LangfuseTracer(lf))
        result = await judge.grade(make_item(0, S3))
        assert not result.valid
        assert result.error is not None and result.error.startswith("invalid_output")
    assert lf.traces[0].children[0].updates[-1]["level"] == "WARNING"


async def test_llm_judge_api_error_is_recorded() -> None:
    nim = FakeNim(httpx2.Response(500, json={"error": {"message": "down"}}))
    judge = LlmJudge(nim.client(), llm_settings(), judge_specs(1, "test/model")[0])
    result = await judge.grade(make_item(0, S3))
    assert not result.valid
    assert result.error is not None and result.error.startswith("llm_error")


def test_judge_prompt_never_contains_gold_label() -> None:
    item = make_item(0, S3)
    messages = render_judge_messages(item, "skeptic")
    text = json.dumps(messages)
    assert "expected" not in text.lower()
    assert "$" not in text  # every slot filled
    assert JudgeItem.model_fields.keys() == {"ticket", "system"}


def test_parse_verdict_tolerates_fences() -> None:
    verdict = parse_verdict(f"Sure:\n```json\n{json.dumps(VERDICT)}\n```")
    assert verdict.severity is S2


def test_build_judges() -> None:
    mock = build_judges(3, Settings(), mock=True)
    assert all(isinstance(j, MockJudge) for j in mock)
    live = build_judges(2, llm_settings(), mock=False, client=FakeNim().client())
    assert all(isinstance(j, LlmJudge) for j in live)
    assert [j.spec.model for j in live] == ["test/model", "test/model"]


# --- Mock judges and the CLI -------------------------------------------------


async def test_mock_swarm_over_dataset_is_deterministic() -> None:
    records = load_dataset(DATASET)
    pipeline = build_eval_pipeline(Settings(), mock=True)
    judges = build_judges(3, Settings(), mock=True)

    one = await run_eval(records, pipeline, 8, mock=True, judges=judges, judge_concurrency=8)
    two = await run_eval(records, pipeline, 8, mock=True, judges=judges, judge_concurrency=8)

    assert one.swarm is not None and two.swarm is not None
    assert one.swarm.calls == 3 * len(records)
    assert one.swarm.invalid_calls == 0
    assert one.swarm.judge_disagreements  # mock personas really disagree
    assert one.swarm.model_dump(exclude={"duration_s"}) == two.swarm.model_dump(
        exclude={"duration_s"}
    )


def test_eval_cli_mock_swarm_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    reports = tmp_path / "out"
    commands.eval(dataset=DATASET, swarm=3, mock=True, reports_dir=reports)

    out = capsys.readouterr().out
    assert "swarm: 3 judges" in out
    assert "majority" in out
    assert not (tmp_path / "reports").exists()
    data = json.loads((reports / "latest.json").read_text(encoding="utf-8"))
    sw = data["swarm"]
    assert sw["n_judges"] == 3
    assert [j["temperature"] for j in sw["judges"]] == [0.0, 0.3, 0.7]
    assert len(sw["per_judge"]) == 3
    for key in (
        "system_kappa_vs_labels",
        "majority_kappa_vs_labels",
        "mean_pairwise_judge_kappa",
        "fleiss_kappa",
    ):
        assert isinstance(sw[key], float)
    assert sw["judge_disagreements"]
    first = sw["judge_disagreements"][0]
    assert {"ticket_id", "reasons", "votes", "system_severity", "majority_severity"} <= set(first)
    assert data["metrics"]["severity_accuracy"] is not None  # T10 section intact
