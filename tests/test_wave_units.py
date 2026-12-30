"""A unit of several tasks (`units.by: parent` or `label`) runs in a wave: the pool's flow once per
task, in dependency order, on one unit lane; `land_per` decides whether it lands once or per task,
and a task whose pass fails or parks stops the unit."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_wave import (
    Execs,
    FakeHarness,
    _data,
    _engine,
    _events,
    _tasks,
    _transitions,
    _unit_runs,
    _wave,
)

from dopflow.engine import ExecResult, StepEngine, WaveRefused
from dopflow.journal import (
    BoardTransitionEvent,
    LandSkippedEvent,
    PassEndedEvent,
    PoolStartedEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunEndedEvent,
    close_run,
    kept_lane_tasks,
)
from dopflow.schema import WorkflowSpec

pytestmark = pytest.mark.usefixtures("pool_order")


def _unit_data(*, land_per: str | None = None, by: str = "parent") -> dict[str, Any]:
    data = _data()
    data["units"] = {"by": by, **({"label_prefix": "unit:"} if by == "label" else {})}
    data["modules"]["impl"]["prompt"] = "Implement {{task.id}} of {{unit.id}}"
    data["modules"]["commit"]["cmd"] = "commit {{task.id}} unit={{unit.id}} tasks={{unit.tasks}}"
    data["modules"]["merge"]["cmd"] = "merge {{lane.branch}}"
    pool: dict[str, Any] = {"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"}
    if land_per is not None:
        pool["land_per"] = land_per
    data["flows"]["build"] = [pool]
    return data


def _board(tmp_path: Path) -> Any:
    # P-1 is listed after P-2, which depends on it: the pass order follows the dependency
    return _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-2", "parent_id": "P", "dependencies": ["T-1"]},
        {"id": "T-1", "parent_id": "P"},
        {"id": "T-3", "parent_id": "P", "dependencies": ["T-2"]},
        {"id": "S-1"},
    )


def _lane(tmp_path: Path, unit: str) -> Path:
    return tmp_path / "lanes" / f"lane-{unit}"


def _status(tasks: Any) -> dict[str, str]:
    return {t.id: t.status for t in tasks.list_tasks()}


def test_a_unit_of_several_tasks_runs_the_pool_flow_once_per_task_in_order_on_one_lane(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    harness, execs = FakeHarness(), Execs()
    wf = WorkflowSpec.model_validate(_unit_data())
    outcome = _wave(_engine(wf, tmp_path, tasks, harness, execs))

    assert outcome.ok and outcome.landed, outcome.error
    started = next(e for e in _events(outcome.events_path) if isinstance(e, RunStartedEvent))
    assert started.wave_units == ["P", "S-1"]
    assert started.wave_unit_tasks == {"P": ["T-1", "T-2", "T-3"]}
    pool = next(e for e in _events(outcome.events_path) if isinstance(e, PoolStartedEvent))
    assert pool.units == ["P", "S-1"] and pool.unit_tasks == {"P": ["T-1", "T-2", "T-3"]}
    # one session per task, in dependency order, all on the unit lane
    assert [t for t in harness.tasks() if t != "S-1"] == ["T-1", "T-2", "T-3"]
    assert {r.cwd for r in harness.calls if r.env["DOP_TASK_ID"] != "S-1"} == {_lane(tmp_path, "P")}
    # task.* is the pass's task, unit.* the whole unit
    commits = [c for c, p in execs.calls if c.startswith("commit T-")]
    assert commits == [f"commit T-{n} unit=P tasks='[\"T-1\", \"T-2\", \"T-3\"]'" for n in (1, 2, 3)]
    assert ("commit S-1 unit=S-1 tasks='[\"S-1\"]'", _lane(tmp_path, "S-1")) in execs.calls
    # one unit run for the unit, whose journal holds all three passes
    runs = _unit_runs(outcome)
    assert sorted(runs) == ["P", "S-1"]
    unit_started = next(e for e in runs["P"].read_events() if isinstance(e, RunStartedEvent))
    assert unit_started.only_task == "P" and unit_started.unit_tasks == ["T-1", "T-2", "T-3"]
    assert runs["P"].reconstruct().passed_tasks == ["T-1", "T-2", "T-3"]
    assert {u.unit_id: u.landed for u in outcome.units} == {"P": True, "S-1": True}
    # the wave lands every task of the unit
    assert _status(tasks) == {"T-1": "done", "T-2": "done", "T-3": "done", "S-1": "done"}


def _lane_steps(execs: Execs, lane: Path) -> list[str]:
    """The commits (with their task) and merges that ran on `lane`, in order."""
    return [
        " ".join(c.split(" ")[:2]) if c.startswith("commit") else "merge"
        for c, p in execs.calls
        if p == lane and c.startswith(("commit", "merge"))
    ]


def _merges_of(execs: Execs, lane: Path) -> list[str]:
    return [c for c, p in execs.calls if c.startswith("merge") and p == lane]


def test_land_per_unit_lands_the_unit_once_after_its_last_task(tmp_path: Path) -> None:
    execs = Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_unit_data()), tmp_path, _board(tmp_path), FakeHarness(), execs))
    assert outcome.ok, outcome.error
    lane = _lane(tmp_path, "P")
    assert _lane_steps(execs, lane) == ["commit T-1", "commit T-2", "commit T-3", "merge"]
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.landed and unit.landed_tasks == ["T-1", "T-2", "T-3"]


def test_land_per_task_lands_the_unit_after_each_pass(tmp_path: Path) -> None:
    execs = Execs()
    wf = WorkflowSpec.model_validate(_unit_data(land_per="task"))
    outcome = _wave(_engine(wf, tmp_path, _board(tmp_path), FakeHarness(), execs))
    assert outcome.ok and outcome.landed, outcome.error
    lane = _lane(tmp_path, "P")
    assert _lane_steps(execs, lane) == ["commit T-1", "merge", "commit T-2", "merge", "commit T-3", "merge"]
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.landed and unit.landed_tasks == ["T-1", "T-2", "T-3"]


def test_a_failing_task_stops_its_unit_no_later_task_starts_and_nothing_lands(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    harness, execs = FakeHarness(fail={"T-2"}), Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_unit_data()), tmp_path, tasks, harness, execs))

    assert sorted(t for t in harness.tasks() if t != "S-1") == ["T-1", "T-2"]  # T-3 never started
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert not unit.landed and unit.status == "failed" and "impl of T-2 failed" in (unit.error or "")
    assert _merges_of(execs, _lane(tmp_path, "P")) == []
    assert _lane(tmp_path, "P").exists()  # the lane stays
    journal = _unit_runs(outcome)["P"]
    state = journal.reconstruct()
    assert state.status == "failed" and state.passed_tasks == ["T-1"]
    transitions = [(e.task_id, e.task_event) for e in journal.read_events() if isinstance(e, BoardTransitionEvent)]
    assert transitions == [("T-1", "start"), ("T-1", "success"), ("T-2", "start"), ("T-2", "failure")]
    status = _status(tasks)
    assert status["T-1"] == "in_review" and status["T-2"] == "blocked" and status["T-3"] == "ready"
    # the unit that did not fail still landed
    assert status["S-1"] == "done"
    ended = {e.unit: e for e in _events(outcome.events_path) if isinstance(e, UnitRunEndedEvent)}
    assert ended["P"].landed is False and ended["P"].landed_tasks == []


def test_a_failing_task_with_land_per_task_keeps_the_tasks_that_landed_before_it(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    harness, execs = FakeHarness(fail={"T-2"}), Execs()
    wf = WorkflowSpec.model_validate(_unit_data(land_per="task"))
    outcome = _wave(_engine(wf, tmp_path, tasks, harness, execs))

    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert not unit.landed and unit.landed_tasks == ["T-1"]
    assert len(_merges_of(execs, _lane(tmp_path, "P"))) == 1  # only T-1 landed on the wave lane
    # T-1 reached the wave lane, so the wave's landing makes it done; T-2 and T-3 did not land
    status = _status(tasks)
    assert status["T-1"] == "done" and status["T-2"] == "blocked" and status["T-3"] == "ready"
    assert _lane(tmp_path, "P").exists()


class ParkExecs(Execs):
    """`commit` of the task in `park` delivers `task.park`."""

    def __init__(self, park: str) -> None:
        super().__init__()
        self.park = park

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd.startswith(f"commit {self.park} "):
            self.calls.append((cmd, cwd))
            return ExecResult(0, stdout=json.dumps({"task.park": {"reason": "which API?", "kind": "question"}}))
        return await super().__call__(cmd, cwd, env, **kw)


def test_a_parked_task_stops_its_unit_and_the_unit_does_not_land(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    data = _unit_data()
    data["modules"]["commit"]["outputs"] = ["task.park"]
    data["tasks"]["transitions"]["parked"] = {"to": "blocked"}
    harness, execs = FakeHarness(), ParkExecs("T-2")
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, harness, execs))

    assert sorted(t for t in harness.tasks() if t != "S-1") == ["T-1", "T-2"]
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert not unit.landed and unit.status == "parked"
    assert _merges_of(execs, _lane(tmp_path, "P")) == [] and _lane(tmp_path, "P").exists()
    completed = next(e for e in _unit_runs(outcome)["P"].read_events() if isinstance(e, RunCompletedEvent))
    assert completed.park is not None and completed.park.reason == "which API?"
    assert _status(tasks)["T-3"] == "ready"


def test_a_later_wave_continues_a_stopped_unit_on_its_kept_lane(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    wf = WorkflowSpec.model_validate(_unit_data())
    first = _wave(_engine(wf, tmp_path, tasks, FakeHarness(fail={"T-2"}), Execs()))
    assert not next(u for u in first.units if u.unit_id == "P").landed

    # a person fixes T-2 and sets it ready again; T-1 waits in review on the kept lane
    tasks.set_status("T-2", "ready")
    tasks.set_status("S-1", "todo")
    harness, execs = FakeHarness(), Execs()
    second = _wave(_engine(wf, tmp_path, tasks, harness, execs))

    assert second.ok and second.landed, second.error
    assert harness.tasks() == ["T-2", "T-3"]  # T-1 is not run again; T-2 depends on it and still starts
    assert {r.cwd for r in harness.calls} == {_lane(tmp_path, "P")}
    unit = next(u for u in second.units if u.unit_id == "P")
    # the kept lane carried T-1's change onto the wave lane, so T-1 is done with the rest
    assert unit.landed and unit.landed_tasks == ["T-2", "T-3", "T-1"]
    assert _status(tasks)["T-1"] == "done"


@pytest.mark.order_free
def test_an_experiment_still_picks_its_arm_per_task(tmp_path: Path) -> None:
    from dopflow.routing import PolicyRouter, assign_experiment_arm
    from dopflow.schema import PolicySpec

    arms = PolicySpec.model_validate(
        {
            "accounts": {"acct": {"harness": "claude", "models": {"session": "opus"}}},
            "routes": {"task": ["acct"]},
            "experiments": {
                "flows": {
                    "applies_to": "task",
                    "arms": {"a": {"account": "acct", "flow": "unit"}, "b": {"account": "acct", "flow": "unit-b"}},
                }
            },
        }
    )
    exp = arms.experiments["flows"].arms
    ids = [f"T-{n}" for n in range(1, 40)]
    on_a = next(i for i in ids if assign_experiment_arm(i, exp) == "a")
    on_b = next(i for i in ids if assign_experiment_arm(i, exp) == "b")
    data = _unit_data()
    data["modules"]["commit-b"] = {"type": "exec", "cmd": "commit-b {{task.id}}"}
    data["flows"]["unit-b"] = [{"use": "impl"}, {"use": "commit-b"}]
    tasks = _tasks(
        tmp_path / "tasks.yaml", {"id": on_a, "parent_id": "P"}, {"id": on_b, "parent_id": "P"}
    )
    harness, execs = FakeHarness(), Execs()
    engine = _engine(WorkflowSpec.model_validate(data), tmp_path, tasks, harness, execs, router=PolicyRouter(arms))
    outcome = _wave(engine)
    assert outcome.ok, outcome.error
    lane = _lane(tmp_path, "P")
    steps = [c.split(" unit=")[0] for c, p in execs.calls if p == lane and c.startswith("commit")]
    # the tasks of one unit walk the flows of their own arms
    assert sorted(steps) == sorted([f"commit {on_a}", f"commit-b {on_b}"])


@pytest.mark.order_free
def test_the_scheduler_mode_keeps_refusing_units_of_several_tasks(tmp_path: Path) -> None:
    from dopflow.scheduler import Scheduler, SchedulerRefused

    data = _unit_data()
    data["flows"]["build"] = [{"use": "impl"}]
    tasks = _board(tmp_path)
    engine = _engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), Execs())
    with pytest.raises(SchedulerRefused, match="units.by: parent"):
        asyncio.run(Scheduler(engine, tasks=tasks).run())


@pytest.mark.order_free
def test_land_per_belongs_to_a_pool_step() -> None:
    data = _unit_data(land_per="task")
    assert WorkflowSpec.model_validate(data).flows["build"][0].land_per == "task"
    data["flows"]["unit"] = [{"use": "impl", "land_per": "task"}, {"use": "commit"}]
    with pytest.raises(ValueError, match="land_per"):
        WorkflowSpec.model_validate(data)
    data = _unit_data()
    data["flows"]["build"][0]["land_per"] = "branch"
    with pytest.raises(ValueError, match="land_per"):
        WorkflowSpec.model_validate(data)


def test_units_by_label_group_the_tasks_of_a_label(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "labels": ["unit:a"]},
        {"id": "T-2", "labels": ["unit:a"]},
        {"id": "T-3"},
    )
    harness, execs = FakeHarness(), Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_unit_data(by="label")), tmp_path, tasks, harness, execs))
    assert outcome.ok, outcome.error
    started = next(e for e in _events(outcome.events_path) if isinstance(e, RunStartedEvent))
    assert started.wave_units == ["unit:a", "T-3"] and started.wave_unit_tasks == {"unit:a": ["T-1", "T-2"]}
    assert [t for t in harness.tasks() if t != "T-3"] == ["T-1", "T-2"]
    assert {p for c, p in execs.calls if c.startswith("commit T-1")} == {_lane(tmp_path, "unit:a")}


@pytest.mark.order_free
def test_a_wave_refuses_nothing_for_units_by_parent(tmp_path: Path) -> None:
    engine = _engine(WorkflowSpec.model_validate(_unit_data()), tmp_path, _board(tmp_path), FakeHarness(), Execs())
    engine.refuse_wave()  # raises WaveRefused for what a wave cannot run; units of several tasks it can
    assert issubclass(WaveRefused, RuntimeError) and isinstance(engine, StepEngine)
    assert PassEndedEvent(task_id="T-1").landed is False


def test_an_interrupted_unit_run_continues_at_its_task_and_replays_the_passes_that_ended(tmp_path: Path) -> None:
    from test_wave_resume import HangingHarness, _interrupt

    tasks = _board(tmp_path)
    wf = WorkflowSpec.model_validate(_unit_data())
    engine = _engine(wf, tmp_path, tasks, HangingHarness(hang={"T-2"}), Execs())
    _interrupt(engine, hung="T-2", ended=("S-1",))
    assert _status(tasks)["T-1"] == "in_review" and _status(tasks)["T-2"] == "in_progress"

    harness, execs = FakeHarness(), Execs()
    outcome = _wave(_engine(wf, tmp_path, tasks, harness, execs))

    assert outcome.ok and outcome.landed, outcome.error
    # T-1's pass is not run again, T-2 continues its session, T-3 starts
    assert [t for t in harness.tasks() if t != "S-1"] == ["T-2", "T-3"]
    assert {r.env["DOP_TASK_ID"]: r.resume_session_id for r in harness.calls}["T-2"] == "s-T-2"
    assert [c for c, p in execs.calls if c.startswith("commit T-1")] == []
    assert len(_merges_of(execs, _lane(tmp_path, "P"))) == 1
    status = _status(tasks)
    assert status["T-1"] == status["T-2"] == status["T-3"] == "done"
    journal = _unit_runs(outcome)["P"]
    transitions = [(e.task_id, e.task_event) for e in journal.read_events() if isinstance(e, BoardTransitionEvent)]
    assert transitions == [
        ("T-1", "start"), ("T-1", "success"), ("T-2", "start"), ("T-2", "success"), ("T-3", "start"), ("T-3", "success"),
    ]


@pytest.mark.order_free
def test_unit_id_is_the_task_id_for_a_unit_of_one_task_and_warns_about_nothing(tmp_path: Path) -> None:
    from dopflow.engine.context import _task_context
    from dopflow.protocols import Task

    ctx = _task_context(Task(id="T-1", title="One"), fresh=True, outputs={})
    assert ctx["unit"]["id"] == "T-1" and ctx["unit"]["tasks"] == ["T-1"]
    ctx = _task_context(Task(id="T-1", title="One"), fresh=True, outputs={}, unit=("P", ["T-1", "T-2"]))
    assert ctx["unit"]["id"] == "P" and ctx["unit"]["tasks"] == ["T-1", "T-2"] and ctx["task"]["id"] == "T-1"


def _criteria_board(tmp_path: Path, *tasks: tuple[str, str]) -> Any:
    criteria = [{"number": 1, "text": "it works", "verifier": "agent"}]
    return _tasks(
        tmp_path / "tasks.yaml",
        *({"id": i, "status": status, "parent_id": "P", "criteria": [dict(c) for c in criteria]} for i, status in tasks),
    )


class CriteriaExecs(Execs):
    """`commit` reports the criterion of its task as met; `finish` fails while `finish_fails`."""

    finish_fails = False

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd.startswith("commit "):
            self.calls.append((cmd, cwd))
            verdict = {"task": cmd.split(" ")[1], "kind": "ac", "index": 1, "met": True}
            return ExecResult(0, stdout=json.dumps({"review.criteria": [verdict]}))
        if cmd.startswith("finish") and self.finish_fails:
            self.calls.append((cmd, cwd))
            return ExecResult(1, stderr="finish failed")
        return await super().__call__(cmd, cwd, env, **kw)


def _criteria_workflow(*, land_per: str | None = None) -> WorkflowSpec:
    data = _unit_data(land_per=land_per)
    data["modules"]["commit"]["outputs"] = ["review.criteria"]
    data["flows"]["build"].append({"use": "finish"})
    return WorkflowSpec.model_validate(data)


def _reopen(tasks: Any, task_id: str) -> None:
    """A person sets the task back to ready, its criteria unchecked."""
    tasks.set_status(task_id, "ready")
    for item in tasks.get_task(task_id).criteria:
        item.checked = False


def test_a_reopened_task_that_passes_again_lands_with_the_next_unit_run_that_lands(tmp_path: Path) -> None:
    tasks = _criteria_board(tmp_path, ("T-1", "ready"), ("T-2", "todo"))
    wf = _criteria_workflow()
    first = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), CriteriaExecs()))
    assert first.ok and first.landed and _status(tasks)["T-1"] == "done", first.error
    assert kept_lane_tasks(tmp_path / "runs") == {}

    _reopen(tasks, "T-1")
    tasks.set_status("T-2", "ready")
    second = _wave(_engine(wf, tmp_path, tasks, FakeHarness(fail={"T-2"}), CriteriaExecs()))
    assert not next(u for u in second.units if u.unit_id == "P").landed
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1"]}

    tasks.set_status("T-2", "ready")
    third = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), CriteriaExecs()))

    assert third.ok and third.landed, third.error
    assert next(u for u in third.units if u.unit_id == "P").landed_tasks == ["T-2", "T-1"]
    assert _status(tasks) == {"T-1": "done", "T-2": "done"}
    assert _transitions(_events(third.events_path)) == [("T-2", "landed"), ("T-1", "landed")]
    assert kept_lane_tasks(tmp_path / "runs") == {}


@pytest.mark.parametrize("wave_end", ["failed and closed", "land skipped"])
def test_a_task_whose_wave_never_landed_stays_on_the_kept_lane_and_lands_with_it(
    tmp_path: Path, wave_end: str
) -> None:
    tasks = _criteria_board(tmp_path, ("T-1", "ready"), ("T-2", "ready"))
    wf = _criteria_workflow(land_per="task")
    execs = CriteriaExecs()
    execs.finish_fails = wave_end == "failed and closed"
    first = _wave(
        _engine(wf, tmp_path, tasks, FakeHarness(fail={"T-2"}), execs, land=wave_end != "land skipped")
    )
    assert next(u for u in first.units if u.unit_id == "P").landed_tasks == ["T-1"]
    assert not first.landed and _status(tasks)["T-1"] != "done"
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1"]}
    if wave_end == "failed and closed":
        close_run(tmp_path / "runs", first.run_id, reason="given up")
        assert _status(tasks) == {"T-1": "blocked", "T-2": "blocked"}

    tasks.set_status("T-2", "ready")
    second = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), CriteriaExecs()))

    assert second.ok and second.landed, second.error
    assert next(u for u in second.units if u.unit_id == "P").landed_tasks == ["T-2", "T-1"]
    assert _status(tasks) == {"T-1": "done", "T-2": "done"}
    assert _transitions(_events(second.events_path)) == [("T-2", "landed"), ("T-1", "landed")]
    assert kept_lane_tasks(tmp_path / "runs") == {}


@pytest.mark.order_free
def test_kept_lane_tasks_skip_closed_unit_runs_and_tasks_that_landed_since(tmp_path: Path) -> None:
    from dopflow.journal import EventJournal
    from dopflow.journal import RunStartedEvent as Started

    runs = tmp_path / "runs"
    wave = EventJournal(runs / "wave-1")
    wave.append(Started(run_id=wave.run_id, workflow="w", entry="build"))
    wave.append(RunCompletedEvent(run_id=wave.run_id, ok=True))
    for name, passed, completed, closed in (
        ("20261201-0001-aaaa", ["T-1", "T-2"], ["T-2"], False),
        ("20261201-0002-bbbb", ["T-9"], [], True),
    ):
        journal = EventJournal(runs / name)
        journal.append(Started(run_id=name, workflow="w", entry="build", only_task="P", wave_run="wave-1"))
        for task_id in passed:
            journal.append(PassEndedEvent(task_id=task_id))
        if not closed:
            journal.append(RunCompletedEvent(run_id=name, ok=False, landed_tasks=completed))
        else:
            close_run(runs, name, reason="gone")
    assert kept_lane_tasks(runs) == {"P": ["T-1"]}
    assert kept_lane_tasks(runs, exclude_run="20261201-0001-aaaa") == {}


@pytest.mark.order_free
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("wave_end", ["landed", "land skipped", "failed", "closed", "not ended"])
def test_kept_lane_counts_what_an_unended_unit_run_landed_once_its_wave_landed(
    tmp_path: Path, wave_end: str, closed: bool
) -> None:
    from dopflow.journal import EventJournal, LandSkippedEvent, _unit_lanes
    from dopflow.journal import RunStartedEvent as Started

    runs = tmp_path / "runs"
    wave = EventJournal(runs / "20261201-0000-wave")
    wave.append(Started(run_id=wave.run_id, workflow="w", entry="build", wave_units=["P"]))
    if wave_end == "land skipped":
        wave.append(LandSkippedEvent(flow="land", reason="nothing landed"))
    if wave_end in ("landed", "land skipped", "failed"):
        wave.append(RunCompletedEvent(run_id=wave.run_id, ok=wave_end != "failed"))
    if wave_end == "closed":
        wave.append(RunClosedEvent(run_id=wave.run_id))
    unit = EventJournal(runs / "20261201-0001-aaaa")
    unit.append(Started(run_id=unit.run_id, workflow="w", entry="build", only_task="P", wave_run=wave.run_id))
    unit.append(PassEndedEvent(task_id="T-1", landed=True, met_ac=[1]))
    unit.append(PassEndedEvent(task_id="T-2", met_ac=[2]))
    if closed:
        close_run(runs, unit.run_id, reason="gone")

    kept = kept_lane_tasks(runs)
    met = _unit_lanes(runs).get("P", {})

    unlanded = [] if wave_end == "landed" else ["T-1"]
    # a closed unit run keeps only what it landed on a wave lane that has not reached the base
    expected = unlanded if closed else [*unlanded, "T-2"]
    assert kept == ({"P": expected} if expected else {})
    assert sorted(met) == expected


@pytest.mark.order_free
@pytest.mark.parametrize("later", ["released lane", "run outside a wave", "newer pass", "older run passes last"])
def test_the_kept_lane_follows_the_latest_pass_of_a_task(tmp_path: Path, later: str) -> None:
    from dopflow.journal import EventJournal, LaneReleaseEvent, _unit_lanes
    from dopflow.journal import RunStartedEvent as Started

    runs = tmp_path / "runs"

    def unit_run(number: int, *, wave_ok: bool) -> EventJournal:
        wave = EventJournal(runs / f"20261201-000{number}-wave")
        wave.append(Started(run_id=wave.run_id, workflow="w", entry="build", wave_units=["P"]))
        wave.append(RunCompletedEvent(run_id=wave.run_id, ok=wave_ok))
        unit = EventJournal(runs / f"20261201-000{number}-unit")
        unit.append(Started(run_id=unit.run_id, workflow="w", entry="build", only_task="P", wave_run=wave.run_id))
        return unit

    first = unit_run(1, wave_ok=False)
    if later == "older run passes last":
        second = unit_run(2, wave_ok=True)
        second.append(PassEndedEvent(task_id="T-1", landed=True))
        first.append(PassEndedEvent(task_id="T-1", met_ac=[1]))
        expected: dict[str, list[str]] = {"P": ["T-1"]}
    else:
        first.append(PassEndedEvent(task_id="T-1", landed=True, met_ac=[1]))
        first.append(RunCompletedEvent(run_id=first.run_id, ok=True, landed_tasks=["T-1"]))
        expected = {}
    if later == "released lane":
        first.append(LaneReleaseEvent(task_id="P", lane="lane-P", released=True, reason="landed"))
    if later == "run outside a wave":
        single = EventJournal(runs / "20261201-0002-solo")
        single.append(Started(run_id=single.run_id, workflow="w", entry="build", only_task="T-1"))
        single.append(RunCompletedEvent(run_id=single.run_id, ok=True, landed_tasks=["T-1"]))
    if later == "newer pass":
        second = unit_run(2, wave_ok=True)
        second.append(PassEndedEvent(task_id="T-1", met_ac=[2]))
        expected = {"P": ["T-1"]}

    assert kept_lane_tasks(runs) == expected
    met = _unit_lanes(runs).get("P", {})
    assert {t: v.ac for t, v in met.items()} == ({"T-1": [2 if later == "newer pass" else 1]} if expected else {})


@pytest.mark.parametrize("with_other_unit", [True, False], ids=["multi-unit", "sole-unit"])
def test_a_unit_run_that_raises_mid_unit_with_land_per_task_preserves_landed_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_other_unit: bool
) -> None:
    criteria = [{"number": 1, "text": "it works", "verifier": "agent"}]
    items: list[dict[str, Any]] = [
        {"id": "T-1", "status": "ready", "parent_id": "P", "criteria": [dict(c) for c in criteria]},
        {
            "id": "T-2",
            "status": "ready",
            "parent_id": "P",
            "dependencies": ["T-1"],
            "criteria": [dict(c) for c in criteria],
        },
    ]
    if with_other_unit:
        items.append({"id": "T-9", "status": "ready", "criteria": [dict(c) for c in criteria]})
    tasks = _tasks(tmp_path / "tasks.yaml", *items)
    wf = _criteria_workflow(land_per="task")

    real_set_status = tasks.set_status

    def lock_t2(task_id: str, status: str, *args: Any, **kwargs: Any) -> Any:
        if task_id == "T-2" and status == "in_progress":
            raise RuntimeError("board is locked")
        return real_set_status(task_id, status, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(tasks, "set_status", lock_t2)
        first = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), CriteriaExecs()))

    assert first.ok and first.landed and first.land_skipped is None, first.error
    wave_events = _events(first.events_path)
    assert not any(isinstance(e, LandSkippedEvent) for e in wave_events)
    unit = next(u for u in first.units if u.unit_id == "P")
    assert not unit.landed and unit.status == "failed" and "board is locked" in (unit.error or "")
    assert unit.landed_tasks == ["T-1"]
    assert unit.met_criteria["T-1"].ac == [1]
    ended = next(e for e in wave_events if isinstance(e, UnitRunEndedEvent) and e.unit == "P")
    assert not ended.landed and ended.status == "failed"
    assert ended.landed_tasks == ["T-1"]
    assert ended.met_criteria["T-1"].ac == [1]
    assert ("T-1", "landed") in _transitions(wave_events)
    assert _status(tasks)["T-1"] == "done"
    assert _status(tasks)["T-2"] == "ready"
    if with_other_unit:
        assert _status(tasks)["T-9"] == "done"
    assert kept_lane_tasks(tmp_path / "runs") == {}

    second = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), CriteriaExecs()))
    assert second.ok and second.landed, second.error
    assert _status(tasks)["T-1"] == "done" and _status(tasks)["T-2"] == "done"
    assert kept_lane_tasks(tmp_path / "runs") == {}


def test_a_unit_run_that_raises_mid_unit_with_land_per_task_preserves_carried_kept_lane_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = _criteria_board(tmp_path, ("T-0", "ready"), ("T-1", "todo"), ("T-2", "todo"))
    wf = _criteria_workflow(land_per="task")

    first = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), CriteriaExecs(), land=False))
    assert first.ok and not first.landed, first.error
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-0"]}

    tasks.set_status("T-1", "ready")
    tasks.set_status("T-2", "ready")
    real_set_status = tasks.set_status

    def lock_t2(task_id: str, status: str, *args: Any, **kwargs: Any) -> Any:
        if task_id == "T-2" and status == "in_progress":
            raise RuntimeError("board is locked")
        return real_set_status(task_id, status, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(tasks, "set_status", lock_t2)
        second = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), CriteriaExecs()))

    assert second.ok and second.landed and second.land_skipped is None, second.error
    wave_events = _events(second.events_path)
    assert not any(isinstance(e, LandSkippedEvent) for e in wave_events)
    unit = next(u for u in second.units if u.unit_id == "P")
    assert not unit.landed and unit.status == "failed"
    assert unit.landed_tasks == ["T-1", "T-0"]
    assert unit.met_criteria["T-1"].ac == [1] and unit.met_criteria["T-0"].ac == [1]
    ended = next(e for e in wave_events if isinstance(e, UnitRunEndedEvent) and e.unit == "P")
    assert ended.landed_tasks == ["T-1", "T-0"]
    assert ended.met_criteria["T-1"].ac == [1] and ended.met_criteria["T-0"].ac == [1]
    assert _transitions(wave_events) == [("T-1", "landed"), ("T-0", "landed")]
    assert _status(tasks) == {"T-0": "done", "T-1": "done", "T-2": "ready"}
    assert kept_lane_tasks(tmp_path / "runs") == {}
