"""A unit lane somebody removed by hand holds nothing: a unit run that starts on a new lane names no
task of earlier unit runs, no dependency counts as met through it, and the wave run says once which
tasks went with it. A lane whose worktree alone is gone is still the lane."""

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_wave import FakeHarness, _data, _engine, _events, _git, _repo, _tasks, _transitions, _wave
from test_wave_isolation import _git_engine
from test_wave_units import CriteriaExecs, _criteria_board, _unit_data

from dopflow.cli import _log_printer
from dopflow.engine import ExecResult, StepEngine, WaveOutcome, default_exec_runner
from dopflow.journal import (
    EventJournal,
    KeptLaneGoneEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    PassEndedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    SourceFile,
    StartDroppedEvent,
    UnitPlannedEvent,
    UnitRunStartedEvent,
    _held_by_unit_run,
    close_run,
    finished_since_start,
    kept_lane_tasks,
    landed_on_wave_lane,
    lost_passes,
    pass_under_way,
    unit_finish,
)
from dopflow.plugins import build_workspace_provider
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec, load_workflow
from dopflow.testing import FakeRunnerAdapter, FakeTaskProvider, FakeWorkspaceProvider

pytestmark = [pytest.mark.usefixtures("pool_order"), pytest.mark.order_free]


def _workflow(flags: Path, repo: Path, *, land_per: str) -> WorkflowSpec:
    """Each pass commits a line to the file of its task; it parks while `flags/park-<task>` exists
    and fails while `flags/fail-<task>` does, and the wave fails while `flags/fail-wave` does. A pass
    of a task with `flags/remove-<task>` removes the lane of the unit P first. The land flow parks
    after its merge while `flags/park-after` exists, or `flags/park-after-<task>` for the task whose
    commit is the lane's head."""
    data = _data()
    data["units"] = {"by": "parent"}
    data["tasks"]["transitions"]["success"] = {"to": "in_review"}
    remove = (
        f"git -C {repo} worktree remove --force {repo}/.dopflow/worktrees/lane-P && "
        f"git -C {repo} branch -qD dop/lane-P"
    )
    data["modules"] = {
        "impl": {
            "type": "exec",
            "park_on_exit": 75,
            "cmd": f"if test -e {flags}/remove-{{{{task.id}}}}; then {remove}; fi; "
            f"test ! -e {flags}/park-{{{{task.id}}}} || exit 75; "
            f"echo {{{{task.id}}}} >> {{{{task.id}}}}.txt && git add -A && git commit -qm {{{{task.id}}}} && "
            f"test ! -e {flags}/fail-{{{{task.id}}}}",
        },
        "finish": {"type": "exec", "cmd": f"test ! -e {flags}/fail-wave"},
        "after": {
            "type": "exec",
            "park_on_exit": 75,
            # the head commit of a unit lane is named after the task of its latest pass
            "cmd": f"test ! -e {flags}/park-after && test ! -e {flags}/park-after-$(git log -1 --format=%s) || exit 75",
        },
        "merge": {
            "type": "exec",
            "access": "base-write",
            "lock": "base",
            "cmd": "git -C {{base.dir}} merge -q --ff-only {{lane.branch}}",
        },
    }
    data["flows"] = {
        "build": [
            {"id": "lanes", "type": "pool", "concurrency": 1, "items": "wave.units", "run": "unit", "land_per": land_per},
            {"use": "finish"},
        ],
        "unit": [{"use": "impl"}],
        "land": [{"use": "merge"}, {"use": "after"}],
    }
    return WorkflowSpec.model_validate(data)


class Setup:
    """A repo and a board of T-1 and T-2, both of the unit P, after a wave in which T-1 passed, T-2
    failed and the wave's own step failed: the kept lane of P holds T-1. Without `first_wave`, no
    wave ran."""

    def __init__(
        self, tmp_path: Path, *, land_per: str, close: bool = True, depends: bool = False, first_wave: bool = True
    ) -> None:
        self.tmp_path = tmp_path
        self.flags = tmp_path / "flags"
        self.flags.mkdir()
        self.repo = _repo(tmp_path)
        self.tasks: FakeTaskProvider = _tasks(
            tmp_path / "tasks.yaml",
            {"id": "T-1", "parent_id": "P"},
            {"id": "T-2", "parent_id": "P", **({"dependencies": ["T-1"]} if depends else {})},
        )
        self.wf = _workflow(self.flags, self.repo, land_per=land_per)
        if not first_wave:
            return
        self.flag("fail-T-2", "fail-wave")
        self.first = self.wave()
        assert not self.first.ok
        assert kept_lane_tasks(self.runs) == {"P": ["T-1"]}
        if close:
            close_run(self.runs, self.first.run_id, reason="given up")
        self.unflag("fail-T-2", "fail-wave")
        self.tasks.set_status("T-2", "ready")
        self.status_of_t1 = self.status("T-1")
        assert self.status_of_t1 != "done"

    @property
    def runs(self) -> Path:
        return self.tmp_path / "runs"

    def flag(self, *names: str) -> None:
        for name in names:
            (self.flags / name).write_text("", encoding="utf-8")

    def unflag(self, *names: str) -> None:
        for name in names:
            (self.flags / name).unlink()

    def wave(self, file: Path | None = None) -> WaveOutcome:
        """One wave; with `file`, the one the workflow was read from, its run journals a copy of it."""
        engine = _git_engine(self.wf, self.tmp_path, self.repo, self.tasks)
        if file is not None:
            engine.workflow_path, engine.workflow_source = file, file.read_bytes()
        return _wave(engine)

    def status(self, task_id: str) -> str:
        return self.tasks.get_task(task_id).status

    def lane(self) -> Path:
        return self.repo / ".dopflow" / "worktrees" / "lane-P"

    def remove_lane(self) -> None:
        _git(self.repo, "worktree", "remove", "--force", str(self.lane()))
        _git(self.repo, "branch", "-D", "dop/lane-P")

    def commits_on_main(self) -> list[str]:
        return _git(self.repo, "log", "--format=%s", "main").splitlines()


def _gone(outcome: WaveOutcome) -> list[KeptLaneGoneEvent]:
    return [e for e in _events(outcome.events_path) if isinstance(e, KeptLaneGoneEvent)]


def _landed_tasks(outcome: WaveOutcome) -> list[str]:
    (unit,) = outcome.units
    return unit.landed_tasks


@pytest.mark.parametrize("land_per", ["task", "unit"])
def test_a_unit_run_on_a_new_lane_names_no_task_of_earlier_unit_runs(
    tmp_path: Path, land_per: str, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path, land_per=land_per)
    setup.remove_lane()

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert setup.commits_on_main() == ["T-2", "base"]
    assert _landed_tasks(outcome) == ["T-2"]
    assert _transitions(_events(outcome.events_path)) == [("T-2", "landed")]
    assert setup.status("T-1") == setup.status_of_t1 and setup.status("T-2") == "done"
    assert kept_lane_tasks(setup.runs) == {}

    (event,) = _gone(outcome)
    assert (event.unit, event.lane, event.tasks) == ("P", "lane-P", ["T-1"])
    _log_printer(setup.runs, log=False, full=False, prefix_task=False)(event)
    warned = " ".join(capsys.readouterr().err.split())
    assert "warning:" in warned and "lane-P" in warned and "T-1" in warned


@pytest.mark.parametrize("land_per", ["task", "unit"])
def test_a_dependency_on_a_task_of_a_removed_lane_is_not_met(tmp_path: Path, land_per: str) -> None:
    setup = Setup(tmp_path, land_per=land_per, depends=True)
    setup.remove_lane()

    outcome = setup.wave()

    (unit,) = outcome.units
    assert unit.status == "not_started" and "T-1" in (unit.error or ""), unit.error
    assert setup.commits_on_main() == ["base"]
    assert setup.status("T-2") == "ready"
    assert [e.tasks for e in _gone(outcome)] == [["T-1"]]


def test_the_wave_runs_warn_of_a_removed_lane_once(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="task")
    setup.remove_lane()
    setup.flag("fail-T-2")
    second = setup.wave()
    assert [e.tasks for e in _gone(second)] == [["T-1"]]
    setup.unflag("fail-T-2")
    setup.tasks.set_status("T-2", "ready")

    third = setup.wave()

    assert third.ok and third.landed, third.error
    assert _gone(third) == [] and _landed_tasks(third) == ["T-2"]


@pytest.mark.parametrize("land_per", ["task", "unit"])
@pytest.mark.parametrize("removal", ["nothing", "worktree remove", "directory deleted"])
def test_a_lane_that_still_exists_lands_its_kept_tasks(tmp_path: Path, land_per: str, removal: str) -> None:
    setup = Setup(tmp_path, land_per=land_per, depends=True)
    if removal == "worktree remove":
        _git(setup.repo, "worktree", "remove", "--force", str(setup.lane()))
    elif removal == "directory deleted":
        shutil.rmtree(setup.lane())

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert _landed_tasks(outcome) == ["T-2", "T-1"]
    assert "T-1" in setup.commits_on_main()
    assert setup.status("T-1") == "done"
    assert _gone(outcome) == []


@pytest.mark.parametrize("then", ["parked on T-2", "kept from a closed wave"])
def test_a_lane_whose_branch_was_renamed_still_exists(tmp_path: Path, then: str) -> None:
    if then == "parked on T-2":
        setup, _ = _parked_on_t2(tmp_path)
        setup.unflag("park-T-2")
    else:
        setup = Setup(tmp_path, land_per="unit")
    _git(setup.lane(), "branch", "-m", "feature/p")

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert sorted(_landed_tasks(outcome)) == ["T-1", "T-2"]
    assert setup.status("T-1") == "done" and _gone(outcome) == []


@pytest.mark.parametrize("code", [1, 75])
@pytest.mark.parametrize("then", ["reopened", "lane removed"])
def test_a_wave_that_stopped_after_its_merge_brought_its_tasks_to_the_base(
    tmp_path: Path, code: int, then: str
) -> None:
    """T-1 lands and T-2 fails, so the lane is kept; the wave merges into main, and the step after
    that fails or parks. A person closes the wave."""
    setup = Setup(tmp_path, land_per="task", first_wave=False)
    data = setup.wf.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    data["modules"]["after"]["cmd"] = (
        f"case {{{{lane.branch}}}} in *wave-*) test ! -e {setup.flags}/stop-wave || exit {code};; esac"
    )
    file = tmp_path / "workflow.yaml"
    file.write_text(yaml.safe_dump(data), encoding="utf-8")
    setup.wf = load_workflow(file)
    setup.flag("stop-wave", "fail-T-2")
    stopped = setup.wave(file)
    assert not stopped.ok and "T-1" in setup.commits_on_main()
    assert kept_lane_tasks(setup.runs) == {}
    close_run(setup.runs, stopped.run_id, reason="merged, the publish step is broken")
    assert kept_lane_tasks(setup.runs) == {}
    setup.unflag("stop-wave", "fail-T-2")
    setup.tasks.set_status("T-2", "ready")
    if then == "reopened":
        setup.tasks.set_status("T-1", "todo")
    else:
        setup.remove_lane()
    before = setup.status("T-1")

    outcome = setup.wave()

    assert outcome.ok, outcome.error
    assert _landed_tasks(outcome) == ["T-2"] and _gone(outcome) == []
    assert setup.status("T-1") == before


def test_a_continued_unit_run_on_a_removed_lane_names_no_task_of_earlier_unit_runs(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="unit")
    setup.flag("park-T-2")
    parked = setup.wave()
    assert parked.parked, parked.error
    setup.remove_lane()
    setup.unflag("park-T-2")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id and outcome.ok and outcome.landed, outcome.error
    assert _landed_tasks(outcome) == ["T-2"]
    assert setup.status("T-1") == setup.status_of_t1
    assert [e.tasks for e in _gone(outcome)] == [["T-1"]]


def _parked_on_t2(tmp_path: Path, *, after_merge: bool = False) -> tuple[Setup, WaveOutcome]:
    """A `land_per: unit` wave in which T-1 of the unit P passed and its unit run parked: on T-2, or
    with `after_merge` in the land flow, past the merge."""
    setup = Setup(tmp_path, land_per="unit", first_wave=False)
    setup.flag("park-after" if after_merge else "park-T-2")
    parked = setup.wave()
    assert parked.parked, parked.error
    return setup, parked


@pytest.mark.parametrize("then", ["lands", "fails"])
def test_a_pass_of_a_continued_unit_run_that_went_with_its_lane_is_never_named(tmp_path: Path, then: str) -> None:
    setup, parked = _parked_on_t2(tmp_path)
    status = setup.status("T-1")
    setup.remove_lane()
    setup.unflag("park-T-2")
    if then == "fails":
        setup.flag("fail-T-2")

    continued = setup.wave()

    assert continued.run_id == parked.run_id
    (event,) = _gone(continued)
    assert (event.tasks, event.on_wave_lane, event.done) == (["T-1"], [], []) and event.warns
    if then == "fails":
        setup.unflag("fail-T-2")
        setup.tasks.set_status("T-2", "ready")
        outcome = setup.wave()
    else:
        outcome = continued
    assert outcome.ok and outcome.landed, outcome.error
    assert _landed_tasks(outcome) == ["T-2"]
    assert "T-1" not in setup.commits_on_main() and "T-2" in setup.commits_on_main()
    assert setup.status("T-1") == status and setup.status("T-2") == "done"


def test_a_pass_that_went_with_its_lane_stays_unnamed_when_the_unit_run_parks_again(tmp_path: Path) -> None:
    setup, parked = _parked_on_t2(tmp_path)
    setup.remove_lane()
    again = setup.wave()
    assert again.run_id == parked.run_id and again.parked, again.error
    setup.unflag("park-T-2")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id and outcome.landed, outcome.error
    assert _landed_tasks(outcome) == ["T-2"] and setup.status("T-1") != "done"
    assert _gone(outcome) == _gone(again), "once"


def test_what_the_land_flow_of_a_parked_unit_run_merged_is_not_lost_with_its_lane(tmp_path: Path) -> None:
    """`land_per: unit` journals no landed pass before the whole land flow ran, so T-1 and T-2 are on
    the wave lane by the merge alone."""
    setup, parked = _parked_on_t2(tmp_path, after_merge=True)
    setup.remove_lane()
    setup.unflag("park-after")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id and outcome.ok and outcome.landed, outcome.error
    assert sorted(_landed_tasks(outcome)) == ["T-1", "T-2"]
    assert {"T-1", "T-2"} <= set(setup.commits_on_main())
    assert setup.status("T-1") == "done" and _gone(outcome) == []


@pytest.mark.parametrize("land_per", ["task", "unit"])
def test_a_kept_task_the_merge_of_a_parked_unit_run_carried_is_not_lost_with_its_lane(
    tmp_path: Path, land_per: str
) -> None:
    """T-1 waits on the kept lane. The land flow of the unit run of T-2 merges both onto the wave
    lane, parks after it, and the lane is removed."""
    setup = Setup(tmp_path, land_per=land_per)
    setup.flag("park-after")
    parked = setup.wave()
    assert parked.parked, parked.error
    setup.remove_lane()
    setup.unflag("park-after")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id and outcome.ok and outcome.landed, outcome.error
    assert {"T-1", "T-2"} <= set(setup.commits_on_main())
    assert sorted(_landed_tasks(outcome)) == ["T-1", "T-2"]
    assert setup.status("T-1") == "done" and _gone(outcome) == []


@pytest.mark.parametrize(
    ("land_per", "parked_in", "under_way", "gone"),
    [
        ("unit", "the land flow before its merge", "T-2", ["T-1", "T-2"]),
        ("task", "the land flow before its merge", "T-1", ["T-1"]),
        ("unit", "the unit flow", "T-1", ["T-1"]),
    ],
)
def test_a_pass_under_way_whose_work_went_with_its_lane_is_never_named(
    tmp_path: Path, land_per: str, parked_in: str, under_way: str, gone: list[str]
) -> None:
    setup = Setup(tmp_path, land_per=land_per, first_wave=False)
    merge, after = setup.wf.flows["land"]
    if parked_in == "the unit flow":
        setup.wf.flows["unit"] = [*setup.wf.flows["unit"], after]
        setup.wf.flows["land"] = [merge]
    else:
        setup.wf.flows["land"] = [after, merge]
    # in `land_per: unit` only the last pass reaches the land flow
    setup.flag("park-after")
    parked = setup.wave()
    assert parked.parked, parked.error
    status = setup.status("T-1")
    setup.remove_lane()
    setup.unflag("park-after")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id
    (event,) = _gone(outcome)
    assert (event.tasks, event.under_way) == (gone, [under_way]) and event.warns
    (unit,) = outcome.units
    assert (unit.status, unit.landed_tasks) == ("failed", [])
    assert f"the pass of {under_way} was under way" in str(unit.error)
    assert setup.commits_on_main() == ["base"]
    assert setup.status(under_way) == "blocked"
    if under_way == "T-2":
        assert setup.status("T-1") == status
    setup.tasks.set_status(under_way, "ready")

    again = setup.wave()

    assert again.ok and again.landed, again.error
    assert under_way in _landed_tasks(again) and under_way in setup.commits_on_main()


def test_a_pass_under_way_is_lost_though_an_earlier_pass_of_its_unit_run_landed(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="task", first_wave=False)
    merge, after = setup.wf.flows["land"]
    setup.wf.flows["land"] = [after, merge]
    setup.flag("park-after-T-2")
    parked = setup.wave()
    assert parked.parked, parked.error
    setup.remove_lane()
    setup.unflag("park-after-T-2")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id and outcome.landed, outcome.error
    (event,) = _gone(outcome)
    assert (event.tasks, event.on_wave_lane, event.under_way) == (["T-2"], [], ["T-2"])
    assert _landed_tasks(outcome) == ["T-1"]
    assert setup.commits_on_main() == ["T-1", "base"]
    assert setup.status("T-1") == "done" and setup.status("T-2") == "blocked"


def test_a_pass_under_way_of_a_unit_of_one_task_goes_with_its_lane(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="unit", first_wave=False)
    setup.wf.units.by = "task"
    setup.wf.flows["unit"] = [*setup.wf.flows["unit"], setup.wf.flows["land"].pop()]
    setup.tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    setup.flag("park-after")
    parked = setup.wave()
    assert parked.parked, parked.error
    _git(setup.repo, "worktree", "remove", "--force", str(setup.repo / ".dopflow" / "worktrees" / "lane-T-1"))
    _git(setup.repo, "branch", "-D", "dop/lane-T-1")
    setup.unflag("park-after")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id
    assert [(e.tasks, e.under_way) for e in _gone(outcome)] == [(["T-1"], ["T-1"])]
    assert setup.commits_on_main() == ["base"] and setup.status("T-1") == "blocked"


@pytest.mark.parametrize(
    ("access", "events", "lost"),
    [
        ("worktree-write", ["session", "waiting"], []),  # the node starts a new session
        ("worktree-write", ["completed"], ["T-1"]),
        ("worktree-write", [], []),  # the command runs again from its start
        ("worktree-write", ["failed", "parks step"], []),  # the parked step runs again
        ("read-only", ["session", "completed"], []),
        ("worktree-write", ["completed", "planned by it"], []),  # the split plans; it is no task's work
    ],
)
def test_what_a_pass_under_way_loses_with_its_lane(
    tmp_path: Path, access: str, events: list[str], lost: list[str]
) -> None:
    journal = _started(tmp_path, "20261201-0000-aaaa", task="P", wave_run="20261201-0000-wave")
    node = {"node_id": "unit/impl", "task_id": "T-1"}
    journal.append(NodeStartedEvent(**node, flow="unit", step_id="impl", node_type="agent", access=access))
    made = {
        "session": SessionBoundEvent(**node, session_id="s"),
        "waiting": NodeWaitingEvent(**node, reason="quota"),
        "completed": NodeCompletedEvent(**node),
        "failed": NodeFailedEvent(**node, error="exit 75"),
        "parks step": NodeWaitingEvent(**node, reason="parked", parks_step=True),
        "planned by it": UnitPlannedEvent(source="split", node_id="unit/impl", packages=[]),
    }
    for name in events:
        journal.append(made[name])

    assert pass_under_way(journal) == lost


def test_a_dropped_session_is_not_continued_by_any_later_resume(tmp_path: Path) -> None:
    journal = _started(tmp_path, "20261201-0000-aaaa", task="P", wave_run="20261201-0000-wave")
    node = {"node_id": "unit/impl", "task_id": "T-1"}
    journal.append(NodeStartedEvent(**node, flow="unit", step_id="impl", node_type="agent"))
    journal.append(SessionBoundEvent(**node, session_id="old"))
    journal.append(StartDroppedEvent(**node, session_id="old"))
    # the node continues on its harness, and the run parks again before a new session binds
    journal.append(NodeStartedEvent(**node, flow="unit", step_id="impl", node_type="agent", switch_mode="continue"))
    journal.append(NodeWaitingEvent(**node, reason="quota"))

    state = journal.reconstruct()
    assert state.session_id_for("unit/impl", "T-1") is None
    assert [n.session_id for n in state.nodes.values()] == [None]

    ((rec,),) = journal.replay_log().executions.values()
    assert (rec.session_id, rec.new_session) == (None, True)

    journal.append(SessionBoundEvent(**node, session_id="new"))
    ((rec,),) = journal.replay_log().executions.values()
    assert rec.session_id == "new"


@pytest.mark.parametrize("lane", ["kept", "removed"])
def test_the_passes_of_a_closed_unit_run_go_with_the_lane_that_carries_them(tmp_path: Path, lane: str) -> None:
    setup, parked = _parked_on_t2(tmp_path)
    close_run(setup.runs, parked.run_id, reason="given up")
    setup.unflag("park-T-2")
    setup.tasks.set_status("T-2", "ready")
    assert kept_lane_tasks(setup.runs) == {"P": ["T-1"]}
    status = setup.status("T-1")
    if lane == "removed":
        setup.remove_lane()

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    if lane == "kept":
        assert _landed_tasks(outcome) == ["T-2", "T-1"] and setup.status("T-1") == "done"
        assert "T-1" in setup.commits_on_main() and _gone(outcome) == []
    else:
        assert _landed_tasks(outcome) == ["T-2"] and setup.status("T-1") == status
        assert "T-1" not in setup.commits_on_main()
        assert [e.tasks for e in _gone(outcome)] == [["T-1"]]


@pytest.mark.parametrize("by_hand", [False, True])
def test_a_done_task_of_a_removed_lane_is_named_once_a_lane_cut_anew_brings_it_to_the_base(
    tmp_path: Path, by_hand: bool
) -> None:
    """T-1 is on the wave lane and done, or set to done by hand, when the lane is found gone; the
    continued wave cuts it anew from the wave lane, fails and is given up."""
    flags = tmp_path / "flags"
    flags.mkdir()
    repo = _repo(tmp_path)
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P"},
        {"id": "T-2", "parent_id": "P"},
        {"id": "T-3", "parent_id": "P", "status": "todo"},
        {"id": "Z-1"},
    )
    wf = _workflow(flags, repo, land_per="task")
    wf.scheduler.release_landed = False
    wf.flows["build"][0].intake = "live"
    wf.tasks.transitions.success.to = "in_review" if by_hand else "done"

    def wave(*names: str) -> WaveOutcome:
        for flag in flags.iterdir():
            flag.unlink()
        for name in names:
            (flags / name).write_text("", encoding="utf-8")
        return _wave(_git_engine(wf, tmp_path, repo, tasks))

    assert wave("park-Z-1", "fail-T-2").parked
    _git(repo, "worktree", "remove", "--force", str(repo / ".dopflow" / "worktrees" / "lane-P"))
    _git(repo, "branch", "-D", "dop/lane-P")
    if by_hand:
        tasks.set_status("T-1", "done")
    tasks.set_status("T-2", "ready")
    failed = wave("fail-wave")
    assert not failed.ok
    assert [e.done for e in _gone(failed)] == [["T-1"]]
    close_run(tmp_path / "runs", failed.run_id, reason="given up")
    tasks.set_status("T-3", "ready")

    outcome = wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert "T-1" in _git(repo, "log", "--format=%s", "main").splitlines()
    assert "T-1" in _landed_tasks(outcome) and tasks.get_task("T-1").status == "done"


def test_a_lane_removed_while_the_wave_runs_is_seen_before_its_unit_starts(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="task")
    setup.tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "A-1"},
        {"id": "T-1", "parent_id": "P", "status": setup.status_of_t1},
        {"id": "T-2", "parent_id": "P"},
    )
    setup.flag("remove-A-1")

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert {u.unit_id: u.landed_tasks for u in outcome.units} == {"A-1": ["A-1"], "P": ["T-2"]}
    assert setup.status("T-1") == setup.status_of_t1
    assert [e.tasks for e in _gone(outcome)] == [["T-1"]]


def test_what_the_wave_lane_holds_of_a_removed_lane_lands_with_its_wave(tmp_path: Path) -> None:
    """The unit P landed on the wave lane and kept its unit lane, then its wave parked on Z."""
    setup = Setup(tmp_path, land_per="task")
    setup.wf.scheduler.release_landed = False
    setup.tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "status": setup.status_of_t1},
        {"id": "T-2", "parent_id": "P"},
        {"id": "Z-1"},
    )
    setup.flag("park-Z-1")
    parked = setup.wave()
    assert parked.parked, parked.error
    assert _git(setup.repo, "branch", "--list", "dop/lane-P"), "the unit lane of P stays"
    setup.remove_lane()
    setup.unflag("park-Z-1")

    outcome = setup.wave()

    assert outcome.run_id == parked.run_id and outcome.ok and outcome.landed, outcome.error
    assert "T-1" in setup.commits_on_main() and setup.status("T-1") == "done"
    assert [(e.tasks, e.on_wave_lane) for e in _gone(outcome)] == [([], ["T-1", "T-2"])]
    assert kept_lane_tasks(setup.runs) == {}


class VanishingLanes(FakeWorkspaceProvider):
    """Says the lane of the unit P is gone while `gone()` holds."""

    def __init__(self, root: Path, gone: Callable[[], object] = lambda: False) -> None:
        super().__init__(root, shared=False)
        self.gone = gone

    def has_lane(self, lane: str) -> bool:
        return not (lane == "lane-P" and self.gone())


class ParkingExecs(CriteriaExecs):
    """`check T-3` parks while `park` is set and exits 1 while `broken` is."""

    park = False
    broken = False

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd == "check T-3" and (self.park or self.broken):
            self.calls.append((cmd, cwd))
            return ExecResult(75 if self.park else 1, stderr="T-3 fails its check")
        return await super().__call__(cmd, cwd, env, **kw)


@pytest.mark.parametrize("then", ["resumed", "resumed and fails", "closed"])
def test_a_task_a_landing_carried_lands_though_the_lane_is_removed_afterwards(tmp_path: Path, then: str) -> None:
    """T-2 of a `land_per: task` unit run lands on the wave lane and takes T-1 of an earlier unit
    run along; the run parks on T-3, before any step of it wrote the lane, and the lane is removed."""
    tasks = _criteria_board(tmp_path, ("T-1", "ready"), ("T-2", "todo"), ("T-3", "todo"))
    data = _unit_data(land_per="task")
    data["modules"]["commit"]["outputs"] = ["review.criteria"]
    data["modules"]["check"] = {"type": "exec", "access": "read-only", "park_on_exit": 75, "cmd": "check {{task.id}}"}
    data["flows"]["unit"].insert(0, {"use": "check"})
    data["flows"]["build"].append({"use": "finish"})
    wf = WorkflowSpec.model_validate(data)
    lanes = VanishingLanes(tmp_path / "lanes")
    execs = ParkingExecs()

    def wave() -> WaveOutcome:
        return _wave(_engine(wf, tmp_path, tasks, FakeHarness(), execs, workspace=lanes))

    execs.finish_fails = True
    close_run(tmp_path / "runs", wave().run_id, reason="given up")
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1"]}
    execs.finish_fails = False
    # the board shows the criterion open, so only what the landing wave knows as met counts for it
    for item in tasks.get_task("T-1").criteria:
        item.checked = False
    tasks.set_status("T-2", "ready")
    tasks.set_status("T-3", "ready")
    execs.park = True
    parked = wave()
    assert parked.parked, parked.error
    (started,) = [e for e in _events(parked.events_path) if isinstance(e, UnitRunStartedEvent)]
    unit_run = EventJournal(tmp_path / "runs" / str(started.run_id))

    if then == "closed":
        close_run(tmp_path / "runs", unit_run.run_id, reason="given up")
    lanes.gone = lambda: True
    if then != "closed":
        again = wave()
        assert again.parked, again.error
        assert [(e.tasks, e.on_wave_lane) for e in _gone(again)] == [([], ["T-1"])]
        assert _held_by_unit_run(
            "T-1", _events(again.events_path), unit_run, unit_run.reconstruct(), dict
        ), "the wave lane holds it"
    execs.park = False
    execs.broken = then == "resumed and fails"
    outcome = wave()

    assert outcome.run_id == parked.run_id and outcome.landed, outcome.error
    landed = {"resumed": ["T-2", "T-3", "T-1"]}.get(then, ["T-2", "T-1"])
    assert _landed_tasks(outcome) == landed
    assert outcome.units[0].met_criteria["T-1"].ac == [1]
    # `landed` applies only when the wave knows the criterion of T-1 as met, else T-1 stays blocked
    assert tasks.get_task("T-1").status == "done"
    # a closed unit run holds its own passes no more than an earlier one does
    assert [e.on_wave_lane for e in _gone(outcome)] == [["T-1", "T-2"] if then == "closed" else ["T-1"]], "once"


def test_a_carried_task_stays_on_a_lane_cut_anew_from_a_wave_lane_that_never_reached_the_base(tmp_path: Path) -> None:
    """T-2 of the second wave takes T-1 to its wave lane; the unit lane is removed, the continued
    unit run cuts it anew from that wave lane, and the wave is given up."""
    flags = tmp_path / "flags"
    flags.mkdir()
    repo = _repo(tmp_path)
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P"},
        {"id": "T-2", "parent_id": "P"},
        {"id": "T-3", "parent_id": "P", "status": "todo"},
    )
    wf = _workflow(flags, repo, land_per="task")
    wf.tasks.transitions.failure = None
    runs = tmp_path / "runs"

    def wave(*names: str) -> WaveOutcome:
        for flag in flags.iterdir():
            flag.unlink()
        for name in names:
            (flags / name).write_text("", encoding="utf-8")
        return _wave(_git_engine(wf, tmp_path, repo, tasks))

    close_run(runs, wave("fail-T-2", "fail-wave").run_id, reason="given up")
    tasks.set_status("T-2", "ready")
    tasks.set_status("T-3", "ready")
    assert wave("park-T-3").parked
    _git(repo, "worktree", "remove", "--force", str(repo / ".dopflow" / "worktrees" / "lane-P"))
    _git(repo, "branch", "-D", "dop/lane-P")
    close_run(runs, wave("fail-T-3", "fail-wave").run_id, reason="given up")
    assert "T-1" in kept_lane_tasks(runs)["P"]
    tasks.set_status("T-3", "ready")

    outcome = wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert "T-1" in _git(repo, "log", "--format=%s", "main").splitlines()
    assert "T-1" in _landed_tasks(outcome) and tasks.get_task("T-1").status == "done"


def test_what_a_given_up_wave_lane_held_of_a_removed_lane_is_named_by_the_next_wave(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="task")
    setup.wf.scheduler.release_landed = False
    setup.tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "status": setup.status_of_t1},
        {"id": "T-2", "parent_id": "P"},
        {"id": "T-3", "parent_id": "P", "status": "todo"},
        {"id": "Z-1"},
    )
    setup.flag("park-Z-1")
    assert setup.wave().parked
    setup.remove_lane()
    still_parked = setup.wave()
    assert [(e.tasks, e.on_wave_lane) for e in _gone(still_parked)] == [([], ["T-1", "T-2"])]
    third = setup.wave()
    assert third.run_id == still_parked.run_id and third.parked
    assert [(e.tasks, e.on_wave_lane) for e in _gone(third)] == [([], ["T-1", "T-2"])], "once"
    close_run(setup.runs, third.run_id, reason="given up")
    setup.unflag("park-Z-1")
    setup.tasks.set_status("T-3", "ready")

    outcome = setup.wave()

    assert [(e.tasks, e.on_wave_lane) for e in _gone(outcome)] == [(["T-1", "T-2"], [])]
    assert outcome.ok and outcome.landed, outcome.error
    assert "T-1" not in setup.commits_on_main() and "T-2" not in setup.commits_on_main()
    assert setup.status("T-1") != "done" and setup.status("T-2") != "done"


def test_a_wave_names_a_removed_lane_of_a_unit_it_does_not_take(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="task")
    setup.tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "status": "in_review"},
        {"id": "T-2", "parent_id": "P", "status": "blocked"},
        {"id": "Q-1", "parent_id": "Q"},
    )
    setup.remove_lane()

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert [(e.unit, e.tasks) for e in _gone(outcome)] == [("P", ["T-1"])]
    assert kept_lane_tasks(setup.runs) == {}
    assert setup.status("T-1") == "in_review"


def test_a_wave_leaves_a_kept_lane_of_tasks_its_board_does_not_hold(tmp_path: Path) -> None:
    """A runs directory two repositories share: the lane of P is another repository's."""
    setup = Setup(tmp_path, land_per="task")
    setup.tasks = _tasks(tmp_path / "tasks.yaml", {"id": "Q-1", "parent_id": "Q"})
    setup.remove_lane()

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert _gone(outcome) == []
    assert kept_lane_tasks(setup.runs) == {"P": ["T-1"]}


@pytest.mark.parametrize("taken", [True, False])
def test_a_removed_lane_of_done_tasks_is_named_by_no_wave(
    tmp_path: Path, taken: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """The operator merged the unit lane by hand, set its task done and removed the lane."""
    setup = Setup(tmp_path, land_per="task")
    _git(setup.repo, "merge", "-q", "--no-edit", "dop/lane-P")
    mate: dict[str, str] = {"id": "T-2", "parent_id": "P"} if taken else {"id": "Q-1", "parent_id": "Q"}
    setup.tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P", "status": "done"}, mate)
    setup.remove_lane()

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert [u.landed_tasks for u in outcome.units] == [[mate["id"]]]
    assert kept_lane_tasks(setup.runs) == {}
    assert [(e.tasks, e.done) for e in _gone(outcome)] == [([], ["T-1"])]
    printer = _log_printer(setup.runs, log=False, full=False, prefix_task=False)
    for event in _gone(outcome):
        printer(event)
    assert capsys.readouterr().err == ""
    assert EventJournal(setup.runs / outcome.run_id).reconstruct().warning_events == []


def test_a_removed_lane_names_only_the_tasks_the_board_does_not_show_done(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Of the three tasks on the lane, T-1 is done and T-3 is gone from the board."""
    flags = tmp_path / "flags"
    flags.mkdir()
    repo = _repo(tmp_path)
    board = [{"id": i, "parent_id": "P"} for i in ("T-1", "T-2", "T-3", "T-4")]
    wf = _workflow(flags, repo, land_per="task")
    (flags / "fail-T-4").write_text("", encoding="utf-8")
    (flags / "fail-wave").write_text("", encoding="utf-8")
    first = _wave(_git_engine(wf, tmp_path, repo, _tasks(tmp_path / "tasks.yaml", *board)))
    close_run(tmp_path / "runs", first.run_id, reason="given up")
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1", "T-2", "T-3"]}
    for flag in flags.iterdir():
        flag.unlink()
    _git(repo, "worktree", "remove", "--force", str(repo / ".dopflow" / "worktrees" / "lane-P"))
    _git(repo, "branch", "-D", "dop/lane-P")
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "status": "done"},
        {"id": "T-2", "parent_id": "P", "status": "in_review"},
        {"id": "T-4", "parent_id": "P"},
    )

    outcome = _wave(_git_engine(wf, tmp_path, repo, tasks))

    assert outcome.ok and outcome.landed, outcome.error
    assert _landed_tasks(outcome) == ["T-4"]
    (event,) = _gone(outcome)
    assert (event.tasks, event.done) == (["T-2", "T-3"], ["T-1"])
    _log_printer(tmp_path / "runs", log=False, full=False, prefix_task=False)(event)
    warned = " ".join(capsys.readouterr().err.split())
    assert "T-2, T-3" in warned and "T-1" not in warned
    assert kept_lane_tasks(tmp_path / "runs") == {}


def test_a_removed_lane_is_judged_by_the_board_as_it_is_when_it_is_found_gone(tmp_path: Path) -> None:
    """The task of the lane is set to done while the wave runs, then the lane is removed."""
    setup = Setup(tmp_path, land_per="task")
    setup.tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "A-1"},
        {"id": "T-1", "parent_id": "P", "status": setup.status_of_t1},
        {"id": "T-2", "parent_id": "P"},
    )
    setup.flag("remove-A-1")
    synced = setup.tasks.sync

    def sync() -> None:
        synced()
        if not setup.lane().exists():
            setup.tasks.set_status("T-1", "done")

    setup.tasks.sync = sync  # type: ignore[method-assign]
    setup.tasks.capabilities = setup.tasks.capabilities | {"can_sync"}

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert [(e.tasks, e.done) for e in _gone(outcome)] == [([], ["T-1"])]


def _behind_a1(setup: Setup, *, depends: bool = False) -> None:
    """A board on which the unit P waits behind A-1, whose pass removes the lane of P."""
    setup.tasks = _tasks(
        setup.tmp_path / "tasks.yaml",
        {"id": "A-1"},
        {"id": "T-1", "parent_id": "P", "status": setup.status_of_t1},
        {"id": "T-2", "parent_id": "P", **({"dependencies": ["T-1"]} if depends else {})},
    )
    setup.flag("remove-A-1")


def _fail_reads(setup: Setup, read: str, *, times: int) -> None:
    """The first `times` calls of the provider's `read` once the lane of P is gone raise."""
    real = getattr(setup.tasks, read)
    left = [times]

    def failing(*args: str) -> object:
        if (read == "sync" or args == ("T-1",)) and not setup.lane().exists() and left[0]:
            left[0] -= 1
            raise RuntimeError("board: 502 bad gateway")
        return real(*args)

    setattr(setup.tasks, read, failing)
    setup.tasks.capabilities = setup.tasks.capabilities | {"can_sync"}


@pytest.mark.parametrize("intake", ["fixed", "live"])
@pytest.mark.parametrize("read", ["get_task", "sync"])
@pytest.mark.parametrize("times", [1, 100])
def test_a_board_read_that_fails_for_a_removed_lane_keeps_the_wave_running(
    tmp_path: Path, intake: str, read: str, times: int
) -> None:
    """A live pool goes on past a failed load, so a removed lane must not be forgotten unsaid."""
    if read == "sync" and times > 1:
        pytest.skip("a board that never syncs fails the pool before and after this read")
    setup = Setup(tmp_path, land_per="task")
    setup.wf.flows["build"][0].intake = intake  # type: ignore[union-attr]
    _behind_a1(setup)
    _fail_reads(setup, read, times=times)

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert {u.unit_id: u.landed_tasks for u in outcome.units} == {"A-1": ["A-1"], "P": ["T-2"]}
    assert [(e.tasks, e.done) for e in _gone(outcome)] == [(["T-1"], [])]
    assert {t.id: t.status for t in setup.tasks.list_tasks()}["T-1"] == setup.status_of_t1


def test_done_tasks_the_wave_lane_holds_of_a_removed_lane_give_no_warning(tmp_path: Path) -> None:
    setup = Setup(tmp_path, land_per="task")
    setup.wf.scheduler.release_landed = False
    setup.tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "status": setup.status_of_t1},
        {"id": "T-2", "parent_id": "P"},
        {"id": "Z-1"},
    )
    setup.flag("park-Z-1")
    assert setup.wave().parked
    setup.remove_lane()
    setup.tasks.set_status("T-1", "done")
    setup.tasks.set_status("T-2", "done")
    setup.unflag("park-Z-1")

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    (event,) = _gone(outcome)
    assert (event.tasks, event.on_wave_lane, event.done) == ([], ["T-1", "T-2"], ["T-1", "T-2"])
    assert EventJournal(setup.runs / outcome.run_id).reconstruct().warning_events == []
    assert kept_lane_tasks(setup.runs) == {}


def test_the_wave_lane_notice_names_only_the_tasks_not_done() -> None:
    event = KeptLaneGoneEvent(
        node_id="n", unit="P", lane="lane-P", tasks=[], on_wave_lane=["T-1", "T-2"], done=["T-1"]
    )
    assert event.warns and "T-2" in event.warning and "T-1" not in event.warning


def test_a_dependant_of_a_task_found_done_with_its_removed_lane_starts(tmp_path: Path) -> None:
    """T-1 is set to done while the wave runs; the sync replaces the task, as providers do."""
    setup = Setup(tmp_path, land_per="task")
    _behind_a1(setup, depends=True)
    synced = setup.tasks.sync

    def sync() -> None:
        synced()
        if not setup.lane().exists():
            setup.tasks._tasks = [
                t.model_copy(update={"status": "done"}) if t.id == "T-1" else t for t in setup.tasks._tasks
            ]

    setup.tasks.sync = sync  # type: ignore[method-assign]
    setup.tasks.capabilities = setup.tasks.capabilities | {"can_sync"}

    outcome = setup.wave()

    assert outcome.ok and outcome.landed, outcome.error
    assert {u.unit_id: u.landed_tasks for u in outcome.units} == {"A-1": ["A-1"], "P": ["T-2"]}


def test_a_wave_of_one_task_asks_only_for_its_own_lane(tmp_path: Path) -> None:
    import asyncio

    setup = Setup(tmp_path, land_per="task")
    setup.tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "status": "in_review"},
        {"id": "T-2", "parent_id": "P", "status": "blocked"},
        {"id": "Q-1", "parent_id": "Q"},
    )
    setup.remove_lane()
    setup.flag("park-Q-1")

    first = asyncio.run(_git_engine(setup.wf, tmp_path, setup.repo, setup.tasks).run_wave(only_task="Q-1"))
    assert first.parked and _gone(first) == []

    setup.unflag("park-Q-1")
    second = setup.wave()
    assert second.run_id == first.run_id and second.ok and _gone(second) == []


class AgentWaves:
    """Waves over T-1 and T-2 of the unit P on a git repo: each pass runs an agent node, whose prompt
    names `attempt.start_head`, then commits. The session of T-2 on an account in `limited` commits
    half its work and ends on that account's limit, once."""

    def __init__(self, tmp_path: Path, *, accounts: dict[str, str], limited: set[str]) -> None:
        self.tmp_path = tmp_path
        self.repo = _repo(tmp_path)
        self.tasks = _tasks(
            tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"}
        )
        data = _data()
        data["units"] = {"by": "parent"}
        data["tasks"]["transitions"]["success"] = {"to": "in_review"}
        data["modules"] = {
            "impl": {"type": "agent", "requires": "llm(task)", "prompt": "start={{attempt.start_head}}"},
            "commit": {"type": "exec", "cmd": "echo x > {{task.id}}.txt && git add -A && git commit -qm {{task.id}}"},
            "merge": {
                "type": "exec",
                "access": "base-write",
                "lock": "base",
                "cmd": "git -C {{base.dir}} merge -q --no-edit {{lane.branch}}",
            },
        }
        data["flows"] = {
            "build": [{"id": "lanes", "type": "pool", "concurrency": 1, "items": "wave.units", "run": "unit"}],
            "unit": [{"use": "impl"}, {"use": "commit"}],
            "land": [{"use": "merge"}],
        }
        self.wf = WorkflowSpec.model_validate(data)
        self.policy = PolicySpec.model_validate(
            {
                "accounts": {a: {"harness": h, "models": {"session": "opus"}} for a, h in accounts.items()},
                "routes": {"task": list(accounts)},
                "policy": {"wait_for_reset_up_to_min": 10},
            }
        )
        self.accounts = accounts
        self.limited = limited
        self.now = 1_000_000.0
        # per session: the task, its prompt and the lane's commit subjects as it starts
        self.sessions: list[tuple[str, str, str]] = []

    def wave(
        self,
        harness: str | None,
        *,
        at: float | None = None,
        on_switch: str | None = None,
        blocked: str | None = None,
    ) -> WaveOutcome:
        """A wave with `--harness harness`, at the time `at`, with the account `blocked` out of quota."""
        clock = self.now if at is None else at
        router = PolicyRouter(self.policy, clock=lambda: clock)
        if blocked is not None:
            router.report_limit(blocked, resets_at=int(clock) + 3600)

        def runner(name: str) -> FakeRunnerAdapter:
            async def run(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
                task = req.env["DOP_TASK_ID"]
                self.sessions.append((task, req.prompt, _git(req.cwd, "log", "--format=%s")))
                if task != "T-2" or name not in self.limited:
                    return SessionResult(ok=True, session_id=f"s-{task}", text="done")
                self.limited.discard(name)
                (req.cwd / f"half-{name}.txt").write_text("half\n", encoding="utf-8")
                _git(req.cwd, "add", "-A")
                _git(req.cwd, "commit", "-qm", f"half {name}")
                return SessionResult(
                    ok=False,
                    session_id=f"s-{name}",
                    end_kind="limit",
                    error="usage limit reached",
                    rate=RateWindow(status="rejected", five_hour_resets_at=int(clock) + 3600),
                )

            return FakeRunnerAdapter(name, handler=run)

        engine = StepEngine(
            self.wf,
            runs_dir=self.tmp_path / "runs",
            router=router,
            tasks=self.tasks,
            workspace=build_workspace_provider(self.repo),
            harness_factory=runner,
            exec_runner=default_exec_runner,
            harness_override=harness,
            on_harness_switch=on_switch,
        )
        return _wave(engine)

    def parked_then_lane_removed(self, harness: str | None, *, on_switch: str) -> tuple[WaveOutcome, str]:
        """A wave that parks on T-2, on top of the commit of T-1, after which the lane is removed."""
        first = self.wave(harness, on_switch=on_switch)
        assert first.parked, first.error
        assert self.sessions[-1][2].splitlines() == ["T-1", "base"]
        _git(self.repo, "worktree", "remove", "--force", str(self.repo / ".dopflow" / "worktrees" / "lane-P"))
        _git(self.repo, "branch", "-D", "dop/lane-P")
        return first, _git(self.repo, "rev-parse", "main")

    def commits_on_main(self) -> list[str]:
        return _git(self.repo, "log", "--format=%s", "main").splitlines()


def test_a_node_restarted_on_a_new_harness_does_not_return_to_the_start_it_had_on_the_removed_lane(
    tmp_path: Path,
) -> None:
    """The wave continues on another harness with `restart`: once on the new lane, then again."""
    waves = AgentWaves(tmp_path, accounts={"claude": "claude", "codex": "codex"}, limited={"claude", "codex"})
    first, base = waves.parked_then_lane_removed("claude", on_switch="restart")

    second = waves.wave("codex", on_switch="restart")

    assert second.run_id == first.run_id and second.parked, second.error
    assert waves.sessions[-1] == ("T-2", f"start={base}", "base")

    third = waves.wave("claude", at=waves.now + 7200, on_switch="restart")

    assert third.run_id == first.run_id and third.ok and third.landed, third.error
    assert waves.sessions[-1] == ("T-2", f"start={base}", "base")
    assert waves.commits_on_main() == ["T-2", "base"]
    assert _landed_tasks(third) == ["T-2"] and waves.tasks.get_task("T-1").status == "in_review"


def test_a_takeover_hands_nothing_over_from_a_session_of_a_removed_lane(tmp_path: Path) -> None:
    """The wave continues on another harness with `takeover`: once on the new lane, then again, when
    the session there has something to hand over."""
    waves = AgentWaves(tmp_path, accounts={"claude": "claude", "codex": "codex"}, limited={"claude", "codex"})
    first, base = waves.parked_then_lane_removed("claude", on_switch="takeover")

    second = waves.wave("codex")

    assert second.run_id == first.run_id and second.parked, second.error
    assert waves.sessions[-1] == ("T-2", f"start={base}", "base")

    third = waves.wave("claude", at=waves.now + 7200)

    assert third.run_id == first.run_id and third.ok and third.landed, third.error
    _, prompt, subjects = waves.sessions[-1]
    assert subjects.splitlines() == ["half codex", "base"]
    assert prompt.startswith("[dopflow handover: explicit --harness takeover]") and "Previous session log:" in prompt
    assert prompt.endswith(f"start={base}")


def test_a_blocked_account_hands_nothing_over_from_a_session_of_a_removed_lane(tmp_path: Path) -> None:
    waves = AgentWaves(tmp_path, accounts={"first": "claude", "second": "claude"}, limited={"claude"})
    first, base = waves.parked_then_lane_removed(None, on_switch="park")

    second = waves.wave(None, blocked="first")

    assert second.run_id == first.run_id and second.ok and second.landed, second.error
    assert waves.sessions[-1] == ("T-2", f"start={base}", "base")
    assert waves.commits_on_main() == ["T-2", "base"]


def _started(runs: Path, run_id: str, *, task: str | None = None, wave_run: str | None = None) -> EventJournal:
    """The journal of a run of one workflow file with `extends`, just started."""
    journal = EventJournal(runs / run_id)
    source = SourceFile(path="w.yaml", sha256="a" * 64, copy_path="artifacts/w", extends=["base.yaml"])
    journal.append(
        RunStartedEvent(
            run_id=run_id, workflow="w", entry="build", workflow_file=source, only_task=task, wave_run=wave_run,
            wave_units=None if task else ["P"],
        )
    )
    return journal


def test_a_completed_unit_run_completes_no_task_it_lost_with_its_lane(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    old = _started(runs, "20261201-0000-aaaa", task="T-1")
    wave = _started(runs, "20261201-0001-bbbb")
    unit = _started(runs, "20261201-0002-cccc", task="P", wave_run=wave.run_id)
    unit.append(PassEndedEvent(task_id="T-1"))
    wave.append(KeptLaneGoneEvent(node_id="build/lanes", unit="P", lane="lane-P", tasks=["T-1"]))
    unit.append(PassEndedEvent(task_id="T-2", landed=True))
    unit.append(RunCompletedEvent(run_id=unit.run_id, ok=True, landed_tasks=["T-2"]))
    wave.append(RunCompletedEvent(run_id=wave.run_id, ok=True))

    assert finished_since_start(runs, old, ["T-1", "T-2"]) == {"T-2": unit.run_id}
    # the landing of T-2 does not carry T-1, which the lane cut since does not hold
    assert lost_passes(runs, unit) == {"T-1"}
    assert landed_on_wave_lane(runs, unit) == ["T-2"]


@pytest.mark.parametrize("completed", ["before", "after"])
def test_a_pass_of_a_closed_unit_run_on_the_kept_lane_is_completed_only_after_it(
    tmp_path: Path, completed: str
) -> None:
    runs = tmp_path / "runs"
    wave = _started(runs, "20261201-0000-aaaa")
    closed = _started(runs, "20261201-0001-bbbb", task="P", wave_run=wave.run_id)
    other = _started(runs, "20261201-0002-cccc", task="T-1")
    if completed == "before":
        other.append(RunCompletedEvent(run_id=other.run_id, ok=True))
    closed.append(PassEndedEvent(task_id="T-1"))
    close_run(runs, closed.run_id, reason="given up")
    if completed == "after":
        other.append(RunCompletedEvent(run_id=other.run_id, ok=True))

    finish = unit_finish(runs, wave, [], unit_id="P", kept=["T-1"])

    expected = ({"T-1": other.run_id}, []) if completed == "after" else ({}, ["T-1"])
    assert (finish.by, finish.left) == expected
