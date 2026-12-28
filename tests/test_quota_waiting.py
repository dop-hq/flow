"""A node that waits for the quota of an account shows on its unit in `dop status` while it waits."""

from __future__ import annotations

import asyncio
import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.journal import (
    EventJournal,
    LockHolder,
    LockWaitingEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
)
from dopflow.ownership import run_lock
from dopflow.routing import PolicyRouter
from dopflow.scheduler import render_status, status_json
from dopflow.schema import PolicySpec, WorkflowSpec

_RUN = "20261227-1000-aaaa"
_TS = "2026-12-27T10:00:00Z"
_SINCE = int(datetime(2026, 12, 27, 10, tzinfo=UTC).timestamp())
_UNTIL = _SINCE + 10260
_REASON = "agy-claude: 5h quota 87% (>= 80%)"


def _waiting_run(runs_dir: Path, **wait: Any) -> EventJournal:
    """A run whose `build/review` ended and whose `build/challenge` waits for quota."""
    journal = EventJournal(runs_dir / _RUN)
    journal.append(RunStartedEvent(run_id=_RUN, workflow="demo", entry="build", only_task="TASK-1", ts=_TS))
    journal.append(
        NodeStartedEvent(
            node_id="build/review", flow="build", step_id="review", node_type="exec", task_id="TASK-1", ts=_TS
        )
    )
    journal.append(NodeCompletedEvent(node_id="build/review", task_id="TASK-1", ts=_TS))
    fields = {"reason": _REASON, "wait_seconds": 10260, **wait}
    journal.append(NodeWaitingEvent(node_id="build/challenge", task_id="TASK-1", ts=_TS, **fields))
    return journal


def _scheduler_state() -> dict[str, Any]:
    return {
        "workflow": "demo",
        "pid": os.getpid(),
        "started_at": _TS,
        "lanes": 1,
        "units": {"TASK-1": {"status": "running", "run_id": _RUN, "lane": "lane-TASK-1"}},
    }


def _status(runs_dir: Path) -> str:
    console = Console(file=io.StringIO(), width=300, color_system=None)
    console.print(render_status(runs_dir, _scheduler_state(), now=_SINCE + 60))
    return " ".join(console.file.getvalue().split())  # type: ignore[attr-defined]


def _local(epoch: int, now: int) -> str:
    at, today = datetime.fromtimestamp(epoch).astimezone(), datetime.fromtimestamp(now).astimezone()
    return at.strftime("%H:%M" if at.date() == today.date() else "%a %H:%M")


def _unit(runs_dir: Path) -> dict[str, Any]:
    [unit] = status_json(runs_dir)["units"]
    return unit


_WAIT = {"node_id": "build/challenge", "reason": _REASON, "since": _SINCE, "until": _UNTIL}


def test_the_lane_row_names_the_node_the_reason_and_the_local_end(tmp_path: Path) -> None:
    _waiting_run(tmp_path)
    with run_lock(tmp_path, _RUN):
        text = _status(tmp_path)
    assert f"build/challenge waiting: {_REASON} · until {_local(_UNTIL, _SINCE + 60)}" in text
    assert "· waiting 1m00s" in text
    assert "· step " not in text


def test_status_json_adds_the_wait_and_leaves_the_other_keys(tmp_path: Path) -> None:
    _waiting_run(tmp_path)
    with run_lock(tmp_path, _RUN):
        unit = _unit(tmp_path)
    assert unit["quota_wait"] == _WAIT
    assert unit["current_node"] == "build/review" and unit["status"] == "interrupted"
    assert "lock_wait" not in unit


def test_status_json_of_a_live_scheduler_holds_the_wait_until_the_node_starts(tmp_path: Path) -> None:
    journal = _waiting_run(tmp_path)
    (tmp_path / "scheduler.json").write_text(json.dumps(_scheduler_state()), encoding="utf-8")
    with run_lock(tmp_path, _RUN):
        status = status_json(tmp_path)
        journal.append(NodeStartedEvent(task_id="TASK-1", **_START))
        started = _unit(tmp_path)
    [unit] = status["units"]
    assert status["live"] is True
    assert unit["status"] == "running" and unit["current_node"] == "build/review"
    assert unit["quota_wait"] == _WAIT
    assert started["current_node"] == "build/challenge" and "quota_wait" not in started


def test_the_reset_time_of_the_event_is_the_end_of_the_wait(tmp_path: Path) -> None:
    _waiting_run(tmp_path, resets_at=_UNTIL + 7)
    with run_lock(tmp_path, _RUN):
        assert _unit(tmp_path)["quota_wait"]["until"] == _UNTIL + 7


def test_status_without_a_scheduler_prints_the_wait(tmp_path: Path) -> None:
    _waiting_run(tmp_path)
    with run_lock(tmp_path, _RUN):
        result = CliRunner().invoke(app, ["status", "--runs-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert f"build/challenge waiting: {_REASON} · until " in " ".join(result.output.split())


def test_the_reason_holds_no_control_characters(tmp_path: Path) -> None:
    _waiting_run(tmp_path, reason="quota\x1b[31m red\x1b[0m\r\nnext\x07 line")
    with run_lock(tmp_path, _RUN):
        assert _unit(tmp_path)["quota_wait"]["reason"] == "quota red next line"


def test_a_run_no_process_owns_waits_for_nothing(tmp_path: Path) -> None:
    _waiting_run(tmp_path)
    assert "quota_wait" not in _unit(tmp_path)
    assert "build/challenge waiting" not in _status(tmp_path)


_START = {"node_id": "build/challenge", "flow": "build", "step_id": "challenge", "node_type": "exec"}


@pytest.mark.parametrize(
    "end",
    [
        [NodeStartedEvent(task_id="TASK-1", **_START)],
        [NodeFailedEvent(node_id="build/challenge", task_id="TASK-1", end_kind="error", error="boom")],
        [NodeCompletedEvent(node_id="build/challenge", task_id="TASK-1")],
        [RunCompletedEvent(run_id=_RUN, ok=False)],
        [RunClosedEvent(run_id=_RUN)],
        [RunStartedEvent(run_id=_RUN, workflow="demo", entry="build", only_task="TASK-1", resumed=True)],
        [NodeWaitingEvent(node_id="build/challenge", task_id="TASK-1", reason="accounts busy")],
        [NodeWaitingEvent(node_id="build/challenge", task_id="TASK-1", reason="parked", parks_step=True)],
    ],
    ids=["started", "failed", "completed", "run-completed", "closed", "resumed", "slot-wait", "parked-step"],
)
def test_the_wait_ends(tmp_path: Path, end: list[Any]) -> None:
    journal = _waiting_run(tmp_path)
    for event in end:
        journal.append(event)
    with run_lock(tmp_path, _RUN):
        assert "quota_wait" not in _unit(tmp_path)
        assert "build/challenge waiting: " + _REASON not in _status(tmp_path)


def test_a_wait_for_a_lock_shows_as_the_lock_wait_alone(tmp_path: Path) -> None:
    journal = _waiting_run(tmp_path)
    holder = LockHolder(run_id="20261227-1000-bbbb", task_id="TASK-2")
    journal.append(
        LockWaitingEvent(node_id="build/challenge", task_id="TASK-1", kind="lock", lock="base", holders=[holder])
    )
    with run_lock(tmp_path, _RUN):
        unit, text = _unit(tmp_path), _status(tmp_path)
    assert unit["lock_wait"]["lock"] == "base" and "quota_wait" not in unit
    assert "waiting for lock 'base'" in text and _REASON not in text.split("Recent events")[0]


def test_a_node_back_at_a_full_account_after_its_quota_wait_journals_the_slot_wait(tmp_path: Path) -> None:
    """The slot wait is a new `node_waiting`, so the quota wait ends with it."""
    free = (False, None, None)
    blocks = [free, (True, 60, "5h quota"), free, free, free]
    reservations = [False, False, True]

    class Router(PolicyRouter):
        def block_of(self, account: str, **_: Any) -> Any:
            return blocks.pop(0)

        def try_reserve(self, account: str, **_: Any) -> bool:
            return reservations.pop(0)

        async def wait_for_release(self) -> bool:
            return True

    async def sleep(_: float) -> None:
        return None

    policy = PolicySpec.model_validate({"accounts": {"seat": {"harness": "claude"}}, "routes": {"task": ["seat"]}})
    workflow = WorkflowSpec.model_validate(
        {"name": "w", "modules": {"m": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "m"}]}}
    )
    engine = StepEngine(workflow, runs_dir=tmp_path, router=Router(policy), sleep_fn=sleep)
    journal = EventJournal(tmp_path / _RUN)
    asyncio.run(engine._wait_for_sticky_account("seat", nid="build/m", task_id="TASK-1", journal=journal))
    reasons = [ev.reason for ev in journal.read_events() if isinstance(ev, NodeWaitingEvent)]
    assert [r.split(": ", 1)[1] for r in reasons] == ["max_concurrent reached", "5h quota", "max_concurrent reached"]
