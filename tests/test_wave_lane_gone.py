"""A unit lane somebody removed by hand holds nothing: a unit run that starts on a new lane names no
task of earlier unit runs, no dependency counts as met through it, and the wave run says once which
tasks went with it. A lane whose worktree alone is gone is still the lane."""

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_wave import FakeHarness, _data, _engine, _events, _git, _repo, _tasks, _transitions, _wave
from test_wave_isolation import _git_engine
from test_wave_units import CriteriaExecs, _criteria_board, _criteria_workflow

from dopflow.cli import _log_printer
from dopflow.engine import ExecResult, WaveOutcome
from dopflow.journal import (
    EventJournal,
    KeptLaneGoneEvent,
    UnitRunStartedEvent,
    _held_by_unit_run,
    close_run,
    kept_lane_tasks,
)
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

pytestmark = [pytest.mark.usefixtures("pool_order"), pytest.mark.order_free]


def _workflow(flags: Path, repo: Path, *, land_per: str) -> WorkflowSpec:
    """Each pass commits a line to the file of its task; it parks while `flags/park-<task>` exists
    and fails while `flags/fail-<task>` does, and the wave fails while `flags/fail-wave` does. A pass
    of a task with `flags/remove-<task>` removes the lane of the unit P first."""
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
        "land": [{"use": "merge"}],
    }
    return WorkflowSpec.model_validate(data)


class Setup:
    """A repo and a board of T-1 and T-2, both of the unit P, after a wave in which T-1 passed, T-2
    failed and the wave's own step failed: the kept lane of P holds T-1."""

    def __init__(self, tmp_path: Path, *, land_per: str, close: bool = True, depends: bool = False) -> None:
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

    def wave(self) -> WaveOutcome:
        return _wave(_git_engine(self.wf, self.tmp_path, self.repo, self.tasks))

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
    """`commit T-3` parks while `park` is set and exits 1 while `broken` is."""

    park = False
    broken = False

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd.startswith("commit T-3 ") and (self.park or self.broken):
            self.calls.append((cmd, cwd))
            return ExecResult(75 if self.park else 1, stderr="T-3 cannot commit")
        return await super().__call__(cmd, cwd, env, **kw)


@pytest.mark.parametrize("then", ["resumed", "resumed and fails", "closed"])
def test_a_task_a_landing_carried_lands_though_the_lane_is_removed_afterwards(tmp_path: Path, then: str) -> None:
    """T-2 of a `land_per: task` unit run lands on the wave lane and takes T-1 of an earlier unit
    run along; the run parks on T-3, and the unit lane is removed."""
    tasks = _criteria_board(tmp_path, ("T-1", "ready"), ("T-2", "todo"), ("T-3", "todo"))
    wf = _criteria_workflow(land_per="task")
    wf.modules["commit"].park_on_exit = 75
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
