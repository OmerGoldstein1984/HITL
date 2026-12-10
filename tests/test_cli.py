from pathlib import Path

from typer.testing import CliRunner

from triage_hitl.cli import app

runner = CliRunner()


def test_help_lists_all_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("run", "seed", "simulate", "eval", "improve"):
        assert command in result.output


def test_improve_apply_unknown_id_exits_1(tmp_path: Path) -> None:
    report = tmp_path / "latest.json"
    result = runner.invoke(app, ["improve", "--report", str(report), "--apply", "rule-00000000"])
    assert result.exit_code == 1
    assert "not found" in result.output
