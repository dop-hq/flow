"""Every exec node attempt writes its output to `logs/<flow>_<node>-<attempt>.log` in the run
directory, passing or failing, and `dop report` names the file per attempt."""

import asyncio
import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeFailedEvent, NodeStartedEvent
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

runner = CliRunner()


class _FakeTasks:
    name = "fake"

    def list_ready(self, **kwargs: Any) -> list[Task]:
        return [_task()]

    def get_task(self, task_id: str) -> Task:
        return _task()

    def set_status(self, task_id: str, status: str, **kwargs: Any) -> None:
        pass

    def add_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def remove_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def add_comment(self, task_id: str, body: str) -> None:
        pass


def _task() -> Task:
    return Task(id="TASK-7", title="t", description="d", tier="standard")


def _workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "exec-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "gate": {"type": "exec", "cmd": "pytest {{task.id}}"},
            },
            "flows": {"build": [{"use": "gate", "on_fail": {"goto": "gate", "max": 1}}]},
        }
    )


def _run(tmp_path: Path, results: list[ExecResult]) -> Any:
    calls: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        return results[len(calls) - 1]

    async def no_sleep(_: float) -> None:
        pass

    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        tasks=_FakeTasks(),
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        sleep_fn=no_sleep,
    )
    return asyncio.run(engine.run(only_task="TASK-7"))


def test_every_exec_attempt_writes_a_log_with_command_streams_and_exit_code(tmp_path: Path) -> None:
    outcome = _run(
        tmp_path,
        [
            ExecResult(1, stdout="1 failed\n2 passed\n", stderr="warning: slow\n"),
            ExecResult(0, stdout="3 passed\n", stderr=""),
        ],
    )
    assert outcome.ok, outcome.error
    logs = outcome.events_path.parent / "logs"

    failed = (logs / "build_gate-1.log").read_text(encoding="utf-8")
    assert failed.splitlines() == [
        "$ pytest TASK-7",
        "[stdout] 1 failed",
        "[stdout] 2 passed",
        "[stderr] warning: slow",
        "exit 1",
    ]
    passed = (logs / "build_gate-2.log").read_text(encoding="utf-8")
    assert passed.splitlines() == ["$ pytest TASK-7", "[stdout] 3 passed", "exit 0"]

    started = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]
    assert [Path(e.log_path or "").name for e in started] == ["build_gate-1.log", "build_gate-2.log"]


def test_failing_exec_still_reports_its_error_text(tmp_path: Path) -> None:
    fail = ExecResult(2, stdout="E assert 1 == 2\n", stderr="DeprecationWarning\n")
    outcome = _run(tmp_path, [fail, fail])
    assert not outcome.ok
    failed = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeFailedEvent)]
    assert failed[-1].error == "[stderr]\nDeprecationWarning\n[stdout]\nE assert 1 == 2"
    assert (outcome.events_path.parent / "logs" / "build_gate-2.log").is_file()


def test_report_lists_the_log_file_per_exec_attempt(tmp_path: Path) -> None:
    outcome = _run(tmp_path, [ExecResult(1, stdout="no"), ExecResult(0, stdout="yes")])
    assert outcome.ok, outcome.error
    runs_dir = tmp_path / "runs"

    res = runner.invoke(app, ["report", outcome.run_id, "--runs-dir", str(runs_dir), "--json"])
    assert res.exit_code == 0, res.output
    attempts = json.loads(res.output)["tasks"][0]["duration_ms"]["attempts"]
    assert [(a["node"], a["attempt"], a["log_path"]) for a in attempts] == [
        ("build/gate", 1, "logs/build_gate-1.log"),
        ("build/gate", 2, "logs/build_gate-2.log"),
    ]
    for a in attempts:
        assert (outcome.events_path.parent / a["log_path"]).is_file()

    text = runner.invoke(app, ["report", outcome.run_id, "--runs-dir", str(runs_dir)])
    assert "logs/build_gate-2.log" in text.output


def test_exec_log_names_the_command_before_the_run_and_records_an_interruption(tmp_path: Path) -> None:
    seen: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        logs = sorted((tmp_path / "runs").glob("*/logs/build_gate-1.log"))
        seen.append(logs[0].read_text(encoding="utf-8") if logs else "")
        raise KeyboardInterrupt

    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        tasks=_FakeTasks(),
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
    )
    try:
        asyncio.run(engine.run(only_task="TASK-7"))
    except KeyboardInterrupt:
        pass

    assert seen == ["$ pytest TASK-7\n"]
    (log,) = (tmp_path / "runs").glob("*/logs/build_gate-1.log")
    assert log.read_text(encoding="utf-8").splitlines() == ["$ pytest TASK-7", "interrupted: KeyboardInterrupt"]
