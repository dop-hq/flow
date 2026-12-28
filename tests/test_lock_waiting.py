"""A wait for a lock is journaled with its holders, and `dop status` shows it while it lasts."""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from rich.console import Console
from waits import queued, until

from dopflow import slots
from dopflow.engine import ExecResult, StepEngine
from dopflow.engine.locks import TrackedLock
from dopflow.journal import (
    EventJournal,
    LockAcquiredEvent,
    LockHolder,
    LockWaitingEvent,
    NodeCompletedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    utc_now_iso,
)
from dopflow.ownership import run_lock
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler, render_status, status_json
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider


def _tasks(path: Path, *ids: str) -> FakeTaskProvider:
    items = [{"id": tid, "title": tid, "status": "ready"} for tid in ids]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


def _journals(runs_dir: Path) -> dict[str, list[Any]]:
    """The events of each task's run, by task id."""
    found: dict[str, list[Any]] = {}
    for path in sorted(runs_dir.glob("*/events.jsonl")):
        events = EventJournal(path.parent).read_events()
        first = next((ev for ev in events if isinstance(ev, RunStartedEvent)), None)
        if first is not None and first.only_task:
            found[first.only_task] = events
    return found


def _waits(events: list[Any]) -> list[LockWaitingEvent]:
    return [ev for ev in events if isinstance(ev, LockWaitingEvent)]


def _waiting(runs_dir: Path) -> list[str]:
    return [task for task, events in _journals(runs_dir).items() if _waits(events)]


def _holder_tasks(event: LockWaitingEvent) -> list[str]:
    return sorted(str(h.task_id) for h in event.holders)


def _run_scheduler(tmp_path: Path, count: int, task_ids: list[str], exec_runner: Any) -> Path:
    wf = WorkflowSpec.model_validate(
        {
            "name": "lock-wait-demo",
            "tasks": {"provider": "yaml"},
            "scheduler": {"concurrency": len(task_ids)},
            "modules": {"merge": {"type": "exec", "cmd": "merge", "lock": "base"}},
            "flows": {"build": [{"use": "merge"}]},
        }
    )
    tasks = _tasks(tmp_path / "tasks.yaml", *task_ids)
    pol = PolicySpec.model_validate(
        {"accounts": {"seat": {"harness": "claude"}}, "routes": {"task": ["seat"]}, "locks": {"base": count}}
    )
    runs_dir = tmp_path / "runs"
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(pol),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
    )
    assert asyncio.run(Scheduler(engine, tasks=tasks).run()).ok
    return runs_dir


def test_a_free_lock_journals_no_wait(tmp_path: Path) -> None:
    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    runs_dir = _run_scheduler(tmp_path, 1, ["T-1"], exec_runner)
    events = _journals(runs_dir)["T-1"]
    assert not [ev for ev in events if isinstance(ev, LockWaitingEvent | LockAcquiredEvent)]


def test_a_wait_names_the_holder_and_each_new_one(tmp_path: Path) -> None:
    order: list[str] = []
    runs_dir = tmp_path / "runs"

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        order.append(env["DOP_TASK_ID"])
        if len(order) == 1:
            await until(lambda: len(_waiting(runs_dir)) == 2, "both others waiting")
        elif len(order) == 2:
            last = next(t for t in ("T-1", "T-2", "T-3") if t not in order)
            await until(lambda: len(_waits(_journals(runs_dir)[last])) >= 2, "the new holder named")
        return ExecResult(0)

    _run_scheduler(tmp_path, 1, ["T-1", "T-2", "T-3"], exec_runner)
    first, second, third = order
    journals = _journals(runs_dir)
    waits = _waits(journals[third])
    assert [_holder_tasks(w) for w in waits] == [[first], [second]]
    assert waits[0].lock == "base" and waits[0].kind == "lock" and waits[0].node_id == "build/merge"
    holder = waits[0].holders[0]
    assert holder.node_id == "build/merge"
    assert holder.run_id == next(ev.run_id for ev in journals[first] if isinstance(ev, RunStartedEvent))
    # the wait ends before the node starts
    kinds = [type(ev) for ev in journals[third]]
    assert kinds.index(LockWaitingEvent) < kinds.index(LockAcquiredEvent) < kinds.index(NodeStartedEvent)
    assert EventJournal(runs_dir / holder.run_id).reconstruct().lock_wait is None


def test_a_counted_lock_names_every_holder(tmp_path: Path) -> None:
    order: list[str] = []
    runs_dir = tmp_path / "runs"

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        order.append(env["DOP_TASK_ID"])
        if len(order) <= 2:
            await until(lambda: bool(_waiting(runs_dir)), "the third waiting")
        return ExecResult(0)

    _run_scheduler(tmp_path, 2, ["T-1", "T-2", "T-3"], exec_runner)
    [wait] = _waits(_journals(runs_dir)[order[2]])
    assert _holder_tasks(wait) == sorted(order[:2])


@pytest.mark.usefixtures("pool_order")
def test_a_unit_run_waiting_to_land_names_the_landing_run_and_its_node(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "land-wait-demo",
            "entry": "build",
            "scheduler": {"land": "land"},
            "tasks": {
                "provider": "yaml",
                "transitions": {"landed": {"to": "done"}, "failure": {"to": "blocked"}},
            },
            "modules": {
                "impl": {"type": "exec", "cmd": "impl {{task.id}}"},
                "gate": {"type": "exec", "cmd": "gate"},
            },
            "flows": {
                "build": [{"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "impl"}],
                "land": [{"use": "gate"}],
            },
        }
    )
    runs_dir = tmp_path / "runs"
    gated: list[str] = []

    def named_nodes() -> list[str | None]:
        return [w.holders[0].node_id for events in _journals(runs_dir).values() for w in _waits(events)]

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        if cmd == "gate" and env.get("DOP_TASK_ID") in {"T-1", "T-2"}:
            gated.append(env["DOP_TASK_ID"])
            if len(gated) == 1:
                await until(lambda: "land/gate" in named_nodes(), "the other unit waiting to land")
        return ExecResult(0)

    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        tasks=_tasks(tmp_path / "tasks.yaml", "T-1", "T-2"),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
        installed_harnesses=["claude"],
    )
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok and outcome.landed, outcome.error
    journals = _journals(runs_dir)
    first, second = gated
    waits = _waits(journals[second])
    assert waits[-1].kind == "land" and waits[-1].node_id == "land"
    [holder] = waits[-1].holders
    assert (holder.task_id, holder.node_id) == (first, "land/gate")
    assert any(isinstance(ev, LockAcquiredEvent) and ev.kind == "land" for ev in journals[second])


# ------------------------------------------------------------------ what a waiter is told


def _named(run_id: str, node_id: str = "land") -> LockHolder:
    return LockHolder(run_id=run_id, node_id=node_id)


async def _take(lock: TrackedLock, holder: LockHolder, waiting: Any, done: asyncio.Event) -> None:
    """Hold `lock` until `done` is set."""
    async with lock.hold(holder, waiting=waiting, acquired=lambda: None):
        await done.wait()


def test_a_wait_is_told_again_only_when_the_holders_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slots, "POLL_S", 0.01)
    tries = 0

    class Counting(slots.MachineSlots):
        def take(self, *args: Any) -> slots.Slot | None:
            nonlocal tries
            tries += 1
            return super().take(*args)

    other = slots.MachineSlots(tmp_path).take("lock", "base", 1, _named("other"))
    assert other is not None
    told: list[list[LockHolder]] = []

    async def scenario() -> None:
        done = asyncio.Event()
        lock = TrackedLock(1, shared=(Counting(tmp_path), "base"))
        waiter = asyncio.ensure_future(_take(lock, _named("a"), told.append, done))
        await until(lambda: tries >= 4, "several tries for the slot")
        other.release()
        done.set()
        await waiter

    asyncio.run(scenario())
    assert told == [[_named("other")]]


def test_a_lock_passing_to_the_next_waiter_is_not_told_as_held_by_none() -> None:
    told: list[list[LockHolder]] = []

    async def scenario() -> None:
        lock = TrackedLock(1)
        done = asyncio.Event()
        first = lock.hold(_named("a"), waiting=lambda _: None, acquired=lambda: None)
        await first.__aenter__()
        second = asyncio.ensure_future(_take(lock, _named("b"), lambda _: None, done))
        await until(lambda: queued(lock) == 1, "the second waiting")
        await first.__aexit__(None, None, None)
        # the second has not run yet: the lock is taken and names no holder
        assert lock.locked()

        def waiting(holders: list[LockHolder]) -> None:
            told.append(holders)
            done.set()

        async with lock.hold(_named("c"), waiting=waiting, acquired=lambda: None):
            pass
        await second

    asyncio.run(scenario())
    assert told == [[_named("b")]]


def test_a_holder_that_moves_to_another_node_tells_the_ones_that_wait() -> None:
    told: list[list[LockHolder]] = []

    async def scenario() -> None:
        lock = TrackedLock(1)
        done = asyncio.Event()
        async with lock.hold(_named("a"), waiting=lambda _: None, acquired=lambda: None) as held:
            waiter = asyncio.ensure_future(_take(lock, _named("b"), told.append, done))
            await until(lambda: bool(told), "the second waiting")
            held.at("land/gate")
            done.set()
        await waiter

    asyncio.run(scenario())
    assert told == [[_named("a")], [_named("a", "land/gate")]]


def test_a_waiter_whose_journal_fails_does_not_fail_the_holder() -> None:
    told: list[list[LockHolder]] = []

    def waiting(holders: list[LockHolder]) -> None:
        told.append(holders)
        if len(told) > 1:
            raise OSError("disk full")

    async def scenario() -> None:
        lock = TrackedLock(1)
        done = asyncio.Event()
        async with lock.hold(_named("a"), waiting=lambda _: None, acquired=lambda: None) as held:
            waiter = asyncio.ensure_future(_take(lock, _named("b"), waiting, done))
            await until(lambda: bool(told), "the second waiting")
            held.at("land/gate")
            assert len(told) == 2
            done.set()
        await waiter

    asyncio.run(scenario())


# ------------------------------------------------------------------ dop status

_HOLDER = LockHolder(run_id="20261227-1000-bbbb", task_id="TASK-2", node_id="land/gated-merge")
_RUN = "20261227-1000-aaaa"


def _waiting_run(runs_dir: Path, **overrides: Any) -> EventJournal:
    """A run that completed one step and now waits for `lock: base`."""
    journal = EventJournal(runs_dir / _RUN)
    started = "2026-01-01T00:00:00Z"
    journal.append(RunStartedEvent(run_id=_RUN, workflow="demo", entry="build", only_task="TASK-1", ts=started))
    journal.append(
        NodeStartedEvent(
            node_id="land/base-clean", flow="land", step_id="base-clean", node_type="exec", task_id="TASK-1",
            ts=started,
        )
    )
    journal.append(NodeCompletedEvent(node_id="land/base-clean", task_id="TASK-1"))
    wait = {"kind": "lock", "lock": "base", "holders": [_HOLDER], **overrides}
    journal.append(LockWaitingEvent(node_id="land/gated-merge", task_id="TASK-1", **wait))
    return journal


def _scheduler_state() -> dict[str, Any]:
    return {
        "workflow": "demo",
        "pid": os.getpid(),
        "started_at": utc_now_iso(),
        "lanes": 1,
        "units": {"TASK-1": {"status": "running", "run_id": _RUN, "lane": "lane-TASK-1"}},
    }


def _text(renderable: Any) -> str:
    console = Console(file=io.StringIO(), width=220, color_system=None)
    console.print(renderable)
    return " ".join(console.file.getvalue().split())  # type: ignore[attr-defined]


def _status(runs_dir: Path) -> str:
    return _text(render_status(runs_dir, _scheduler_state()))


def test_status_shows_the_lock_and_its_holder_in_place_of_the_step_time(tmp_path: Path) -> None:
    _waiting_run(tmp_path)
    with run_lock(tmp_path, _RUN):
        text = _status(tmp_path)
    assert "waiting for lock 'base' held by run 20261227-1000-bbbb (TASK-2, land/gated-merge)" in text
    assert "base-clean✓" in text
    assert "· step " not in text
    assert "· waiting " in text


def test_status_shows_a_wait_to_land_with_every_holder(tmp_path: Path) -> None:
    other = LockHolder(run_id="20261227-1000-cccc", task_id="TASK-3")
    _waiting_run(tmp_path, kind="land", lock="main", holders=[_HOLDER, other])
    with run_lock(tmp_path, _RUN):
        text = _status(tmp_path)
    assert "waiting to land on 'main' held by run 20261227-1000-bbbb (TASK-2, land/gated-merge)" in text
    assert "run 20261227-1000-cccc (TASK-3)" in text


def test_status_shows_the_running_node_once_the_lock_is_acquired(tmp_path: Path) -> None:
    journal = _waiting_run(tmp_path)
    journal.append(LockAcquiredEvent(node_id="land/gated-merge", task_id="TASK-1", kind="lock", lock="base"))
    journal.append(
        NodeStartedEvent(
            node_id="land/gated-merge", flow="land", step_id="gated-merge", node_type="exec", task_id="TASK-1"
        )
    )
    with run_lock(tmp_path, _RUN):
        text = _status(tmp_path)
    assert "waiting for" not in text
    assert "gated-merge#1●" in text and "· step " in text


@pytest.mark.parametrize(
    "end",
    [
        RunCompletedEvent(run_id=_RUN, ok=False),
        RunClosedEvent(run_id=_RUN),
        RunStartedEvent(run_id=_RUN, workflow="demo", entry="build", only_task="TASK-1", resumed=True),
    ],
    ids=["completed", "closed", "resumed"],
)
def test_an_ended_or_resumed_run_shows_no_earlier_wait(tmp_path: Path, end: Any) -> None:
    journal = _waiting_run(tmp_path)
    journal.append(end)
    assert journal.reconstruct().lock_wait is None
    with run_lock(tmp_path, _RUN):
        assert "waiting for lock" not in _status(tmp_path)


def test_a_run_no_process_owns_shows_no_wait(tmp_path: Path) -> None:
    _waiting_run(tmp_path)
    assert "waiting for lock" not in _status(tmp_path)
    assert "lock_wait" not in status_json(tmp_path)["units"][0]


def test_the_wait_counts_from_its_start_when_the_holder_changes(tmp_path: Path) -> None:
    journal = _waiting_run(tmp_path, ts="2026-01-01T00:00:00Z")
    other = LockHolder(run_id="20261227-1000-cccc")
    journal.append(
        LockWaitingEvent(node_id="land/gated-merge", task_id="TASK-1", kind="lock", lock="base", holders=[other])
    )
    wait = journal.reconstruct().lock_wait
    assert wait is not None and wait.holders == [other] and wait.since == "2026-01-01T00:00:00Z"


def test_status_json_carries_the_wait_of_a_unit(tmp_path: Path) -> None:
    _waiting_run(tmp_path, ts="2026-01-01T00:00:00Z")
    with run_lock(tmp_path, _RUN):
        [unit] = status_json(tmp_path)["units"]
    assert unit["lock_wait"] == {
        "kind": "lock",
        "lock": "base",
        "node_id": "land/gated-merge",
        "since": "2026-01-01T00:00:00Z",
        "holders": [{"run_id": "20261227-1000-bbbb", "task_id": "TASK-2", "node_id": "land/gated-merge"}],
    }


def test_a_wait_for_a_holder_that_names_no_run_is_told(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slots, "POLL_S", 0.01)
    other = slots.MachineSlots(tmp_path).take("lock", "base", 1, None)
    assert other is not None
    told: list[list[LockHolder]] = []

    async def scenario() -> None:
        done = asyncio.Event()
        lock = TrackedLock(1, shared=(slots.MachineSlots(tmp_path), "base"))
        waiter = asyncio.ensure_future(_take(lock, _named("a"), told.append, done))
        await until(lambda: told, "the wait to be told")
        other.release()
        done.set()
        await waiter

    asyncio.run(scenario())
    assert told == [[]]


def test_a_node_waiting_ends_the_wait_for_a_lock(tmp_path: Path) -> None:
    journal = _waiting_run(tmp_path)
    journal.append(NodeWaitingEvent(node_id="land/gated-merge", task_id="TASK-1", reason="quota"))
    assert journal.reconstruct().lock_wait is None
