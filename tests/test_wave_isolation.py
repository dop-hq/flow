"""What one unit cannot do to its wave: a unit parked through `park_on_exit` holds back no other
unit, a kept lane brings no commits of other work, and a wave in which nothing landed lands
nothing."""

from pathlib import Path
from typing import Any

import pytest
from test_wave import (
    Execs,
    FakeHarness,
    _data,
    _engine,
    _events,
    _git,
    _policy,
    _repo,
    _tasks,
    _wave,
)
from test_wave_resume import HangingHarness, _interrupt

from dopflow.engine import ExecResult, StepEngine, WaveOutcome, default_exec_runner
from dopflow.journal import (
    LandSkippedEvent,
    LaneCommitsLeftOutEvent,
    PoolEndedEvent,
    UnitRunEndedEvent,
    UnitRunParkedEvent,
    WorkDiscardedEvent,
    close_run,
)
from dopflow.plugins import build_workspace_provider
from dopflow.routing import PolicyRouter
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider

pytestmark = [pytest.mark.usefixtures("pool_order"), pytest.mark.order_free]


# ------------------------------------------------------------------ park_on_exit


class Blocked(Execs):
    """`check` of the task `blocked` exits 75 while `blocked` is set."""

    def __init__(self, blocked: str | None = None) -> None:
        super().__init__()
        self.blocked = blocked

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd == f"check {self.blocked}":
            self.calls.append((cmd, cwd))
            return ExecResult(75, stderr="the pull request is a draft")
        return await super().__call__(cmd, cwd, env, **kw)


def _park_workflow() -> WorkflowSpec:
    data = _data()
    data["modules"]["check"] = {"type": "exec", "cmd": "check {{task.id}}", "park_on_exit": 75}
    data["flows"]["build"][1]["concurrency"] = 1
    data["flows"]["unit"] = [{"use": "impl"}, {"use": "check"}]
    return WorkflowSpec.model_validate(data)


def _park_board(tmp_path: Path) -> FakeTaskProvider:
    return _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1"},
        {"id": "T-2"},
        {"id": "T-3"},
        {"id": "T-4", "dependencies": ["T-1"]},
    )


def _checks(execs: Execs) -> list[str]:
    return [c.removeprefix("check ") for c in execs.cmds() if c.startswith("check ")]


def test_a_unit_parked_through_park_on_exit_is_set_aside_and_the_other_units_run_on(tmp_path: Path) -> None:
    tasks = _park_board(tmp_path)
    execs = Blocked("T-1")
    outcome = _wave(_engine(_park_workflow(), tmp_path, tasks, FakeHarness(), execs))

    assert _checks(execs) == ["T-1", "T-2", "T-3"]
    # the wave cannot land while T-1 waits for a person, so it parks once nothing else can run
    assert outcome.parked and not outcome.landed and outcome.parked_account is None
    assert "T-1" in (outcome.error or "") and "the pull request is a draft" in (outcome.error or "")
    assert {u.unit_id: (u.status, u.landed) for u in outcome.units} == {
        "T-2": ("ok", True),
        "T-3": ("ok", True),
        "T-1": ("interrupted", False),
    }
    events = _events(outcome.events_path)
    assert [(e.unit, e.waits) for e in events if isinstance(e, UnitRunParkedEvent)] == [("T-1", False)]
    # T-4 depends on the unit set aside: it has not ended and waits for the resume
    assert sorted(e.unit for e in events if isinstance(e, UnitRunEndedEvent)) == ["T-2", "T-3"]
    assert not [e for e in events if isinstance(e, PoolEndedEvent)]
    assert tasks.get_task("T-4").status == "ready"

    execs = Blocked()
    outcome = _wave(_engine(_park_workflow(), tmp_path, tasks, FakeHarness(), execs))
    assert outcome.ok and outcome.landed, outcome.error
    assert _checks(execs) == ["T-1", "T-4"]
    assert [tasks.get_task(t).status for t in ("T-1", "T-2", "T-3", "T-4")] == ["done"] * 4


def test_a_resume_runs_every_other_unit_before_it_tries_a_unit_set_aside(tmp_path: Path) -> None:
    tasks = _park_board(tmp_path)
    execs = Blocked("T-1")
    _interrupt(_engine(_park_workflow(), tmp_path, tasks, HangingHarness(hang={"T-2"}), execs), hung="T-2")
    assert _checks(execs) == ["T-1"]

    execs = Blocked("T-1")  # the cause is not repaired
    outcome = _wave(_engine(_park_workflow(), tmp_path, tasks, FakeHarness(), execs))

    assert _checks(execs) == ["T-2", "T-3", "T-1"]
    assert outcome.parked
    assert sorted(u.unit_id for u in outcome.units if u.landed) == ["T-2", "T-3"]


def test_a_unit_set_aside_and_closed_is_left_out_of_the_wave(tmp_path: Path) -> None:
    tasks = _park_board(tmp_path)
    outcome = _wave(_engine(_park_workflow(), tmp_path, tasks, FakeHarness(), Blocked("T-1")))
    held = next(u for u in outcome.units if u.unit_id == "T-1")
    assert held.run_id is not None
    close_run(tmp_path / "runs", held.run_id, reason="stays a draft")

    outcome = _wave(_engine(_park_workflow(), tmp_path, tasks, FakeHarness(), Blocked("T-1")))

    assert outcome.ok and outcome.landed, outcome.error
    assert {u.unit_id: u.status for u in outcome.units} == {
        "T-1": "closed",
        "T-2": "ok",
        "T-3": "ok",
        "T-4": "not_started",
    }


# ------------------------------------------------------------------ kept lanes


def _lane_workflow(flags: Path, *, release_landed: bool = True) -> WorkflowSpec:
    """Each unit commits a line to its own file, or to the file `flags/file-<task>` names, and then
    fails while `flags/fail-<task>` exists; the wave fails while `flags/fail-wave` exists."""
    data = _data()
    data["scheduler"]["release_landed"] = release_landed
    data["modules"] = {
        "impl": {
            "type": "exec",
            "cmd": f"f=$(cat {flags}/file-{{{{task.id}}}} 2>/dev/null || echo {{{{task.id}}}}.txt) && "
            f'echo {{{{task.id}}}} >> "$f" && git add -A && git commit -qm {{{{task.id}}}} && '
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
            {"id": "lanes", "type": "pool", "concurrency": 1, "items": "wave.units", "run": "unit"},
            {"use": "finish"},
        ],
        "unit": [{"use": "impl"}],
        "land": [{"use": "merge"}],
    }
    return WorkflowSpec.model_validate(data)


def _git_engine(wf: WorkflowSpec, tmp_path: Path, repo: Path, tasks: FakeTaskProvider) -> StepEngine:
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(_policy()),
        tasks=tasks,
        workspace=build_workspace_provider(repo),
        exec_runner=default_exec_runner,
    )


def _closed_wave(
    tmp_path: Path, wf: WorkflowSpec, repo: Path, tasks: FakeTaskProvider, *, fail: list[str]
) -> WaveOutcome:
    """A wave of T-1 and T-2 that fails at its own step with `fail` set, and is closed; then only
    T-2 is ready again."""
    flags = tmp_path / "flags"
    for name in ["wave", *fail]:
        (flags / f"fail-{name}").write_text("", encoding="utf-8")
    outcome = _wave(_git_engine(wf, tmp_path, repo, tasks))
    assert not outcome.ok, outcome.error
    close_run(tmp_path / "runs", outcome.run_id, reason="given up")
    for name in ["wave", *fail]:
        (flags / f"fail-{name}").unlink()
    tasks.set_status("T-2", "ready")
    return outcome


def _lane_setup(tmp_path: Path) -> tuple[Path, FakeTaskProvider]:
    (tmp_path / "flags").mkdir()
    return _repo(tmp_path), _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})


@pytest.mark.parametrize(
    ("release_landed", "fail"),
    [(True, ["T-2"]), (False, [])],
    ids=["the unit did not land", "the unit had landed on the wave lane"],
)
def test_a_kept_lane_brings_only_the_commits_of_its_own_unit(
    tmp_path: Path, release_landed: bool, fail: list[str]
) -> None:
    repo, tasks = _lane_setup(tmp_path)
    wf = _lane_workflow(tmp_path / "flags", release_landed=release_landed)
    _closed_wave(tmp_path, wf, repo, tasks, fail=fail)
    foreign = _git(repo, "log", "--format=%H", "--grep=T-1", "dop/lane-T-2")
    assert foreign, "the kept lane of T-2 holds the commit of T-1"

    outcome = _wave(_git_engine(wf, tmp_path, repo, tasks))

    assert outcome.ok and outcome.landed, outcome.error
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["T-2", "T-2", "base"]
    assert not (repo / "T-1.txt").exists()
    unit_run = tmp_path / "runs" / str(outcome.units[0].run_id) / "events.jsonl"
    (left_out,) = [e for e in _events(unit_run) if isinstance(e, LaneCommitsLeftOutEvent)]
    assert left_out.commits == [foreign] and left_out.lane == "lane-T-2" and left_out.refs
    assert foreign in [_git(repo, "log", "--format=%H", "--grep=T-1", ref) for ref in left_out.refs]
    # the unit's own commits are replayed, not discarded
    assert not [e for e in _events(unit_run) if isinstance(e, WorkDiscardedEvent)]


def test_a_unit_whose_kept_lane_cannot_drop_foreign_commits_is_refused_with_their_names(tmp_path: Path) -> None:
    repo, tasks = _lane_setup(tmp_path)
    (tmp_path / "flags" / "file-T-2").write_text("T-1.txt", encoding="utf-8")  # T-2 builds on T-1's file
    wf = _lane_workflow(tmp_path / "flags")
    _closed_wave(tmp_path, wf, repo, tasks, fail=["T-2"])
    foreign = _git(repo, "log", "--format=%H", "--grep=T-1", "dop/lane-T-2")
    before = _git(repo, "rev-parse", "dop/lane-T-2")

    outcome = _wave(_git_engine(wf, tmp_path, repo, tasks))

    (unit,) = outcome.units
    assert unit.status == "failed" and not unit.landed
    assert foreign[:12] in (unit.error or "") and "lane-T-2" in (unit.error or "")
    assert _git(repo, "rev-parse", "dop/lane-T-2") == before, "a refused lane stays as it is"
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["base"]
    assert tasks.get_task("T-2").status == "blocked"


# ------------------------------------------------------------------ a wave without a landed unit


def test_a_wave_without_a_landed_unit_skips_its_land_flow_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dopflow.cli import _print_wave

    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = Execs()
    wf = WorkflowSpec.model_validate(_data())
    outcome = _wave(_engine(wf, tmp_path, tasks, FakeHarness(fail={"T-1"}), execs))

    assert outcome.ok and not outcome.landed, outcome.error
    assert not [c for c in execs.cmds() if c.startswith("merge")]
    (skipped,) = [e for e in _events(outcome.events_path) if isinstance(e, LandSkippedEvent)]
    assert skipped.flow == "land" and "no unit landed" in skipped.reason
    assert outcome.land_skipped == skipped.reason
    _print_wave(outcome)
    assert "no unit landed" in capsys.readouterr().out

    # nothing blocks the next wave
    tasks.set_status("T-1", "ready")
    second = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), Execs()))
    assert second.ok and second.landed and second.land_skipped is None, second.error
    assert second.run_id != outcome.run_id


def test_the_lane_of_a_wave_without_a_landed_unit_is_released(tmp_path: Path) -> None:
    repo, tasks = _lane_setup(tmp_path)
    for name in ("T-1", "T-2"):
        (tmp_path / "flags" / f"fail-{name}").write_text("", encoding="utf-8")

    outcome = _wave(_git_engine(_lane_workflow(tmp_path / "flags"), tmp_path, repo, tasks))

    assert outcome.ok and not outcome.landed, outcome.error
    assert not (repo / ".dopflow" / "worktrees" / f"wave-{outcome.run_id}").exists()
    assert (repo / ".dopflow" / "worktrees" / "lane-T-1").exists()
