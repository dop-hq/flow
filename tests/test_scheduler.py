"""Scheduler: `dop run` without `--only` works through the board in parallel lanes."""

import asyncio
import contextlib
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner
from waits import BOUND_S, until

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeWaitingEvent
from dopflow.moves import MoveUsedEvent, UnitMovedEvent, append_move, moved_tasks, read_moves
from dopflow.protocols import EventCallback, RateWindow, RouteRequest, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler, SchedulerRefused, read_state
from dopflow.schema import AccountSpec, PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider


class FakeHarness:
    supports_subagents = False

    def __init__(self, name: str, handler: Any) -> None:
        self.name = name
        self._handler = handler

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        return await self._handler(req, on_event)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _workflow(*, concurrency: int | None = 2, commit: str = "echo commit {{task.id}}", **extra: Any) -> WorkflowSpec:
    flows: dict[str, Any] = {"build": [{"use": "impl"}, {"use": "commit"}]}
    if concurrency and "scheduler" not in extra:
        extra["scheduler"] = {"concurrency": concurrency}
    return WorkflowSpec.model_validate(
        {
            "name": "sched-demo",
            "entry": "build",
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}}},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}"},
                "commit": {"type": "exec", "cmd": commit},
            },
            "flows": flows,
            **extra,
        }
    )


def _policy(max_concurrent: int | None = 5, wait_min: int = 20) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {"acct": {"harness": "claude", "max_concurrent": max_concurrent, "models": {"session": "opus"}}},
            "routes": {"task": ["acct"]},
            "policy": {"wait_for_reset_up_to_min": wait_min},
        }
    )


class _MirrorTasks(FakeTaskProvider):
    """FakeTaskProvider that mirrors status updates to `path` for CLI `dop plan`/`dop move` hooks."""

    def __init__(self, path: Path, items: list[dict[str, Any]]) -> None:
        super().__init__(items)
        self.path = path
        self._dump()

    def _dump(self) -> None:
        self.path.write_text(
            yaml.safe_dump({"tasks": [t.model_dump(mode="json") for t in self._tasks]}, sort_keys=False),
            encoding="utf-8",
        )

    def claim(self, task_id: str, owner: str) -> bool:
        ok = super().claim(task_id, owner)
        if ok:
            self._dump()
        return ok

    def set_status(self, task_id: str, status: Any, note: str | None = None, owner: str | None = None) -> None:
        super().set_status(task_id, status, note=note, owner=owner)
        self._dump()


def _tasks(path: Path, *tasks: dict[str, Any]) -> _MirrorTasks:
    items = [{"status": "ready", "title": t["id"], **t} for t in tasks]
    return _MirrorTasks(path, items)


async def _ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
    return ExecResult(0, stdout="ok")


class Sessions:
    """Fake claude sessions: count calls per task and the peak of sessions running at once, and
    hold each until `together` of them ran at once."""

    def __init__(
        self, *, delay: float = 0.02, fail: set[str] | None = None, crash: set[str] | None = None, together: int = 1
    ) -> None:
        self.delay = delay
        self.together = together
        self.fail = fail or set()
        self.crash = crash or set()
        self.calls: list[SessionRequest] = []
        self.active = 0
        self.peak = 0
        self.hooks: dict[str, Any] = {}

    async def __call__(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        unit = req.env["DOP_TASK_ID"]
        self.calls.append(req)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if unit in self.hooks:
                await self.hooks[unit](req)
            await until(lambda: self.peak >= self.together, f"{self.together} sessions at once")
            await asyncio.sleep(self.delay)
            if unit in self.crash:
                raise RuntimeError(f"runner crashed on {unit}")
            if unit in self.fail:
                return SessionResult(ok=False, end_kind="error", error=f"impl of {unit} failed")
            (req.cwd / f"{unit}.txt").write_text(unit, encoding="utf-8")
            return SessionResult(ok=True, session_id=f"s-{unit}", text="done", cost_usd=0.01)
        finally:
            self.active -= 1

    def units(self) -> list[str]:
        return [r.env["DOP_TASK_ID"] for r in self.calls]


def _engine(
    wf: WorkflowSpec,
    tmp_path: Path,
    tasks: FakeTaskProvider,
    sessions: Sessions,
    *,
    router: PolicyRouter | None = None,
    workspace: Any = None,
    exec_runner: Any = _ok_exec,
    harness_override: str | None = None,
) -> StepEngine:
    harness = FakeHarness(harness_override or "claude", sessions)
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=router if router is not None else PolicyRouter(_policy()),
        tasks=tasks,
        workspace=workspace or FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: harness,
        exec_runner=exec_runner,
        harness_override=harness_override,
    )


# ------------------------------------------------------------------ #1 lanes and concurrency


def test_runs_every_admitted_unit_on_its_own_lane_at_most_n_at_once(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"}, {"id": "T-4", "status": "todo"})
    sessions = Sessions(together=2)
    engine = _engine(_workflow(concurrency=2), tmp_path, tasks, sessions)
    scheduler = Scheduler(engine, tasks=tasks)
    assert scheduler.lanes() == 2

    outcome = asyncio.run(scheduler.run())

    assert outcome.ok and sorted(u.unit_id for u in outcome.units) == ["T-1", "T-2", "T-3"]
    assert sessions.peak == 2
    assert sorted(sessions.units()) == ["T-1", "T-2", "T-3"]
    assert {r.cwd.name for r in sessions.calls} == {"lane-T-1", "lane-T-2", "lane-T-3"}
    assert len({u.run_id for u in outcome.units}) == 3
    assert [tasks.get_task(t).status for t in ("T-1", "T-2", "T-3", "T-4")] == [
        "in_review",
        "in_review",
        "in_review",
        "todo",
    ]
    assert "intake" in outcome.stop_reason


def test_lanes_follow_accounts_max_concurrent(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    sessions = Sessions()
    engine = _engine(_workflow(concurrency=3), tmp_path, tasks, sessions, router=PolicyRouter(_policy(max_concurrent=1)))
    scheduler = Scheduler(engine, tasks=tasks)
    assert scheduler.lanes() == 1
    assert asyncio.run(scheduler.run()).ok
    assert sessions.peak == 1


def test_no_pool_step_runs_one_unit_at_a_time(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    sessions = Sessions()
    scheduler = Scheduler(_engine(_workflow(concurrency=None), tmp_path, tasks, sessions), tasks=tasks)
    assert scheduler.lanes() == 1
    assert asyncio.run(scheduler.run()).ok
    assert sessions.peak == 1


def test_overlapping_paths_never_run_at_once(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "paths": ["src/a.py"]},
        {"id": "T-3", "paths": ["src/b.py"]},
    )
    sessions = Sessions(together=2)
    assert asyncio.run(Scheduler(_engine(_workflow(concurrency=3), tmp_path, tasks, sessions), tasks=tasks).run()).ok
    assert sessions.units()[:2] == ["T-1", "T-3"]
    assert sessions.peak == 2


def test_units_of_several_tasks_stop_the_scheduler_with_the_reason(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    wf = _workflow(units={"by": "parent"})
    with pytest.raises(SchedulerRefused, match="units.by: parent"):
        asyncio.run(Scheduler(_engine(wf, tmp_path, tasks, Sessions()), tasks=tasks).run())


# ------------------------------------------------------------------ #2 account slots


def test_router_wait_for_release_wakes_a_waiting_lane() -> None:
    router = PolicyRouter(_policy(max_concurrent=1))
    req = RouteRequest(kind="task")

    async def scenario() -> list[str]:
        order: list[str] = []
        first = router.pick(req)
        assert first.account == "acct"
        assert router.pick(req).busy

        async def waiter() -> None:
            await router.wait_for_release()
            order.append("woken")
            assert router.pick(req).account == "acct"

        task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        order.append("release")
        router.release("acct")
        await task
        return order

    assert asyncio.run(scenario()) == ["release", "woken"]
    assert not router.try_reserve("acct")


def test_lane_at_max_concurrent_waits_for_a_slot_instead_of_failing(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    sessions = Sessions()
    router = PolicyRouter(_policy(max_concurrent=1))
    engine = _engine(_workflow(concurrency=None), tmp_path, tasks, sessions, router=router)

    async def three_lanes() -> list[Any]:
        return await asyncio.gather(*(engine.run(only_task=t) for t in ("T-1", "T-2", "T-3")))

    outcomes = asyncio.run(three_lanes())
    assert all(o.ok for o in outcomes), [o.error for o in outcomes]
    assert sessions.peak == 1  # never two lanes on the one slot
    waits = [
        ev
        for o in outcomes
        for ev in EventJournal(o.events_path.parent).read_events()
        if isinstance(ev, NodeWaitingEvent)
    ]
    assert len(waits) == 2 and all("max_concurrent" in w.reason for w in waits)
    assert router.account_statuses()[0].active == 0


# ------------------------------------------------------------------ #3 failing units


def test_a_failing_unit_does_not_stop_the_others(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"}, {"id": "T-4"})
    sessions = Sessions(fail={"T-2"}, crash={"T-3"})
    outcome = asyncio.run(Scheduler(_engine(_workflow(concurrency=1), tmp_path, tasks, sessions), tasks=tasks).run())

    by_unit = {u.unit_id: u for u in outcome.units}
    assert set(by_unit) == {"T-1", "T-2", "T-3", "T-4"}
    assert by_unit["T-1"].ok and by_unit["T-4"].ok
    assert not by_unit["T-2"].ok and "impl of T-2 failed" in (by_unit["T-2"].error or "")
    assert not by_unit["T-3"].ok and "runner crashed" in (by_unit["T-3"].error or "")
    board = tasks
    assert board.get_task("T-2").status == "blocked"  # its declared failure transition
    assert board.get_task("T-4").status == "in_review"
    assert sessions.units().count("T-3") == 1  # not retried in the same scheduler run


# ------------------------------------------------------------------ #5 stop and resume


def test_stops_when_the_intake_admits_nothing(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "status": "todo"})
    outcome = asyncio.run(Scheduler(_engine(_workflow(), tmp_path, tasks, Sessions()), tasks=tasks).run())
    assert outcome.units == [] and "intake" in outcome.stop_reason
    state = read_state(tmp_path / "runs")
    assert state is not None and state["stopped_at"] is not None


def test_interrupted_scheduler_continues_without_repeating_finished_units(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    sessions = Sessions()
    t2_started = asyncio.Event()
    hang = {"T-2": True}

    async def hang_t2(req: SessionRequest) -> None:
        if hang.pop("T-2", False):
            t2_started.set()
            await asyncio.Event().wait()  # until cancelled

    sessions.hooks["T-2"] = hang_t2

    async def interrupted() -> None:
        scheduler = Scheduler(_engine(_workflow(concurrency=1), tmp_path, tasks, sessions), tasks=tasks)
        run = asyncio.create_task(scheduler.run())
        await t2_started.wait()
        run.cancel()  # SIGINT/SIGTERM
        with contextlib.suppress(asyncio.CancelledError):
            await run

    asyncio.run(interrupted())
    state = read_state(tmp_path / "runs")
    assert state is not None and state["units"]["T-2"]["status"] == "interrupted"
    assert sessions.units() == ["T-1", "T-2"]

    # `dop resume`: continues the interrupted unit only
    resumed = asyncio.run(
        Scheduler(_engine(_workflow(concurrency=1), tmp_path, tasks, sessions), tasks=tasks, pick_new=False).run()
    )
    assert [(u.unit_id, u.resumed, u.ok) for u in resumed.units] == [("T-2", True, True)]
    assert tasks.get_task("T-3").status == "ready"

    # `dop run`: picks the rest, finished units are not repeated
    rest = asyncio.run(Scheduler(_engine(_workflow(concurrency=1), tmp_path, tasks, sessions), tasks=tasks).run())
    assert [u.unit_id for u in rest.units] == ["T-3"]
    assert sessions.units() == ["T-1", "T-2", "T-2", "T-3"]


def test_every_account_out_of_quota_stops_after_the_wait_limit(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    router = PolicyRouter(_policy(wait_min=0), clock=lambda: 1000.0)
    router.report_limit("acct", resets_at=5000)
    outcome = asyncio.run(Scheduler(_engine(_workflow(), tmp_path, tasks, Sessions(), router=router), tasks=tasks).run())
    assert outcome.units == [] and "out of quota" in outcome.stop_reason
    assert tasks.get_task("T-1").status == "ready"


def test_a_free_opt_in_account_does_not_hold_off_the_quota_stop(tmp_path: Path, metered_adapter: None) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    policy = _policy(wait_min=0)
    policy.accounts["mt"] = AccountSpec(harness="metered", opt_in=True)
    router = PolicyRouter(policy, clock=lambda: 1000.0)
    router.report_limit("acct", resets_at=5000)
    assert router.block_of("mt") == (False, None, None)
    scheduler = Scheduler(_engine(_workflow(), tmp_path, tasks, Sessions(), router=router), tasks=tasks)
    # counted as a free account, it would start the unit, which then waits for acct's reset
    outcome = asyncio.run(asyncio.wait_for(scheduler.run(), timeout=BOUND_S))
    assert outcome.units == [] and "out of quota" in outcome.stop_reason


def test_waits_for_a_quota_reset_within_the_limit(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    now = [1000.0]
    router = PolicyRouter(_policy(wait_min=20), clock=lambda: now[0])
    router.report_limit("acct", resets_at=1300)
    slept: list[float] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    engine = _engine(_workflow(), tmp_path, tasks, Sessions(), router=router)
    outcome = asyncio.run(Scheduler(engine, tasks=tasks, sleep_fn=fake_sleep).run())
    assert slept == [420.0] and outcome.ok and [u.unit_id for u in outcome.units] == ["T-1"]


# ------------------------------------------------------------------ #6 dop status


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*") if p.is_file()}


def test_status_shows_the_running_scheduler_and_writes_nothing(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml", {"id": "T-1", "title": "First task"}, {"id": "T-3", "dependencies": ["T-1"]}
    )
    runs_dir = tmp_path / "runs"
    sessions = Sessions()
    seen: dict[str, Any] = {}

    async def look(req: SessionRequest) -> None:
        before = _tree(tmp_path)
        seen["res"] = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)])
        seen["unchanged"] = before == _tree(tmp_path)

    sessions.hooks["T-1"] = look
    engine = _engine(_workflow(concurrency=2), tmp_path, tasks, sessions, router=PolicyRouter(_policy(max_concurrent=2)))
    asyncio.run(Scheduler(engine, tasks=tasks).run())

    res = seen["res"]
    assert res.exit_code == 0, res.output
    out = res.output
    assert "Scheduler alive" in out and "running 1" in out and "waiting 1" in out and "done 0" in out
    assert "T-1" in out and "First task" in out and "lane-T-1" in out
    run_id = next(p.name for p in runs_dir.iterdir() if (p / "events.jsonl").is_file())
    assert run_id in out and "impl#1●" in out
    assert "claude:opus" in out and "acct" in out and "cost" in out
    assert "Accounts" in out and "1/2" in out
    assert "Waiting tasks" in out and "T-3" in out and "dependency T-1" in out
    assert "Recent events" in out
    assert seen["unchanged"]

    # once the scheduler stopped, dop status shows the latest run again
    after = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)])
    assert after.exit_code == 0 and "Scheduler alive" not in after.output and "Run:" in after.output


def test_cli_run_without_only_runs_the_scheduler(tmp_path: Path) -> None:
    from dopflow.harnesses import register_harness, unregister_harness

    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"}, {"id": "T-2"})
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow(commit="true").model_dump(mode="json")), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump(_policy().model_dump(mode="json")), encoding="utf-8")
    sessions = Sessions()
    register_harness("claude", lambda: FakeHarness("claude", sessions))
    try:
        args = ["--policy", str(pol_file), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")]
        res = CliRunner().invoke(app, ["run", str(wf_file), *args])
        assert res.exit_code == 0, res.output
        assert "T-1: completed" in res.output and "T-2: completed" in res.output
        assert "scheduler stopped" in res.output
        again = CliRunner().invoke(app, ["resume", str(wf_file), *args])
        assert again.exit_code == 0, again.output
    finally:
        unregister_harness("claude")
    assert sorted(sessions.units()) == ["T-1", "T-2"]


def test_status_redraws_on_a_terminal_until_the_scheduler_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import os

    from rich.console import Console

    from dopflow import cli

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    state = {"pid": os.getpid(), "workflow": "w", "started_at": "2026-12-09T10:00:00Z", "stopped_at": None, "units": {}}
    (runs_dir / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")
    sleeps: list[float] = []

    def fake_sleep(s: float) -> None:
        sleeps.append(s)
        if len(sleeps) == 2:  # the scheduler stops after the second redraw
            (runs_dir / "scheduler.json").write_text(json.dumps({**state, "stopped_at": "x"}), encoding="utf-8")

    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, force_terminal=True, width=120))
    monkeypatch.setattr(cli.time, "sleep", fake_sleep)
    cli.status(runs_dir=runs_dir)
    assert sleeps == [2, 2]
    text = out.getvalue()
    assert "Scheduler" in text
    # the live view runs on the alternate screen and the last frame is printed once after leaving it
    enter, leave = "\x1b[?1049h", "\x1b[?1049l"
    assert enter in text and leave in text
    assert "Scheduler" in text[text.rindex(leave) :]


def test_status_prints_the_last_frame_after_ctrl_c(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import os

    from rich.console import Console

    from dopflow import cli

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    state = {"pid": os.getpid(), "workflow": "w", "started_at": "2026-12-09T10:00:00Z", "stopped_at": None, "units": {}}
    (runs_dir / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")

    def interrupt(s: float) -> None:
        raise KeyboardInterrupt

    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, force_terminal=True, width=120))
    monkeypatch.setattr(cli.time, "sleep", interrupt)
    cli.status(runs_dir=runs_dir)
    text = out.getvalue()
    leave = "\x1b[?1049l"
    assert leave in text and "alive" in text[text.rindex(leave) :]


def test_status_without_a_terminal_prints_one_frame(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import os

    from rich.console import Console

    from dopflow import cli

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    state = {"pid": os.getpid(), "workflow": "w", "started_at": "2026-12-09T10:00:00Z", "stopped_at": None, "units": {}}
    (runs_dir / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, force_terminal=False, width=120))
    cli.status(runs_dir=runs_dir)
    text = out.getvalue()
    assert text.count("Scheduler alive") == 1 and "\x1b[" not in text


def test_board_in_progress_task_holds_back_overlapping_paths(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-0", "status": "in_progress", "paths": ["src/a.py"]},
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "paths": ["src/b.py"]},
    )
    sessions = Sessions()
    outcome = asyncio.run(Scheduler(_engine(_workflow(concurrency=2), tmp_path, tasks, sessions), tasks=tasks).run())
    assert [u.unit_id for u in outcome.units] == ["T-2"]
    assert sessions.units() == ["T-2"]
    assert tasks.get_task("T-1").status == "ready"


# ------------------------------------------------------------------ scheduler.concurrency


def test_scheduler_concurrency_runs_that_many_units_at_once_without_a_pool_step(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"}, {"id": "T-4"})
    sessions = Sessions(together=3)
    wf = _workflow(concurrency=None, scheduler={"concurrency": 3})
    scheduler = Scheduler(_engine(wf, tmp_path, tasks, sessions), tasks=tasks)
    assert scheduler.lanes() == 3
    assert asyncio.run(scheduler.run()).ok
    assert sessions.peak == 3


def test_scheduler_concurrency_is_capped_by_the_accounts_max_concurrent(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    sessions = Sessions(together=2)
    wf = _workflow(concurrency=None, scheduler={"concurrency": 3})
    engine = _engine(wf, tmp_path, tasks, sessions, router=PolicyRouter(_policy(max_concurrent=2)))
    scheduler = Scheduler(engine, tasks=tasks)
    assert scheduler.lanes() == 2
    assert asyncio.run(scheduler.run()).ok
    assert sessions.peak == 2


def test_without_scheduler_concurrency_the_scheduler_runs_one_unit_at_once() -> None:
    n, source = _workflow(concurrency=None).lane_count()
    assert n == 1 and source.startswith("default")
    assert _workflow(concurrency=None, scheduler={"concurrency": 4}).lane_count() == (4, "scheduler.concurrency")


@pytest.mark.parametrize("value", [0, -1])
def test_validate_rejects_scheduler_concurrency_below_one(tmp_path: Path, value: int) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="concurrency"):
        _workflow(scheduler={"concurrency": value})
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {
                "name": "w",
                "scheduler": {"concurrency": value},
                "modules": {"commit": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"use": "commit"}]},
            }
        ),
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf_file)], env={"COLUMNS": "200"})
    assert res.exit_code == 1
    assert "concurrency" in res.output


def test_plan_names_the_lane_count_and_its_source(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"})
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(yaml.safe_dump(_policy(max_concurrent=2).model_dump(mode="json")), encoding="utf-8")

    def plan(scheduler: dict[str, Any], *extra: str) -> str:
        wf_file = tmp_path / "workflow.yaml"
        data = _workflow(concurrency=None).model_dump(mode="json", exclude_none=True)
        data["scheduler"] = scheduler
        wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
        res = CliRunner().invoke(
            app,
            ["plan", str(wf_file), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r"), *extra],
            env={"COLUMNS": "200"},
        )
        assert res.exit_code == 0, res.output
        return res.output

    assert "Lanes: 3 (scheduler.concurrency)" in plan({"concurrency": 3})
    assert "Lanes: 1 (default" in plan({})
    capped = plan({"concurrency": 3}, "--policy", str(policy_file))
    assert "Lanes: 2 (scheduler.concurrency 3, capped by the accounts' combined max_concurrent 2)" in capped


def test_dopflow_yaml_sets_its_lanes_through_pool_concurrency() -> None:
    from dopflow.schema import load_workflow

    wf = load_workflow(Path(__file__).resolve().parents[1] / "dopflow.yaml")
    assert wf.is_wave and wf.scheduler.concurrency is None
    pools = wf.wave_pools()
    assert pools and all((pool.concurrency or 1) >= 1 for _, pool in pools)
    res = CliRunner().invoke(app, ["validate", str(Path(__file__).resolve().parents[1] / "dopflow.yaml")])
    assert res.exit_code == 0, res.output


def test_harness_override_caps_lanes_by_matching_accounts_max_concurrent(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    sessions = Sessions(together=2)
    wf = _workflow(concurrency=None, scheduler={"concurrency": 3})
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "claude-a": {"harness": "claude", "max_concurrent": 1, "models": {"session": "opus"}},
                "claude-b": {"harness": "claude", "max_concurrent": 1, "models": {"session": "opus"}},
                "agy-main": {"harness": "agy", "max_concurrent": 4, "models": {"session": "gemini"}},
            },
            "routes": {"task": ["claude-a", "claude-b", "agy-main"]},
        }
    )
    engine = _engine(wf, tmp_path, tasks, sessions, router=PolicyRouter(policy), harness_override="claude")
    scheduler = Scheduler(engine, tasks=tasks)
    assert scheduler.lanes() == 2
    assert asyncio.run(scheduler.run()).ok
    assert sessions.peak == 2

    # When any matching account omits max_concurrent, the override stays uncapped.
    uncapped_policy = PolicySpec.model_validate(
        {
            "accounts": {
                "claude-a": {"harness": "claude", "max_concurrent": 1, "models": {"session": "opus"}},
                "claude-b": {"harness": "claude", "max_concurrent": None, "models": {"session": "opus"}},
            },
            "routes": {"task": ["claude-a", "claude-b"]},
        }
    )
    engine_uncapped = _engine(
        wf, tmp_path / "uncapped", tasks, Sessions(), router=PolicyRouter(uncapped_policy), harness_override="claude"
    )
    assert Scheduler(engine_uncapped, tasks=tasks).lanes() == 3


def test_harness_override_without_matching_account_stays_uncapped(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    sessions = Sessions(together=3)
    wf = _workflow(concurrency=None, scheduler={"concurrency": 3})
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "claude-sub": {"harness": "claude", "max_concurrent": 1, "models": {"session": "opus"}},
                "agy-main": {"harness": "agy", "max_concurrent": 1, "models": {"session": "gemini"}},
            },
            "routes": {"task": ["claude-sub", "agy-main"]},
        }
    )
    engine = _engine(wf, tmp_path, tasks, sessions, router=PolicyRouter(policy), harness_override="metered")
    scheduler = Scheduler(engine, tasks=tasks)
    assert scheduler.lanes() == 3
    assert asyncio.run(scheduler.run()).ok
    assert sessions.peak == 3


def test_plan_with_harness_override_shows_capped_lanes_and_source(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"})
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "claude-sub": {"harness": "claude", "max_concurrent": 2, "models": {"session": "opus"}},
                "agy-main": {"harness": "agy", "max_concurrent": 4, "models": {"session": "gemini"}},
            },
            "routes": {"task": ["claude-sub", "agy-main"]},
        }
    )
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(yaml.safe_dump(policy.model_dump(mode="json")), encoding="utf-8")

    wf_file = tmp_path / "workflow.yaml"
    data = _workflow(concurrency=None, scheduler={"concurrency": 3}).model_dump(mode="json", exclude_none=True)
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    def plan(*extra: str) -> str:
        res = CliRunner().invoke(
            app,
            [
                "plan",
                str(wf_file),
                "--tasks",
                str(tasks_file),
                "--repo",
                str(tmp_path),
                "--runs-dir",
                str(tmp_path / "r"),
                "--policy",
                str(policy_file),
                *extra,
            ],
            env={"COLUMNS": "200"},
        )
        assert res.exit_code == 0, res.output
        return res.output

    assert "Lanes: 3 (scheduler.concurrency)" in plan()
    assert (
        "Lanes: 2 (scheduler.concurrency 3, capped by the claude accounts' combined max_concurrent 2)"
        in plan("--harness", "claude")
    )
    assert "Lanes: 3 (scheduler.concurrency)" in plan("--harness", "metered")


def test_state_lists_every_admitted_task_that_waits_while_every_lane_is_taken(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "paths": ["src/b.py"]},
        {"id": "T-3", "paths": ["src/a.py"]},
        {"id": "T-4", "dependencies": ["T-1"]},
        {"id": "T-5", "paths": ["src/c.py"]},
    )
    runs_dir = tmp_path / "runs"
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {"name": "t", "modules": {"gate": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "gate"}]}}
        ),
        encoding="utf-8",
    )
    sessions = Sessions()
    seen: dict[str, Any] = {}

    async def look(req: SessionRequest) -> None:
        seen["state"] = read_state(runs_dir)
        env = {"COLUMNS": "200"}
        seen["status"] = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)], env=env)
        seen["plan"] = CliRunner().invoke(
            app,
            ["plan", str(wf_file), "--tasks", str(tasks.path), "--repo", str(tmp_path), "--runs-dir", str(runs_dir)],
            env=env,
        )

    sessions.hooks["T-1"] = look
    engine = _engine(_workflow(concurrency=1), tmp_path, tasks, sessions, router=PolicyRouter(_policy(max_concurrent=1)))
    asyncio.run(Scheduler(engine, tasks=tasks).run())

    full = "every lane is taken (1 of 1)"
    expected = [
        ("T-2", full),
        ("T-3", "path src/a.py overlaps src/a.py of running task T-1"),
        ("T-4", "dependency T-1 is in_progress, not done"),
        ("T-5", full),
    ]
    assert [(w["id"], w["reason"]) for w in seen["state"]["waiting"]] == expected

    status, plan = seen["status"], seen["plan"]
    assert status.exit_code == 0, status.output
    assert plan.exit_code == 0, plan.output
    assert "waiting 4" in status.output
    previewed = [
        ("T-2", "waits: no free slot"),
        ("T-3", "path src/a.py overlaps src/a.py of in-progress task T-1"),
        ("T-4", "dependency T-1 is in_progress, not done"),
        ("T-5", "waits: no free slot"),
    ]
    plan_lines = plan.output.splitlines()
    start = plan_lines.index("Admitted, would wait:") + 1
    assert [line.strip() for line in plan_lines[start : start + 4]] == [f"{t}: {r}" for t, r in previewed]
    assert "Admitted, would start first:" not in plan.output
    for task_id, reason in expected:
        assert any(task_id in line and reason in line for line in status.output.splitlines())


def test_plan_leaves_out_the_tasks_a_live_scheduler_already_ran(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    runs_dir = tmp_path / "runs"
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {"name": "t", "modules": {"gate": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "gate"}]}}
        ),
        encoding="utf-8",
    )
    sessions = Sessions(fail={"T-1"})
    seen: dict[str, Any] = {}

    async def look(req: SessionRequest) -> None:
        # T-1 failed and went back to an intake status; this scheduler does not pick it again
        board = yaml.safe_load(tasks.path.read_text(encoding="utf-8"))
        for t in board["tasks"]:
            if t["id"] == "T-1":
                t["status"] = "ready"
        tasks.path.write_text(yaml.safe_dump(board), encoding="utf-8")
        seen["state"] = read_state(runs_dir)
        seen["plan"] = CliRunner().invoke(
            app,
            ["plan", str(wf_file), "--tasks", str(tasks.path), "--repo", str(tmp_path), "--runs-dir", str(runs_dir)],
            env={"COLUMNS": "200"},
        )

    sessions.hooks["T-2"] = look
    engine = _engine(_workflow(concurrency=1), tmp_path, tasks, sessions, router=PolicyRouter(_policy(max_concurrent=1)))
    asyncio.run(Scheduler(engine, tasks=tasks).run())

    assert [(w["id"], w["reason"]) for w in seen["state"]["waiting"]] == [("T-3", "every lane is taken (1 of 1)")]
    plan = seen["plan"]
    assert plan.exit_code == 0, plan.output
    lines = plan.output.splitlines()
    start = lines.index("Admitted, would wait:") + 1
    assert [line.strip() for line in lines[start:] if line.startswith("  T-")][:1] == ["T-3: waits: no free slot"]
    assert "T-1" not in plan.output.split("Admitted, would wait:")[1].split("\n\n")[0]
    assert "Admitted, would start first:" not in plan.output


# ------------------------------------------------------------------ dop move


def test_scheduler_starts_a_moved_unit_beside_the_one_it_overlaps(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-0", "status": "in_progress", "paths": ["src/a.py"]},
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "paths": ["src/a.py"]},
    )
    append_move(tmp_path / "runs", UnitMovedEvent(task_id="T-2"))
    sessions = Sessions()
    assert asyncio.run(Scheduler(_engine(_workflow(concurrency=2), tmp_path, tasks, sessions), tasks=tasks).run()).ok
    # T-2 starts beside T-0 despite src/a.py; T-1, not moved, still waits for both
    assert sessions.units() == ["T-2"]
    assert tasks.get_task("T-1").status == "ready"
    assert [type(ev).__name__ for ev in read_moves(tmp_path / "runs")] == ["UnitMovedEvent", "MoveUsedEvent"]
    assert moved_tasks(tmp_path / "runs") == set()


def test_a_running_scheduler_picks_up_a_move_on_its_free_lane(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "paths": ["src/a.py"]}, {"id": "T-2", "paths": ["src/a.py"]})
    sessions = Sessions()
    runs = tmp_path / "runs"
    t2_started = asyncio.Event()
    wf = tmp_path / "cli-workflow.yaml"
    wf.write_text(
        yaml.safe_dump({"name": "t", "modules": {"gate": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "gate"}]}}),
        encoding="utf-8",
    )

    async def t1_runs(req: SessionRequest) -> None:
        # while T-1 runs, the author moves T-2; T-1 ends only once T-2 has started beside it
        res = CliRunner().invoke(
            app,
            ["move", "T-2", "--workflow", str(wf), "--tasks", str(tasks.path), "--runs-dir", str(runs)],
        )
        assert res.exit_code == 0, res.output
        await asyncio.wait_for(t2_started.wait(), BOUND_S)

    async def t2_runs(req: SessionRequest) -> None:
        t2_started.set()

    sessions.hooks = {"T-1": t1_runs, "T-2": t2_runs}
    sched = Scheduler(_engine(_workflow(concurrency=2), tmp_path, tasks, sessions), tasks=tasks, move_poll_s=0.01)
    assert asyncio.run(sched.run()).ok
    assert sessions.units() == ["T-1", "T-2"]
    assert sessions.peak == 2



def test_a_run_started_with_only_spends_the_move(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "paths": ["src/a.py"]})
    runs = tmp_path / "runs"
    append_move(runs, UnitMovedEvent(task_id="T-1", status="ready"))
    outcome = asyncio.run(_engine(_workflow(concurrency=None), tmp_path, tasks, Sessions()).run(only_task="T-1"))
    assert outcome.ok
    used = read_moves(runs)[-1]
    assert isinstance(used, MoveUsedEvent) and used.task_id == "T-1" and used.run_id == outcome.run_id
    assert moved_tasks(runs) == set()


def test_a_move_whose_task_left_waiting_is_spent_and_not_revived_by_a_reopen(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-0", "status": "in_progress", "paths": ["src/a.py"]},
        {"id": "T-1", "status": "done", "paths": ["src/a.py"]},
    )
    runs = tmp_path / "runs"
    append_move(runs, UnitMovedEvent(task_id="T-1", status="ready"))  # moved, then finished by hand
    sessions = Sessions()
    assert asyncio.run(Scheduler(_engine(_workflow(concurrency=2), tmp_path, tasks, sessions), tasks=tasks).run()).ok
    used = read_moves(runs)[-1]
    assert isinstance(used, MoveUsedEvent) and used.reason == "the task is done, moved while ready"

    reopened = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-0", "status": "in_progress", "paths": ["src/a.py"]},
        {"id": "T-1", "status": "ready", "paths": ["src/a.py"]},
    )
    (tmp_path / "runs" / "scheduler.json").unlink()
    assert asyncio.run(Scheduler(_engine(_workflow(concurrency=2), tmp_path, reopened, sessions), tasks=reopened).run()).ok
    assert sessions.units() == []


# ------------------------------------------------------------------ --concurrency


def test_cli_run_concurrency_overrides_scheduler_concurrency_and_respects_accounts_cap(tmp_path: Path) -> None:
    from dopflow.harnesses import register_harness, unregister_harness

    wf_file = tmp_path / "workflow.yaml"
    wf_data = _workflow(concurrency=None, commit="true", scheduler={"concurrency": 3}).model_dump(
        mode="json", exclude_none=True
    )
    wf_file.write_text(yaml.safe_dump(wf_data), encoding="utf-8")

    # --concurrency 1 runs one unit at a time although the workflow sets scheduler.concurrency: 3
    tasks_one = tmp_path / "tasks-one.yaml"
    _tasks(tasks_one, {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    pol_four = tmp_path / "policy-four.yaml"
    pol_four.write_text(yaml.safe_dump(_policy(max_concurrent=4).model_dump(mode="json")), encoding="utf-8")
    sessions_one = Sessions(delay=0.05)
    register_harness("claude", lambda: FakeHarness("claude", sessions_one))
    try:
        res = CliRunner().invoke(
            app,
            [
                "run",
                str(wf_file),
                "--concurrency",
                "1",
                "--policy",
                str(pol_four),
                "--tasks",
                str(tasks_one),
                "--repo",
                str(tmp_path),
                "--runs-dir",
                str(tmp_path / "runs-one"),
            ],
        )
        assert res.exit_code == 0, res.output
    finally:
        unregister_harness("claude")
    assert sorted(sessions_one.units()) == ["T-1", "T-2", "T-3"]
    assert sessions_one.peak == 1

    # the accounts' combined max_concurrent still caps --concurrency
    tasks_cap = tmp_path / "tasks-cap.yaml"
    _tasks(tasks_cap, {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    pol_two = tmp_path / "policy-two.yaml"
    pol_two.write_text(yaml.safe_dump(_policy(max_concurrent=2).model_dump(mode="json")), encoding="utf-8")
    sessions_cap = Sessions(together=2)
    register_harness("claude", lambda: FakeHarness("claude", sessions_cap))
    try:
        res = CliRunner().invoke(
            app,
            [
                "run",
                str(wf_file),
                "--concurrency",
                "4",
                "--policy",
                str(pol_two),
                "--tasks",
                str(tasks_cap),
                "--repo",
                str(tmp_path),
                "--runs-dir",
                str(tmp_path / "runs-cap"),
            ],
        )
        assert res.exit_code == 0, res.output
    finally:
        unregister_harness("claude")
    assert sorted(sessions_cap.units()) == ["T-1", "T-2", "T-3"]
    assert sessions_cap.peak == 2


def test_plan_with_concurrency_shows_effective_lane_count_and_cli_source(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"})
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "claude-sub": {"harness": "claude", "max_concurrent": 2, "models": {"session": "opus"}},
                "agy-main": {"harness": "agy", "max_concurrent": 4, "models": {"session": "gemini"}},
            },
            "routes": {"task": ["claude-sub", "agy-main"]},
        }
    )
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(yaml.safe_dump(policy.model_dump(mode="json")), encoding="utf-8")
    wf_file = tmp_path / "workflow.yaml"
    data = _workflow(concurrency=None, scheduler={"concurrency": 3}).model_dump(mode="json", exclude_none=True)
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    def plan(*extra: str) -> str:
        res = CliRunner().invoke(
            app,
            [
                "plan",
                str(wf_file),
                "--tasks",
                str(tasks_file),
                "--repo",
                str(tmp_path),
                "--runs-dir",
                str(tmp_path / "r"),
                *extra,
            ],
            env={"COLUMNS": "200"},
        )
        assert res.exit_code == 0, res.output
        return res.output

    assert "Lanes: 1 (--concurrency)" in plan("--concurrency", "1")
    assert (
        "Lanes: 6 (--concurrency 8, capped by the accounts' combined max_concurrent 6)"
        in plan("--concurrency", "8", "--policy", str(policy_file))
    )
    assert (
        "Lanes: 2 (--concurrency 4, capped by the claude accounts' combined max_concurrent 2)"
        in plan("--concurrency", "4", "--policy", str(policy_file), "--harness", "claude")
    )


@pytest.mark.parametrize("command", ["run", "plan", "resume"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_cli_concurrency_below_one_fails_with_clear_error(tmp_path: Path, command: str, value: str) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(_workflow(concurrency=None, scheduler={"concurrency": 3}).model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, [command, str(wf_file), "--concurrency", value], env={"COLUMNS": "200"})
    assert res.exit_code != 0
    plain = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    assert "--concurrency" in plain
    assert "greater than or equal to 1" in plain or "x>=1" in plain


def test_lane_count_and_scheduler_reject_concurrency_below_one(tmp_path: Path) -> None:
    from dopflow.scheduler import lane_count

    wf = _workflow(concurrency=None, scheduler={"concurrency": 3})
    with pytest.raises(ValueError, match="concurrency"):
        lane_count(wf, None, concurrency=0)
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    with pytest.raises(ValueError, match="concurrency"):
        Scheduler(_engine(wf, tmp_path, tasks, Sessions()), tasks=tasks, concurrency=0)


@pytest.mark.parametrize("command", ["run", "resume"])
def test_detached_run_and_resume_forward_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(_workflow(concurrency=None, scheduler={"concurrency": 3}).model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"})
    argvs: list[list[str]] = []

    class FakeProc:
        pid = 1

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], **_: Any) -> FakeProc:
        argvs.append(argv)
        return FakeProc()

    monkeypatch.setattr("dopflow.cli.subprocess.Popen", popen)
    res = CliRunner().invoke(
        app,
        [
            command,
            str(wf_file),
            "--detach",
            "--concurrency",
            "1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(tmp_path / "runs"),
            "--harness",
            "claude",
        ],
    )
    assert res.exit_code == 0, res.output
    assert argvs and "--concurrency" in argvs[0]
    assert argvs[0][argvs[0].index("--concurrency") + 1] == "1"


def test_render_status_shows_token_breakdown_alongside_cost(tmp_path: Path) -> None:
    import io
    import os

    from rich.console import Console

    from dopflow.journal import NodeCompletedEvent, NodeStartedEvent, RunStartedEvent
    from dopflow.protocols import TokenUsage
    from dopflow.scheduler import render_status

    runs_dir = tmp_path / "runs"

    def _render_lane(run_id: str, usage: TokenUsage | None) -> str:
        j = EventJournal(runs_dir / run_id)
        j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))
        j.append(
            NodeStartedEvent(
                node_id="build/impl",
                flow="build",
                step_id="impl",
                node_type="agent",
                task_id="T-1",
                account="claude-sub",
                harness="claude",
                model="opus",
            )
        )
        j.append(
            NodeCompletedEvent(
                node_id="build/impl",
                task_id="T-1",
                tokens=100,
                cost_usd=0.1234,
                usage=usage,
            )
        )
        state = {
            "pid": os.getpid(),
            "started_at": "2026-12-15T18:00:00+00:00",
            "units": {
                "T-1": {
                    "status": "running",
                    "run_id": run_id,
                    "title": "Demo",
                    "lane": "lane-T-1",
                }
            },
        }
        buf = io.StringIO()
        Console(file=buf, width=200).print(render_status(runs_dir, state))
        return buf.getvalue()

    with_cache_w = _render_lane(
        "run-cw", TokenUsage(input=12_300, output=4_500, cache_read=1_200_000, cache_write=50_000)
    )
    assert "cost $0.1234 · r 12.3k / w 4.5k · cache r 1.2M / w 50.0k" in with_cache_w

    without_cache_w = _render_lane(
        "run-no-cw", TokenUsage(input=23_500, output=2_500, thinking=1_700, cache_read=46_900, cache_write=0)
    )
    assert "cost $0.1234 · r 23.5k / w 2.5k · cache r 46.9k" in without_cache_w
    assert "/ w 0" not in without_cache_w

    no_usage = _render_lane("run-none", None)
    assert "cost $0.1234" in no_usage
    assert "cache r" not in no_usage
