"""Closing an unfinished run (`dop close`) and listing unfinished runs in `dop status`."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    find_open_runs,
    find_resumable_run,
    format_event,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.scheduler import Scheduler, render_status
from dopflow.schema import WorkflowSpec
from dopflow.tail import follow_run
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path


def _workflow(name: str = "close-demo") -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": name,
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task)", "prompt": "work on {{task.id}}"},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )


def _tasks_file(path: Path, *tasks: dict[str, Any]) -> Path:
    path.write_text(
        yaml.safe_dump({"tasks": [{"status": "ready", "title": t["id"], **t} for t in tasks]}),
        encoding="utf-8",
    )
    return path


def _interrupted_run(
    runs_dir: Path,
    run_id: str,
    task_id: str,
    *,
    workflow: str = "close-demo",
    ts: str = "2026-12-10T10:00:00Z",
) -> EventJournal:
    journal = EventJournal(runs_dir / run_id)
    journal.append(RunStartedEvent(ts=ts, run_id=run_id, workflow=workflow, entry="build", only_task=task_id))
    journal.append(
        NodeStartedEvent(
            ts=ts,
            node_id="build/impl",
            flow="build",
            step_id="impl",
            node_type="agent",
            task_id=task_id,
            harness="claude",
            model="opus",
        )
    )
    return journal


def _completed_run(
    runs_dir: Path,
    run_id: str,
    task_id: str,
    *,
    ok: bool = True,
    workflow: str = "close-demo",
    ts: str = "2026-12-10T12:00:00Z",
) -> EventJournal:
    journal = _interrupted_run(runs_dir, run_id, task_id, workflow=workflow, ts=ts)
    journal.append(NodeCompletedEvent(ts=ts, node_id="build/impl", task_id=task_id))
    journal.append(RunCompletedEvent(ts=ts, run_id=run_id, ok=ok, duration_ms=100))
    return journal


class _FakeHarness:
    capabilities: frozenset[str] = frozenset()

    def __init__(self, seen: list[str], on_task: Callable[[str], None] | None = None) -> None:
        self.name = "claude"
        self.seen = seen
        self.on_task = on_task

    async def run(self, request: SessionRequest, on_event: EventCallback | None = None) -> SessionResult:
        task_id = request.env["DOP_TASK_ID"]
        self.seen.append(task_id)
        if self.on_task is not None:
            self.on_task(task_id)
        return SessionResult(ok=True, session_id=f"s-{task_id}", text="done")


def test_close_marks_run_closed_and_keeps_lane_refs_and_journal(tmp_path: Path) -> None:
    provider = FakeWorkspaceProvider(tmp_path / "lanes", shared=False, commits=True)
    ws = provider.acquire("lane-T-1", "HEAD")
    (ws.path / "wip.txt").write_text("uncommitted work\n", encoding="utf-8")
    kept = provider.keep(ws, "20261210-1000-aaaa-T-1")
    assert kept == ["refs/dop/kept/20261210-1000-aaaa-T-1"]

    runs_dir = tmp_path / ".dopflow" / "runs"
    run_id = "20261210-1000-aaaa"
    journal = _interrupted_run(runs_dir, run_id, "T-1")
    before_events = journal.read_events()

    res = CliRunner().invoke(
        app,
        ["close", run_id, "--runs-dir", str(runs_dir), "--reason", "stale base"],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    assert run_id in res.output and "closed" in res.output

    # Journal stayed and gained a run_closed event; state is closed
    after_events = journal.read_events()
    assert len(after_events) == len(before_events) + 1
    assert after_events[-1].event == "run_closed"
    assert "closed" in format_event(after_events[-1]) and "stale base" in format_event(after_events[-1])
    state = journal.reconstruct()
    assert state.status == "closed"
    assert state.closed_reason == "stale base"

    # Lane directory and uncommitted file stay intact
    assert ws.path.is_dir()
    assert (ws.path / "wip.txt").read_text(encoding="utf-8") == "uncommitted work\n"

    # Closing an already-closed run is idempotent and appends no second event
    again = CliRunner().invoke(app, ["close", run_id, "--runs-dir", str(runs_dir)])
    assert again.exit_code == 0, again.output
    assert "already closed" in again.output
    assert len(journal.read_events()) == len(after_events)


def test_close_rejects_missing_finished_and_live_runs(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _completed_run(runs_dir, "20261210-1000-done", "T-1", ok=True)
    _completed_run(runs_dir, "20261210-1001-fail", "T-2", ok=False)
    _interrupted_run(runs_dir, "20261210-1002-live", "T-3")

    runner = CliRunner()
    assert runner.invoke(app, ["close", "20261210-9999-none", "--runs-dir", str(runs_dir)]).exit_code == 1
    assert runner.invoke(app, ["close", "20261210-1000-done", "--runs-dir", str(runs_dir)]).exit_code == 1
    assert runner.invoke(app, ["close", "20261210-1001-fail", "--runs-dir", str(runs_dir)]).exit_code == 1

    # A run actively running in a live scheduler cannot be closed
    (runs_dir / "scheduler.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "workflow": "close-demo",
                "stopped_at": None,
                "units": {"T-3": {"status": "running", "run_id": "20261210-1002-live"}},
            }
        ),
        encoding="utf-8",
    )
    live_res = runner.invoke(app, ["close", "20261210-1002-live", "--runs-dir", str(runs_dir)])
    assert live_res.exit_code == 1
    assert "running" in live_res.output.lower()


def test_closing_a_wave_closes_only_its_own_unit_runs(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    closed_wave, other_wave = "20261210-1000-aaaa", "20261210-1001-bbbb"
    for wave_id, unit_id, task_id in (
        (closed_wave, "20261210-1002-cccc", "T-1"),
        (other_wave, "20261210-1003-dddd", "T-2"),
    ):
        EventJournal(runs_dir / wave_id).append(
            RunStartedEvent(run_id=wave_id, workflow="close-demo", entry="build", wave_units=[task_id])
        )
        EventJournal(runs_dir / unit_id).append(
            RunStartedEvent(run_id=unit_id, workflow="close-demo", entry="build", only_task=task_id, wave_run=wave_id)
        )
    _interrupted_run(runs_dir, "20261210-1004-eeee", "T-3")

    res = CliRunner().invoke(app, ["close", closed_wave, "--runs-dir", str(runs_dir)])

    assert res.exit_code == 0, res.output
    assert {j.run_id for j, _ in find_open_runs(runs_dir)} == {other_wave, "20261210-1003-dddd", "20261210-1004-eeee"}


def test_close_refuses_the_wave_a_live_scheduler_runs(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    wave = EventJournal(runs_dir / "20261210-1000-aaaa")
    wave.append(RunStartedEvent(run_id=wave.run_id, workflow="close-demo", entry="build", wave_units=["T-1"]))
    (runs_dir / "scheduler.json").write_text(
        json.dumps({"pid": os.getpid(), "wave": wave.run_id, "stopped_at": None, "units": {}}), encoding="utf-8"
    )

    res = CliRunner().invoke(app, ["close", wave.run_id, "--runs-dir", str(runs_dir)])

    assert res.exit_code == 1, res.output
    assert "currently running" in " ".join(res.output.split())
    assert [e.event for e in wave.read_events()] == ["run_started"]


def test_closed_run_is_skipped_by_run_resume_plan_and_tail(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    closed_id = "20261210-1000-aaaa"
    open_id = "20261210-1001-bbbb"
    _interrupted_run(runs_dir, closed_id, "T-1")
    _interrupted_run(runs_dir, open_id, "T-2")

    runner = CliRunner()
    res = runner.invoke(app, ["close", closed_id, "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output

    assert find_resumable_run(runs_dir, workflow="close-demo", only_task="T-1") is None
    assert find_resumable_run(runs_dir, workflow="close-demo", only_task="T-2") is not None
    assert [j.run_id for j, _ in find_open_runs(runs_dir)] == [open_id]

    # dop tail on a closed run exits immediately upon seeing run_closed
    tailed = list(follow_run(runs_dir / closed_id, decoder_for=lambda _h: None))
    assert tailed[-1].event == "run_closed"

    # dop resume skips T-1's closed run and only continues T-2's open run
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow().model_dump(mode="json")), encoding="utf-8")
    tasks_file = _tasks_file(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "status": "in_progress"},
        {"id": "T-2", "status": "in_progress"},
    )
    seen: list[str] = []
    register_harness("claude", lambda: _FakeHarness(seen))
    try:
        args = ["--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(runs_dir)]
        resume_res = runner.invoke(app, ["resume", str(wf_file), *args])
        assert resume_res.exit_code == 0, resume_res.output
        assert seen == ["T-2"]
        assert EventJournal(runs_dir / closed_id).reconstruct().status == "closed"
        assert EventJournal(runs_dir / open_id).reconstruct().status == "completed"

        # dop run (scheduler) also skips the closed run (and starts nothing since T-1 is in_progress)
        seen.clear()
        run_res = runner.invoke(app, ["run", str(wf_file), *args])
        assert run_res.exit_code == 0, run_res.output
        assert seen == []

        # dop run --only T-1 with explicit --run-id of a closed run refuses to continue it
        explicit = runner.invoke(app, ["run", str(wf_file), "--only", "T-1", "--run-id", closed_id, *args])
        assert explicit.exit_code == 1
        assert "closed" in explicit.output.lower()

        # Once T-1 is ready again, dop run --only T-1 starts a fresh run rather than resuming closed_id
        _tasks_file(tasks_file, {"id": "T-1", "status": "ready"}, {"id": "T-2", "status": "done"})
        fresh = runner.invoke(app, ["run", str(wf_file), "--only", "T-1", *args])
        assert fresh.exit_code == 0, fresh.output
        assert seen == ["T-1"]
        assert "(resumed)" not in fresh.output
        assert EventJournal(runs_dir / closed_id).reconstruct().status == "closed"
    finally:
        unregister_harness("claude")


def test_status_lists_unfinished_runs_and_whether_they_are_closed(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    open_id = "20261210-1000-open"
    closed_id = "20261210-1001-clsd"
    done_id = "20261210-1002-done"
    _interrupted_run(runs_dir, open_id, "T-1", ts="2026-12-10T10:00:00Z")
    _interrupted_run(runs_dir, closed_id, "T-2", ts="2026-12-10T10:01:00Z")
    _completed_run(runs_dir, done_id, "T-3", ts="2026-12-10T10:02:00Z")

    runner = CliRunner()
    assert runner.invoke(app, ["close", closed_id, "--runs-dir", str(runs_dir)]).exit_code == 0

    # Even when the latest run is completed, dop status lists unfinished runs and whether they are closed
    res = runner.invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    out = res.output
    assert f"Run: {done_id}" in out
    assert "Unfinished Runs" in out
    lines = out.splitlines()
    open_line = next((ln for ln in lines if open_id in ln), "")
    closed_line = next((ln for ln in lines if closed_id in ln), "")
    assert open_line and "T-1" in open_line and "interrupted" in open_line and "closed" not in open_line
    assert closed_line and "T-2" in closed_line and "closed" in closed_line

    # When the latest run itself is closed, dop status renders it without crashing
    latest_closed = "20261210-1003-last"
    _interrupted_run(runs_dir, latest_closed, "T-4", ts="2026-12-10T10:03:00Z")
    assert runner.invoke(app, ["close", latest_closed, "--runs-dir", str(runs_dir)]).exit_code == 0
    res2 = runner.invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "200"})
    assert res2.exit_code == 0, res2.output
    assert f"Run: {latest_closed}" in res2.output and "status=closed" in res2.output

    # When a scheduler is alive, render_status also lists unfinished runs not actively running in it
    from io import StringIO

    from rich.console import Console

    active_id = "20261210-1004-actv"
    _interrupted_run(runs_dir, active_id, "T-5", ts="2026-12-10T10:04:00Z")
    sched_state = {
        "pid": os.getpid(),
        "workflow": "close-demo",
        "started_at": "2026-12-10T10:04:00Z",
        "stopped_at": None,
        "lanes": 1,
        "units": {"T-5": {"status": "running", "run_id": active_id, "lane": "lane-T-5"}},
    }
    buf = StringIO()
    Console(file=buf, width=200).print(render_status(runs_dir, sched_state))
    sched_out = buf.getvalue()
    assert "Unfinished Runs" in sched_out
    assert open_id in sched_out and closed_id in sched_out and latest_closed in sched_out


def test_scheduler_skips_queued_run_closed_while_running(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    first_id = "20261210-1000-aaaa"
    queued_id = "20261210-1001-bbbb"
    _interrupted_run(runs_dir, first_id, "T-1", ts="2026-12-10T10:00:00Z")
    _interrupted_run(runs_dir, queued_id, "T-2", ts="2026-12-10T10:01:00Z")

    tasks = FakeTaskProvider(
        [
            {"id": "T-1", "title": "T-1", "status": "in_progress"},
            {"id": "T-2", "title": "T-2", "status": "in_progress"},
        ]
    )
    seen: list[str] = []

    def close_queued(task_id: str) -> None:
        if task_id == "T-1":
            res = CliRunner().invoke(app, ["close", queued_id, "--runs-dir", str(runs_dir)])
            assert res.exit_code == 0, res.output

    engine = StepEngine(
        _workflow(),
        runs_dir=runs_dir,
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path, shared=True),
        workflow_dir=tmp_path,
        harness_factory=lambda _name: _FakeHarness(seen, on_task=close_queued),
    )
    outcome = asyncio.run(Scheduler(engine, tasks=tasks, pick_new=False, concurrency=1).run())
    assert outcome.ok, outcome
    assert seen == ["T-1"]
    assert [(u.unit_id, u.run_id, u.ok) for u in outcome.units] == [("T-1", first_id, True)]
    assert EventJournal(runs_dir / queued_id).reconstruct().status == "closed"
