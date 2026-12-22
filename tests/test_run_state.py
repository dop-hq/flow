"""The flow walk hands one `LiveRun` down instead of the run's state as separate arguments."""

from __future__ import annotations

import inspect

import pytest

from dopflow.engine import StepEngine
from dopflow.engine.run_state import LiveRun

RUN_STATE_ARGS = {
    "task",
    "ws",
    "journal",
    "replay",
    "cursors",
    "outputs",
    "force_resume_nodes",
    "edge_counts",
    "live_sessions",
    "live_routes",
    "fresh",
}


@pytest.mark.parametrize(
    "method",
    [
        "_run_flow",
        "_take_edge",
        "_findings_loop_goes_on",
        "_execute_module",
        "_dispatch_module",
        "_run_node",
        "_run_exec",
        "_run_agent",
        "_snapshot",
        "_carry_snapshots",
        "_post_attempt_comment",
    ],
)
def test_walk_functions_take_one_run_state(method: str) -> None:
    params = inspect.signature(getattr(StepEngine, method)).parameters
    assert "run" in params
    assert not RUN_STATE_ARGS & set(params)


def test_with_workspace_shares_the_run_state() -> None:
    from pathlib import Path

    from dopflow.journal import EventJournal, ReplayLog
    from dopflow.protocols import Task, Workspace

    lane = Workspace(lane="lane-T", path=Path("/lane"), base_name="main")
    copy = Workspace(lane="lane-T", path=Path("/copy"), base_name="main")
    run = LiveRun(
        task=Task(id="T", title="T"),
        ws=lane,
        journal=EventJournal.__new__(EventJournal),
        replay=ReplayLog(),
        fresh=True,
    )
    in_copy = run.with_workspace(copy)
    assert in_copy.ws is copy and run.ws is lane
    in_copy.outputs["a"] = 1
    in_copy.cursors["n"] = 1
    assert run.outputs == {"a": 1} and run.cursors == {"n": 1}
