"""`dop status` and `read_run` of a wave, from the journals a real wave run writes with fakes."""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from test_wave import Execs, FakeHarness, _data, _engine, _tasks, _wave

from dopflow.engine import ExecResult
from dopflow.journal import EventJournal
from dopflow.run_read import read_run
from dopflow.schema import WorkflowSpec
from dopflow.status_view import render_wave
from dopflow.wave_view import build_wave_view, running_or_latest_wave

pytestmark = pytest.mark.usefixtures("pool_order")

# the chain of a wave: exec and agent steps before and after the pool, then the land flow
CHAIN = ["prepare", "plan", "build/lanes", "review", "finish", "merge"]


def _workflow() -> WorkflowSpec:
    data = _data()
    data["modules"]["plan"] = {"type": "agent", "requires": "llm(task)", "prompt": "Plan {{wave.id}}"}
    data["modules"]["review"] = {"type": "agent", "requires": "llm(task)", "prompt": "Review {{wave.id}}"}
    data["flows"]["build"] = [
        {"use": "prepare"},
        {"use": "plan"},
        {"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"},
        {"use": "review"},
        {"use": "finish"},
    ]
    return WorkflowSpec.model_validate(data)


class FailFinish(Execs):
    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd.startswith("finish"):
            return ExecResult(1, stderr="red")
        return await super().__call__(cmd, cwd, env, **kw)


def _steps(runs: Path, run_id: str) -> list[tuple[str, str]]:
    view = build_wave_view(runs, EventJournal(runs / run_id))
    return [(s["node_id"], s["status"]) for s in view["steps"]]


class Watch(Execs):
    """Records the wave's chain while each of its exec steps runs."""

    def __init__(self, runs: Path, **kw: Any) -> None:
        super().__init__(**kw)
        self.runs = runs
        self.seen: dict[str, list[tuple[str, str]]] = {}

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cwd.name.startswith("wave-"):
            self.seen[cmd.split()[0]] = _steps(self.runs, cwd.name.removeprefix("wave-"))
        return await super().__call__(cmd, cwd, env, **kw)


def _run(tmp_path: Path, execs: Execs, *, land: bool = True) -> Any:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    return _wave(_engine(_workflow(), tmp_path, tasks, FakeHarness(), execs, land=land))


def _status_chain(runs: Path) -> str:
    """The chain line of `dop status`."""
    view = build_wave_view(runs, running_or_latest_wave(runs)[0])  # type: ignore[arg-type]
    buf = StringIO()
    Console(file=buf, width=200, color_system=None).print(render_wave(view))
    return buf.getvalue().splitlines()[1].strip()


def test_the_chain_of_a_wave_lists_every_step_with_its_state(tmp_path: Path) -> None:
    execs = Watch(tmp_path / "runs")
    outcome = _run(tmp_path, execs)

    assert outcome.ok and outcome.landed, outcome.error
    assert _steps(tmp_path / "runs", outcome.run_id) == [(step, "ok") for step in CHAIN]
    assert execs.seen["prepare"] == [("prepare", "running")]
    assert execs.seen["finish"] == [*((s, "ok") for s in CHAIN[:4]), ("finish", "running")]


def test_dop_status_of_a_wave_shows_a_failed_step(tmp_path: Path) -> None:
    outcome = _run(tmp_path, FailFinish(), land=False)

    assert not outcome.ok
    assert _steps(tmp_path / "runs", outcome.run_id) == [*((s, "ok") for s in CHAIN[:4]), ("finish", "failed")]
    assert _status_chain(tmp_path / "runs") == "prepare✓ → plan✓ → build/lanes ✓ 2/2 → review✓ → finish✗"


def test_read_run_of_a_wave_does_not_list_the_wave_as_a_task(tmp_path: Path) -> None:
    outcome = _run(tmp_path, Execs())

    run = read_run(tmp_path / "runs", outcome.run_id)

    assert run.tasks == []
    assert {a.step_id for a in run.attempts} == {"prepare", "plan", "review", "finish", "merge"}
