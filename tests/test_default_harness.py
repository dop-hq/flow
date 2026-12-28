"""A run without policy.yaml and without --harness takes the only installed harness; with several
installed it stops before the first node and names them."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import dopflow.cli
import dopflow.harnesses
from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.harnesses import resolve_harness
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

ENGINE_SRC = Path(__file__).resolve().parent.parent / "src" / "dopflow" / "engine"


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "default-harness",
            "modules": {"implement": {"type": "agent", "prompt": "implement {{task.id}}"}},
            "flows": {"build": [{"use": "implement"}]},
        }
    )


def _engine(tmp_path: Path, installed: list[str], built: list[str]) -> StepEngine:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)

    class Harness:
        supports_subagents = False

        def __init__(self, name: str) -> None:
            self.name = name

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            return SessionResult(ok=True, session_id="s-1", text="")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    def factory(name: str) -> Harness:
        built.append(name)
        return Harness(name)

    return StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(work),
        harness_factory=factory,
        installed_harnesses=installed,
    )


def test_engine_source_names_no_harness() -> None:
    for path in ENGINE_SRC.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for name in ('"claude"', "'claude'", '"agy"', "'agy'"):
            assert name not in text, f"{path.name} names {name}"


def test_run_without_policy_uses_the_only_installed_harness(tmp_path: Path) -> None:
    built: list[str] = []
    outcome = asyncio.run(_engine(tmp_path, ["solo"], built).run(only_task="TASK-1"))
    assert outcome.ok
    assert built == ["solo"]


def test_run_without_policy_with_several_harnesses_stops_before_the_first_node(tmp_path: Path) -> None:
    built: list[str] = []
    with pytest.raises(ValueError, match=r"several harnesses are installed \(alpha, beta\).*--harness"):
        asyncio.run(_engine(tmp_path, ["beta", "alpha"], built).run(only_task="TASK-1"))
    assert built == []
    assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir())


def test_harness_override_wins_over_several_installed() -> None:
    assert resolve_harness("beta", ["alpha", "beta"]) == "beta"


def test_plan_shows_the_resolved_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: b\nmodules: {m: {type: exec, cmd: 'true'}}\nflows: {b: [{use: m}]}\n",
        encoding="utf-8",
    )
    args = ["plan", str(wf), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Harness: claude (the only installed harness)" in result.output

    monkeypatch.setattr(dopflow.harnesses, "resolve_harness", lambda o, i=None: resolve_harness(o, ["a", "b"]))
    result = CliRunner().invoke(app, args)
    assert "several harnesses are installed (a, b)" in result.output
    result = CliRunner().invoke(app, [*args, "--harness", "b"])
    assert "Harness: b (--harness)" in result.output


def test_plan_says_that_no_harness_is_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """dopflow alone installs no runner adapter: dop plan still runs and names what is missing."""
    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: b\nmodules: {m: {type: exec, cmd: 'true'}}\nflows: {b: [{use: m}]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dopflow.harnesses, "resolve_harness", lambda o, i=None: resolve_harness(o, []))
    result = CliRunner().invoke(
        app, ["plan", str(wf), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")], env={"COLUMNS": "300"}
    )
    assert result.exit_code == 0, result.output
    assert "Harness: unresolved: no harness is installed; install a runner adapter" in result.output
