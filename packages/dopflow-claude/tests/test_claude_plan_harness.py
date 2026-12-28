"""The package's tests see one installed harness, also through the command line."""

from pathlib import Path

from typer.testing import CliRunner

from dopflow.cli import app


def test_plan_resolves_claude_alone(tmp_path: Path) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: b\nmodules: {m: {type: exec, cmd: 'true'}}\nflows: {b: [{use: m}]}\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        app,
        ["plan", str(wf), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")],
        env={"COLUMNS": "300"},
    )
    assert "Harness: claude (the only installed harness)" in result.output, result.output
