"""Run ids, their order across the old and the new id form, and attempt references."""

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    RunStartedEvent,
    attempt_ref,
    find_latest_run,
    format_event,
    list_run_journals,
    new_run_id,
    run_id_time,
    runner_label,
)
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

# a same-day pair whose string order disagrees with its time order: `-` sorts before `T`
OLD_ID = "20261210T143000Z-aaaaaaaa"  # 14:30:00 UTC, the older form
NEW_ID = "20261210-1500-bbbb"  # 15:00 UTC, the short form


class FakeHarness:
    supports_subagents = False

    def __init__(self, name: str, handler: Any) -> None:
        self.name = name
        self._handler = handler

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        return await self._handler(req, on_event)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _policy() -> PolicySpec:
    return PolicySpec.model_validate(
        {"accounts": {"acct": {"harness": "claude", "models": {"session": "opus"}}}, "routes": {"task": ["acct"]}}
    )


def _tasks(path: Path, *tasks: dict[str, Any]) -> FakeTaskProvider:
    items = [{"status": "ready", "title": t["id"], **t} for t in tasks]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


def _interrupted_run(
    runs_dir: Path, run_id: str, task: str, workflow: str = "ids-demo", ts: str | None = None
) -> EventJournal:
    journal = EventJournal(runs_dir / run_id)
    started = RunStartedEvent(run_id=run_id, workflow=workflow, entry="build", only_task=task)
    journal.append(started.model_copy(update={"ts": ts}) if ts else started)
    return journal


# ------------------------------------------------------------------ #1 short run ids


def test_new_run_id_has_the_short_form_and_sorts_chronologically() -> None:
    first = new_run_id(datetime(2026, 12, 9, 14, 29, 59, tzinfo=UTC))
    later = new_run_id(datetime(2026, 12, 9, 14, 30, 0, tzinfo=UTC))
    next_day = new_run_id(datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC))
    assert re.fullmatch(r"20261209-1429-[0-9a-f]{4}", first)
    assert re.fullmatch(r"20261209-1430-[0-9a-f]{4}", later)
    assert sorted([next_day, later, first]) == [first, later, next_day]
    assert run_id_time(first) == datetime(2026, 12, 9, 14, 29, tzinfo=UTC)


def test_two_runs_in_the_same_minute_draw_distinct_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs_dir = tmp_path / "runs"
    drawn = iter(["9fda" + "0" * 28, "9fda" + "0" * 28, "1b2c" + "0" * 28])
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(next(drawn)))
    now = datetime(2026, 12, 9, 14, 29, tzinfo=UTC)
    a = new_run_id(now, runs_dir=runs_dir)
    b = new_run_id(now, runs_dir=runs_dir)  # the first suffix is taken: a new one is drawn
    assert (a, b) == ("20261209-1429-9fda", "20261209-1429-1b2c")
    assert (runs_dir / a).is_dir() and (runs_dir / b).is_dir()


def test_run_id_time_parses_both_forms() -> None:
    assert run_id_time(OLD_ID) == datetime(2026, 12, 10, 14, 30, tzinfo=UTC)
    assert run_id_time(NEW_ID) == datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    assert run_id_time("20261210-1500") == run_id_time(NEW_ID)
    assert run_id_time("scheduler.json") is None


# ------------------------------------------------------------------ #5 order across both forms


def test_runs_of_both_id_forms_order_by_their_utc_time(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _interrupted_run(runs_dir, NEW_ID, "T-2")
    _interrupted_run(runs_dir, OLD_ID, "T-1")
    _interrupted_run(runs_dir, "20261209-2359-cccc", "T-0")
    assert sorted([OLD_ID, NEW_ID]) == [NEW_ID, OLD_ID]  # string order is wrong here
    assert [j.run_id for j in list_run_journals(runs_dir)] == ["20261209-2359-cccc", OLD_ID, NEW_ID]
    latest = find_latest_run(runs_dir)
    assert latest is not None and latest.run_id == NEW_ID


def test_runs_of_the_same_minute_order_by_their_start_before_their_suffix(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _interrupted_run(runs_dir, "20261210-1500-0000", "T-2", ts="2026-12-10T15:00:40Z")
    _interrupted_run(runs_dir, "20261210-1500-ffff", "T-1", ts="2026-12-10T15:00:05Z")
    assert [j.run_id for j in list_run_journals(runs_dir)] == ["20261210-1500-ffff", "20261210-1500-0000"]
    latest = find_latest_run(runs_dir)
    assert latest is not None and latest.run_id == "20261210-1500-0000"


def test_report_since_orders_by_utc_time(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _interrupted_run(runs_dir, OLD_ID, "T-1")
    _interrupted_run(runs_dir, NEW_ID, "T-2")
    runner = CliRunner()

    def since(run_id: str) -> list[str]:
        res = runner.invoke(app, ["report", "--since", run_id, "--runs-dir", str(runs_dir), "--json"])
        assert res.exit_code == 0, res.output
        return [r["run_id"] for r in json.loads(res.output)["runs"]]

    assert since(OLD_ID) == [OLD_ID, NEW_ID]
    assert since(NEW_ID) == [NEW_ID]
    assert since("20261210-1431") == [NEW_ID]
    bad = runner.invoke(app, ["report", "--since", "yesterday", "--runs-dir", str(runs_dir)])
    assert bad.exit_code == 2
    assert "--since" in bad.output
    assert "yesterday" in bad.output
    assert "is no run id" in bad.output


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "ids-demo",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}"}},
            "flows": {"build": [{"use": "impl"}]},
        }
    )


def _engine(wf: WorkflowSpec, tmp_path: Path, tasks: FakeTaskProvider, handler: Any, exec_runner: Any = None) -> StepEngine:
    async def ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0, stdout="ok")

    harness = FakeHarness("claude", handler)
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(_policy()),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: harness,
        exec_runner=exec_runner or ok_exec,
    )


async def _done(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
    return SessionResult(ok=True, session_id=f"s-{req.env['DOP_TASK_ID']}", text="done")


# ------------------------------------------------------------------ #2 + #5 status and resume


def test_status_and_resume_accept_old_and_new_run_directories(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "status": "in_progress"}, {"id": "T-2", "status": "in_progress"})
    _interrupted_run(runs_dir, NEW_ID, "T-2")
    _interrupted_run(runs_dir, OLD_ID, "T-1")

    status = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "200"})
    assert status.exit_code == 0, status.output
    assert f"Run: {NEW_ID}" in status.output and "interrupted" in status.output

    scheduler = Scheduler(_engine(_wf(), tmp_path, tasks, _done), tasks=tasks, pick_new=False)
    assert scheduler._interrupted_units() == ["T-1", "T-2"]  # the older run (old id form) first
    outcome = asyncio.run(scheduler.run())
    assert [(u.unit_id, u.run_id, u.resumed, u.ok) for u in outcome.units] == [
        ("T-1", OLD_ID, True, True),
        ("T-2", NEW_ID, True, True),
    ]
    for run_id in (OLD_ID, NEW_ID):
        state = EventJournal(runs_dir / run_id).reconstruct()
        assert state.status == "completed" and state.resumes == 1

    after = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "200"})
    assert f"Run: {NEW_ID}" in after.output and "completed" in after.output and "T-2/impl#1" in after.output


# ------------------------------------------------------------------ #3 + #4 attempt references


def test_attempt_ref_renders_run_task_node_and_attempt() -> None:
    assert attempt_ref(NEW_ID, "TASK-0033", "implement", 2) == f"{NEW_ID}/TASK-0033/implement#2"
    assert attempt_ref(NEW_ID, None, "implement", 2) == f"{NEW_ID}/implement#2"
    assert attempt_ref(None, "TASK-0033", "implement", 2) == "TASK-0033/implement#2"
    assert runner_label("claude", "sonnet") == "claude:sonnet"
    assert runner_label("claude", "opus", "high") == "claude:opus/high"
    assert runner_label(None, "sonnet", "high") is None


def test_journal_formatter_names_the_attempt_by_its_reference() -> None:
    line = format_event(
        NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", node_type="agent",
                         task_id="TASK-0033", attempt=2, harness="agy", model="gemini"),
        run_id=NEW_ID,
    )
    assert f"build/implement (agent) {NEW_ID}/TASK-0033/implement#2 · agy:gemini" in line


def test_templates_and_board_comment_offer_the_attempt_reference(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    cmds: list[str] = []
    prompts: list[str] = []

    async def record_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        cmds.append(cmd)
        return ExecResult(0, stdout="ok")

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        prompts.append(req.prompt)
        # the runner reports the model it actually ran, not the requested `opus`
        return SessionResult(ok=True, session_id="s-1", text="done", model="opus-real-7")

    wf = WorkflowSpec.model_validate(
        {
            "name": "ids-demo",
            "entry": "build",
            "tasks": {
                "provider": "yaml",
                "transitions": {"success": {"to": "in_review", "comment": "done by {{attempt.label}}"}},
            },
            "modules": {
                "check": {"type": "exec", "cmd": "echo {{attempt.ref}}"},
                "implement": {"type": "agent", "requires": "llm(task)", "prompt": "You are {{attempt.ref}} ({{attempt.number}})"},
            },
            "flows": {"build": [{"use": "check"}, {"use": "implement"}]},
        }
    )
    outcome = asyncio.run(_engine(wf, tmp_path, tasks, handler, record_exec).run(only_task="T-1"))
    assert outcome.ok, outcome.error
    run_id = outcome.run_id
    assert re.fullmatch(r"\d{8}-\d{4}-[0-9a-f]{4}", run_id)
    assert cmds == [f"echo '{run_id}/T-1/check#1'"]  # shell-quoted like every placeholder
    assert prompts and prompts[0].startswith(f"You are {run_id}/T-1/implement#1 (1)")
    comments = tasks.get_task("T-1").meta["comments"]
    assert comments == [f"done by {run_id}/implement#1 · claude:opus-real-7"]

    status = CliRunner().invoke(app, ["status", "--runs-dir", str(tmp_path / "runs")], env={"COLUMNS": "200"})
    assert "T-1/implement#1" in status.output and "claude:opus-real-7" in status.output


def test_report_since_keeps_a_later_run_of_the_same_minute_whatever_its_suffix(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _interrupted_run(runs_dir, "20261210-1500-ffff", "T-1", ts="2026-12-10T15:00:05Z")
    _interrupted_run(runs_dir, "20261210-1500-0000", "T-2", ts="2026-12-10T15:00:40Z")
    _interrupted_run(runs_dir, "20261210-1459-9999", "T-0", ts="2026-12-10T14:59:30Z")
    runner = CliRunner()

    def since(run_id: str) -> list[str]:
        res = runner.invoke(app, ["report", "--since", run_id, "--runs-dir", str(runs_dir), "--json"])
        assert res.exit_code == 0, res.output
        return [r["run_id"] for r in json.loads(res.output)["runs"]]

    assert since("20261210-1500-ffff") == ["20261210-1500-ffff", "20261210-1500-0000"]
    assert since("20261210-1500-0000") == ["20261210-1500-0000"]
    # an id without its directory names only its minute: every run of that minute
    assert since("20261210-1500-abcd") == ["20261210-1500-ffff", "20261210-1500-0000"]
    assert since("20261210-1500") == ["20261210-1500-ffff", "20261210-1500-0000"]
