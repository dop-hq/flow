"""A running agent or exec step that writes nothing to its log for longer than the limit is
reported once per silence: in the journal, in `dop run --log` and in `dop status`."""

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.engine.silence import heard_output, listening
from dopflow.journal import EventJournal, StepSilentEvent, format_event, node_key
from dopflow.ownership import run_lock
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult, Task
from dopflow.report import build_report
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.status_view import render_status, silent_step_warnings
from dopflow.testing import FakeWorkspaceProvider

MIN = 60.0
T0 = 1_800_000_000.0


class FakeClock:
    """Time that moves only when `advance` moves it."""

    def __init__(self) -> None:
        self.time = T0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self.time

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (self.time + seconds, future)
        self._sleepers.append(entry)
        try:
            await future
        finally:
            self._sleepers.remove(entry)

    async def advance(self, seconds: float) -> None:
        end = self.time + seconds
        while True:
            for _ in range(5):
                await asyncio.sleep(0)
            due = [e for e in self._sleepers if e[0] <= end and not e[1].done()]
            if not due:
                break
            at, future = min(due, key=lambda e: e[0])
            self.time = at
            future.set_result(None)
        self.time = end

    def write(self, log: Path, line: str = "line") -> None:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        os.utime(log, (self.time, self.time))


class _Harness:
    """Runs `script(req)` as the session."""

    name = "fake"
    supports_subagents = False

    def __init__(self, script: Callable[[SessionRequest], Awaitable[None]]) -> None:
        self.script = script

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        await self.script(req)
        return SessionResult(ok=True, session_id="s-1", text="done", tokens=1)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


class _Tasks:
    name = "fake"

    def list_ready(self, **kwargs: Any) -> list[Task]:
        return [self.get_task("T-1")]

    def get_task(self, task_id: str) -> Task:
        return Task(id="T-1", title="t", description="d", tier="standard")

    def set_status(self, task_id: str, status: str, **kwargs: Any) -> None:
        pass

    def add_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def remove_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def add_comment(self, task_id: str, body: str) -> None:
        pass


def _workflow(kind: str) -> WorkflowSpec:
    module: dict[str, Any] = (
        {"type": "agent", "requires": "llm(task:{{task.tier}})", "access": "worktree-write", "prompt": "Go"}
        if kind == "agent"
        else {"type": "exec", "cmd": "make"}
    )
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "quiet",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"step": module},
            "flows": {"build": [{"use": "step"}]},
        }
    )


def _engine(tmp_path: Path, kind: str, clock: FakeClock, **kwargs: Any) -> StepEngine:
    return StepEngine(
        _workflow(kind),
        runs_dir=tmp_path / "runs",
        tasks=_Tasks(),
        workspace=FakeWorkspaceProvider(tmp_path / "ws"),
        workflow_dir=tmp_path,
        silence_clock=clock,
        **{"installed_harnesses": ["fake"], **kwargs},
    )


def _run_agent(
    tmp_path: Path, script: Callable[[FakeClock, Path], Awaitable[None]], **kwargs: Any
) -> tuple[Any, list[StepSilentEvent]]:
    clock = FakeClock()

    async def session(req: SessionRequest) -> None:
        assert req.log_path is not None
        await script(clock, req.log_path)

    engine = _engine(tmp_path, "agent", clock, harness_factory=lambda *a, **k: _Harness(session), **kwargs)
    outcome = asyncio.run(engine.run(only_task="T-1"))
    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    return outcome, [e for e in events if isinstance(e, StepSilentEvent)]


async def _silence_output_silence(clock: FakeClock, log: Path) -> None:
    clock.write(log)
    await clock.advance(50 * MIN)  # silent
    clock.write(log)
    await clock.advance(5 * MIN)  # writes again
    await clock.advance(50 * MIN)  # silent again


def test_each_silence_is_reported_once_and_new_output_arms_the_report_again(tmp_path: Path) -> None:
    outcome, silent = _run_agent(tmp_path, _silence_output_silence)

    assert outcome.ok
    assert [s.last_write for s in silent] == [_iso(T0), _iso(T0 + 50 * MIN)]
    first = silent[0]
    assert (first.task_id, first.step_id, first.attempt, first.after_min) == ("T-1", "step", 1, 20)
    assert first.log_path.endswith(".jsonl")


def test_a_step_that_keeps_writing_is_never_reported(tmp_path: Path) -> None:
    async def busy(clock: FakeClock, log: Path) -> None:
        for _ in range(12):
            clock.write(log)
            await clock.advance(19 * MIN)

    _, silent = _run_agent(tmp_path, busy)

    assert silent == []


def test_a_step_that_writes_no_line_at_all_is_reported_from_its_start(tmp_path: Path) -> None:
    async def mute(clock: FakeClock, log: Path) -> None:
        await clock.advance(21 * MIN)

    _, silent = _run_agent(tmp_path, mute)

    assert [s.last_write for s in silent] == [_iso(T0)]


@pytest.mark.parametrize(("limit", "reports"), [(0, 0), (90, 0), (30, 1)])
def test_the_limit_comes_from_the_policy_and_0_turns_the_report_off(
    tmp_path: Path, limit: int, reports: int
) -> None:
    async def mute(clock: FakeClock, log: Path) -> None:
        await clock.advance(60 * MIN)

    _, silent = _run_agent(tmp_path, mute, silent_step_after_min=limit)

    assert len(silent) == reports


def test_the_policy_declares_the_limit() -> None:
    assert PolicySpec.model_validate({}).policy.silent_step_after_min == 20
    assert PolicySpec.model_validate({"policy": {"silent_step_after_min": 0}}).policy.silent_step_after_min == 0
    with pytest.raises(ValueError, match="silent_step_after_min"):
        PolicySpec.model_validate({"policy": {"silent_step_after_min": -1}})


def test_the_report_changes_nothing_about_the_step(tmp_path: Path) -> None:
    outcomes = []
    for limit in (0, 20):
        outcome, _ = _run_agent(tmp_path / str(limit), _silence_output_silence, silent_step_after_min=limit)
        events = EventJournal(tmp_path / str(limit) / "runs" / outcome.run_id).read_events()
        outcomes.append((outcome.ok, [e.event for e in events if e.event != "step_silent"]))

    assert outcomes[0] == outcomes[1]


def test_a_silent_exec_step_is_reported_and_one_with_output_is_not(tmp_path: Path) -> None:
    for name, speaks, reports in (("mute", False, 1), ("loud", True, 0)):
        clock = FakeClock()

        async def command(cmd: str, cwd: Path, env: dict[str, str], clock=clock, speaks=speaks) -> ExecResult:
            for _ in range(4):
                if speaks:
                    heard_output()
                    # the fake clock's time of that output
                    for log in (tmp_path / "loud" / "runs").glob("*/logs/*.log"):
                        os.utime(log, (clock.time, clock.time))
                await clock.advance(15 * MIN)
            return ExecResult(returncode=0)

        engine = _engine(tmp_path / name, "exec", clock, exec_runner=command)
        outcome = asyncio.run(engine.run(only_task="T-1"))
        events = EventJournal(tmp_path / name / "runs" / outcome.run_id).read_events()

        assert outcome.ok
        assert len([e for e in events if isinstance(e, StepSilentEvent)]) == reports, name


def test_output_of_an_exec_command_counts_as_a_write_to_its_log(tmp_path: Path) -> None:
    log = tmp_path / "step.log"
    log.write_text("$ make\n", encoding="utf-8")
    os.utime(log, (T0 - 86_400 * 365, T0 - 86_400 * 365))
    before = log.stat().st_mtime

    async def run() -> ExecResult:
        with listening(log):
            return await default_exec_runner("echo hello", tmp_path, dict(os.environ))

    assert asyncio.run(run()).stdout == "hello\n"
    assert log.stat().st_mtime > before
    assert log.read_text(encoding="utf-8") == "$ make\n"


def test_the_log_line_names_task_step_attempt_last_line_and_log() -> None:
    line = format_event(
        StepSilentEvent(
            node_id="build/review", step_id="review", task_id="T-4", attempt=2,
            last_write="2026-12-25T09:25:00Z", log_path="/r/logs/build_review-2.jsonl", after_min=20,
        )
    )

    for part in ("T-4/review#2", "2026-12-25T09:25:00Z", "/r/logs/build_review-2.jsonl"):
        assert part in line


def test_status_shows_the_report_only_while_the_step_is_still_silent(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    async def script(clock: FakeClock, log: Path) -> None:
        run_dir = log.parent.parent
        clock.write(log)
        await clock.advance(30 * MIN)
        state = EventJournal(run_dir).reconstruct()
        seen.append(silent_step_warnings(run_dir, state))
        out = await asyncio.to_thread(CliRunner().invoke, app, ["status", "--runs-dir", str(run_dir.parent)])
        seen.append([out.output])
        live = {"units": {"T-1": {"status": "running", "run_id": run_dir.name}}}
        console = Console(width=400)
        with console.capture() as capture:
            console.print(render_status(run_dir.parent, live))
        seen.append([capture.get()])
        clock.write(log)
        seen.append(silent_step_warnings(run_dir, state))

    outcome, _ = _run_agent(tmp_path, script)

    assert len(seen[0]) == 1 and "T-1/step#1" in seen[0][0]
    assert "written nothing" in seen[1][0]
    assert "written nothing" in seen[2][0]
    assert seen[3] == []
    run_dir = tmp_path / "runs" / outcome.run_id
    assert silent_step_warnings(run_dir, EventJournal(run_dir).reconstruct()) == []


def test_status_drops_the_report_of_a_run_no_process_owns(tmp_path: Path) -> None:
    run_dir = tmp_path / "20261225-0000-abcd"
    journal = EventJournal(run_dir)
    journal.append(_node_started())
    journal.append(_silent(run_dir))

    state = journal.reconstruct()
    assert silent_step_warnings(run_dir, state) == []
    with run_lock(tmp_path, run_dir.name):
        assert len(silent_step_warnings(run_dir, state)) == 1


def test_resume_report_and_audit_read_a_journal_with_the_entry(tmp_path: Path) -> None:
    outcome, silent = _run_agent(tmp_path, _silence_output_silence)
    run_dir = tmp_path / "runs" / outcome.run_id
    journal = EventJournal(run_dir)

    assert silent
    assert journal.reconstruct().is_node_completed("build/step", "T-1")
    assert [r.terminal for r in journal.replay_log().executions[node_key("build/step", "T-1")]] == ["completed"]
    assert build_report(journal)["run_id"] == outcome.run_id
    audit = CliRunner().invoke(app, ["audit", "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")])
    assert audit.exception is None or isinstance(audit.exception, SystemExit), audit.output
    report = CliRunner().invoke(app, ["report", "--runs-dir", str(tmp_path / "runs")])
    assert report.exit_code == 0, report.output


def test_dop_run_log_prints_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dopflow.harnesses import register_harness, unregister_harness

    clock = FakeClock()

    async def mute(req: SessionRequest) -> None:
        await clock.advance(45 * MIN)

    monkeypatch.setattr("dopflow.engine.core.SystemClock", lambda: clock)
    workflow = _workflow("agent").model_dump(mode="json", exclude_defaults=True, by_alias=True)
    (tmp_path / "workflow.yaml").write_text(json.dumps(workflow), encoding="utf-8")
    (tmp_path / "tasks.yaml").write_text(
        "tasks:\n  - id: T-1\n    title: t\n    status: ready\n    tier: standard\n", encoding="utf-8"
    )
    (tmp_path / "policy.yaml").write_text("version: 1\npolicy:\n  silent_step_after_min: 30\n", encoding="utf-8")
    register_harness("fake", lambda: _Harness(mute))
    try:
        res = CliRunner().invoke(
            app,
            [
                "run", str(tmp_path / "workflow.yaml"), "--only", "T-1", "--harness", "fake",
                "--policy", str(tmp_path / "policy.yaml"), "--tasks", str(tmp_path / "tasks.yaml"),
                "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"), "--log",
            ],
        )
    finally:
        unregister_harness("fake")

    assert res.exit_code == 0, res.output
    assert res.output.count("step_silent") == 1
    assert "T-1/step#1" in res.output


def _iso(epoch: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")


def _node_started() -> Any:
    from dopflow.journal import NodeStartedEvent

    return NodeStartedEvent(
        node_id="build/step", flow="build", step_id="step", node_type="agent", task_id="T-1", attempt=1
    )


def _silent(run_dir: Path) -> StepSilentEvent:
    return StepSilentEvent(
        node_id="build/step", step_id="step", task_id="T-1", attempt=1,
        last_write=_iso(time.time()), log_path=str(run_dir / "logs" / "x.jsonl"), after_min=20,
    )
