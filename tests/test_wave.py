"""The wave run (ADR-0005): a workflow whose entry flow reaches a pool runs as one wave run, and its
pool starts one unit run per unit that lands on the wave lane."""

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner
from waits import until

from dopflow.cli import app
from dopflow.engine import (
    ExecResult,
    StepEngine,
    WaveOutcome,
    WaveRefused,
    default_exec_runner,
    interrupted_wave_message,
    interrupted_waves,
)
from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    NodeStartedEvent,
    PoolEndedEvent,
    PoolStartedEvent,
    RunStartedEvent,
    UnitRunEndedEvent,
    UnitRunStartedEvent,
    close_run,
)
from dopflow.plugins import build_workspace_provider
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, TaskSpec
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec, load_workflow
from dopflow.testing import FakeRunnerAdapter, FakeTaskProvider, FakeWorkspaceProvider

pytestmark = pytest.mark.usefixtures("pool_order")

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class FakeHarness(FakeRunnerAdapter):
    """Fake sessions: a task in `fail` fails its session; counts the sessions running at once, and
    holds each until `together` of them ran at once."""

    def __init__(self, *, fail: set[str] | None = None, delay: float = 0.02, together: int = 1) -> None:
        self.fail = fail or set()
        self.delay = delay
        self.together = together
        self.active = 0
        self.peak = 0
        super().__init__("claude", handler=self._run_session)

    async def _run_session(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        task = req.env["DOP_TASK_ID"]
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await until(lambda: self.peak >= self.together, f"{self.together} sessions at once")
            await asyncio.sleep(self.delay)
            if task in self.fail:
                return SessionResult(ok=False, end_kind="error", error=f"impl of {task} failed")
            return SessionResult(ok=True, session_id=f"s-{task}", text="done")
        finally:
            self.active -= 1

    def tasks(self) -> list[str]:
        return [r.env["DOP_TASK_ID"] for r in self.calls]


class Execs:
    """Fake exec runner: records each command with its lane, answers `prepare` with an output."""

    def __init__(self, *, fail: set[str] | None = None) -> None:
        self.calls: list[tuple[str, Path]] = []
        self.fail = fail or set()

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        self.calls.append((cmd, cwd))
        if cmd in self.fail:
            return ExecResult(1, stderr=f"{cmd} failed")
        if cmd.startswith("prepare"):
            return ExecResult(0, stdout=json.dumps({"prep.note": "from-the-wave"}))
        return ExecResult(0, stdout="ok")

    def cmds(self) -> list[str]:
        return [c for c, _ in self.calls]


def _tasks(path: Path, *tasks: dict[str, Any]) -> FakeTaskProvider:
    items = [{"status": "ready", "title": t["id"], **t} for t in tasks]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


def _data(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "wave-demo",
        "entry": "build",
        "scheduler": {"land": "land"},
        "tasks": {
            "provider": "yaml",
            "transitions": {"landed": {"to": "done"}, "failure": {"to": "blocked"}},
        },
        "modules": {
            "prepare": {"type": "exec", "cmd": "prepare {{wave.id}}", "outputs": ["prep.note"]},
            "finish": {"type": "exec", "cmd": "finish {{wave.id}} landed={{lanes.landed}}"},
            "impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}"},
            "commit": {"type": "exec", "cmd": "commit {{task.id}} {{prep.note}}"},
            "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "merge {{lane.branch}}"},
        },
        "flows": {
            "build": [
                {"use": "prepare"},
                {"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"},
                {"use": "finish"},
            ],
            "unit": [{"use": "impl"}, {"use": "commit"}],
            "land": [{"use": "merge"}],
        },
    }
    data.update(over)
    return data


def _policy(max_concurrent: int | None = 5) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {"acct": {"harness": "claude", "max_concurrent": max_concurrent, "models": {"session": "opus"}}},
            "routes": {"task": ["acct"]},
        }
    )


def _engine(
    wf: WorkflowSpec,
    tmp_path: Path,
    tasks: FakeTaskProvider,
    harness: FakeHarness,
    execs: Any,
    *,
    router: PolicyRouter | None = None,
    workspace: Any = None,
    land: bool = True,
) -> StepEngine:
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=router if router is not None else PolicyRouter(_policy()),
        tasks=tasks,
        workspace=workspace or FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: harness,
        exec_runner=execs,
        land=land,
    )


def _wave(engine: StepEngine, only: str | None = None) -> WaveOutcome:
    return asyncio.run(engine.run_wave(only_task=only))


def _events(path: Path) -> list[Any]:
    return EventJournal(path.parent).read_events()


def _unit_runs(outcome: WaveOutcome) -> dict[str, EventJournal]:
    started = [e for e in _events(outcome.events_path) if isinstance(e, UnitRunStartedEvent)]
    runs_dir = outcome.events_path.parent.parent
    return {e.unit: EventJournal(runs_dir / str(e.run_id)) for e in started}


def _transitions(journal_events: list[Any]) -> list[tuple[str, str]]:
    return [(e.task_id, e.task_event) for e in journal_events if isinstance(e, BoardTransitionEvent)]


# ------------------------------------------------------------------ #1 the wave run and its unit runs


def test_a_wave_runs_its_steps_once_and_its_pool_starts_one_unit_run_per_unit(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"}, {"id": "T-4", "status": "todo"})
    harness, execs = FakeHarness(), Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, harness, execs))

    assert outcome.ok and outcome.landed, outcome.error
    wave_id = outcome.run_id
    events = _events(outcome.events_path)
    started = next(e for e in events if isinstance(e, RunStartedEvent))
    assert started.wave_units == ["T-1", "T-2", "T-3"] and started.only_task is None
    # the wave steps run once each, on the wave lane, and see wave.id
    wave_lane = tmp_path / "lanes" / f"wave-{wave_id}"
    wave_steps = [(c, p) for c, p in execs.calls if c.startswith(("prepare", "finish"))]
    assert [p for _, p in wave_steps] == [wave_lane, wave_lane]
    assert wave_steps[0][0] == f"prepare {wave_id}"
    # `lanes.landed` lists the units in the order they landed; T-1 and T-2 run at once, so either
    # may land first
    finish = re.fullmatch(rf"finish {wave_id} landed='(.*)'", wave_steps[1][0])
    assert finish is not None and sorted(json.loads(finish.group(1))) == ["T-1", "T-2", "T-3"]
    assert sorted(harness.tasks()) == ["T-1", "T-2", "T-3"]
    assert [e.units for e in events if isinstance(e, PoolStartedEvent)] == [["T-1", "T-2", "T-3"]]
    # one journal per unit run, each on its own unit lane, landing on the wave lane
    runs = _unit_runs(outcome)
    assert sorted(runs) == ["T-1", "T-2", "T-3"]
    assert len({j.run_id for j in runs.values()} | {wave_id}) == 4
    for unit_id, journal in runs.items():
        unit_started = next(e for e in journal.read_events() if isinstance(e, RunStartedEvent))
        assert unit_started.only_task == unit_id and unit_started.wave_run == wave_id
        assert journal.reconstruct().status == "completed"
        assert (f"commit {unit_id} from-the-wave", tmp_path / "lanes" / f"lane-{unit_id}") in execs.calls
    merges = [p.name for c, p in execs.calls if c.startswith("merge")]
    assert sorted(merges[:3]) == ["lane-T-1", "lane-T-2", "lane-T-3"]
    assert merges[3:] == [f"wave-{wave_id}"]  # the wave lands once, after its units


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    (repo / "README").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


@pytest.mark.order_free
def test_a_unit_lane_is_cut_from_the_wave_lane_and_lands_on_it_and_the_wave_lands_on_the_base(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    data = _data()
    data["modules"] = {
        "prepare": {"type": "exec", "cmd": "echo {{wave.id}} > wave.txt && git add wave.txt && git commit -qm wave"},
        "impl": {
            "type": "exec",
            "cmd": "test -f wave.txt && echo {{task.id}} > {{task.id}}.txt && git add -A && git commit -qm {{task.id}}",
        },
        "merge": {
            "type": "exec",
            "access": "base-write",
            "lock": "base",
            "cmd": "git -C {{base.dir}} merge -q --ff-only {{lane.branch}}",
        },
    }
    data["flows"] = {
        "build": [{"use": "prepare"}, {"id": "lanes", "type": "pool", "concurrency": 1, "items": "wave.units", "run": "unit"}],
        "unit": [{"use": "impl"}],
        "land": [{"use": "merge"}],
    }
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    engine = StepEngine(
        WorkflowSpec.model_validate(data),
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=build_workspace_provider(repo),
        exec_runner=default_exec_runner,
        installed_harnesses=["claude"],
    )
    outcome = _wave(engine)
    assert outcome.ok and outcome.landed, outcome.error
    assert sorted(p.name for p in repo.iterdir() if p.suffix == ".txt") == ["T-1.txt", "T-2.txt", "wave.txt"]
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["T-2", "T-1", "wave", "base"]
    # each unit lane and the wave lane were released after landing
    assert not (repo / ".dopflow" / "worktrees" / "lane-T-1").exists()
    assert not (repo / ".dopflow" / "worktrees" / f"wave-{outcome.run_id}").exists()


def test_the_build_examples_land_flow_lands_every_concurrent_unit_of_a_pool(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    built = tmp_path / "built"
    merge = load_workflow(EXAMPLES / "build.yaml").modules["merge"].model_dump(exclude_none=True)
    data = _data()
    data["modules"] = {
        "impl": {
            "type": "exec",
            # no unit lands before all three built: their land flows meet
            "cmd": (
                f"mkdir -p {built} && touch {built}/{{{{task.id}}}} && n=0 && "
                f"while [ $(ls {built} | wc -l) -lt 3 ]; do n=$((n+1)); [ $n -lt 1200 ] || exit 1; sleep 0.05; done && "
                "echo {{task.id}} > {{task.id}}.txt && git add -A && git commit -qm {{task.id}}"
            ),
        },
        "merge": merge,
    }
    data["flows"] = {
        "build": [{"id": "lanes", "type": "pool", "concurrency": 3, "items": "wave.units", "run": "unit"}],
        "unit": [{"use": "impl"}],
        "land": [{"use": "merge"}],
    }
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    engine = StepEngine(
        WorkflowSpec.model_validate(data),
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=build_workspace_provider(repo),
        exec_runner=default_exec_runner,
        installed_harnesses=["claude"],
    )
    outcome = _wave(engine)
    assert outcome.ok and outcome.landed, outcome.error
    assert sorted(u.unit_id for u in outcome.units if u.landed) == ["T-1", "T-2", "T-3"]
    assert sorted(p.name for p in repo.iterdir() if p.suffix == ".txt") == ["T-1.txt", "T-2.txt", "T-3.txt"]


@pytest.mark.order_free
def test_dop_run_runs_a_wave_workflow_as_a_wave_and_a_workflow_without_a_pool_in_scheduler_mode(tmp_path: Path) -> None:
    from dopflow.harnesses import register_harness, unregister_harness

    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"}, {"id": "T-2"})
    data = _data()
    for name in ("prepare", "finish", "commit", "merge"):
        data["modules"][name]["cmd"] = "true"
    data["modules"]["prepare"].pop("outputs")
    wave_file = tmp_path / "wave.yaml"
    wave_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    flat = {**data, "flows": {"build": [{"use": "impl"}], "land": [{"use": "merge"}]}}
    flat_file = tmp_path / "flat.yaml"
    flat_file.write_text(yaml.safe_dump(flat), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump(_policy().model_dump(mode="json")), encoding="utf-8")
    harness = FakeHarness()
    register_harness("claude", lambda: harness)
    try:
        args = ["--policy", str(pol_file), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")]
        res = CliRunner().invoke(app, ["run", str(wave_file), "--only", "T-2", *args])
        assert res.exit_code == 0, res.output
        assert "T-2 (lanes): completed, landed on the wave lane" in res.output
        assert "wave run" in res.output and "completed, landed" in res.output
        assert harness.tasks() == ["T-2"]
        res = CliRunner().invoke(app, ["run", str(flat_file), *args])
        assert res.exit_code == 0, res.output
        assert "T-1: completed" in res.output and "scheduler stopped" in res.output
    finally:
        unregister_harness("claude")


def test_pool_concurrency_counts_the_unit_runs_and_the_accounts_cap_it(tmp_path: Path) -> None:
    ids = [{"id": f"T-{n}"} for n in range(1, 6)]
    harness = FakeHarness(together=3)
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 3
    wf = WorkflowSpec.model_validate(data)
    assert _wave(_engine(wf, tmp_path / "a", _tasks(tmp_path / "a.yaml", *ids), harness, Execs())).ok
    assert harness.peak == 3
    capped = FakeHarness(together=2)
    router = PolicyRouter(_policy(max_concurrent=2))
    assert _wave(_engine(wf, tmp_path / "b", _tasks(tmp_path / "b.yaml", *ids), capped, Execs(), router=router)).ok
    assert capped.peak == 2


def test_a_unit_whose_dependency_is_in_the_wave_starts_once_that_unit_landed(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2", "dependencies": ["T-1"]}, {"id": "T-3"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), Execs()))
    assert outcome.ok
    order = [
        (type(e).__name__, e.unit)
        for e in _events(outcome.events_path)
        if isinstance(e, UnitRunStartedEvent | UnitRunEndedEvent)
    ]
    assert order.index(("UnitRunEndedEvent", "T-1")) < order.index(("UnitRunStartedEvent", "T-2"))


@pytest.mark.order_free
def test_hard_paths_keep_units_with_overlapping_paths_apart(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "paths": ["src/a"]}, {"id": "T-2", "paths": ["src/a/b.py"]})
    harness = FakeHarness(delay=0.05)
    assert _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, harness, Execs())).ok
    assert harness.peak == 1


# ------------------------------------------------------------------ #2 a failing unit, the pool's outputs, transitions


def test_a_failing_unit_leaves_its_siblings_running_and_the_pool_names_landed_and_not_landed(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"}, {"id": "T-4", "dependencies": ["T-2"]})
    data = _data()
    data["modules"]["report"] = {"type": "exec", "cmd": "report {{lanes.not_landed}}"}
    data["flows"]["build"].insert(2, {"use": "report", "when": "lanes.not_landed"})
    harness = FakeHarness(fail={"T-2"})
    execs = Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, harness, execs))

    assert outcome.ok and outcome.landed, outcome.error
    assert sorted(harness.tasks()) == ["T-1", "T-2", "T-3"]
    ended = {e.unit: (e.status, e.landed) for e in _events(outcome.events_path) if isinstance(e, UnitRunEndedEvent)}
    assert ended == {
        "T-1": ("ok", True),
        "T-2": ("failed", False),
        "T-3": ("ok", True),
        "T-4": ("not_started", False),
    }
    pool_end = next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))
    assert (sorted(pool_end.landed), pool_end.not_landed) == (["T-1", "T-3"], ["T-2", "T-4"])
    assert """report '["T-2", "T-4"]'""" in execs.cmds()
    t4 = next(u for u in outcome.units if u.unit_id == "T-4")
    assert t4.error == "dependency T-2 did not land on the wave lane"
    # the failed unit's lane stays with its work, the landed ones are released
    assert (tmp_path / "lanes" / "lane-T-2").exists()


def test_transitions_follow_the_wave_start_success_per_pass_landed_when_the_wave_lands(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    data = _data()
    data["tasks"]["transitions"]["landed"] = {"to": "done", "comment": "{{task.id}} landed with wave {{wave.id}}"}
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(fail={"T-2"}), Execs()))
    assert outcome.ok and outcome.landed
    runs = _unit_runs(outcome)
    assert _transitions(runs["T-1"].read_events()) == [("T-1", "start"), ("T-1", "success")]
    assert _transitions(runs["T-2"].read_events()) == [("T-2", "start"), ("T-2", "failure")]
    # landed waits for the wave's landing, and only the units that landed on the wave lane get it
    assert _transitions(_events(outcome.events_path)) == [("T-1", "landed")]
    assert tasks.get_task("T-1").status == "done"
    assert tasks.get_task("T-1").meta["comments"] == [f"T-1 landed with wave {outcome.run_id}"]
    assert tasks.get_task("T-2").status == "blocked"


def test_a_wave_that_fails_after_its_pool_fails_every_landed_task_naming_the_wave_run(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    data = _data()
    data["modules"]["finish"]["cmd"] = "finish"
    data["tasks"]["transitions"]["failure"] = {"to": "blocked", "comment": "{{transition.reason}}"}
    execs = Execs(fail={"finish"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), execs))
    assert not outcome.ok and not outcome.landed
    assert not any(p.name.startswith("wave-") for c, p in execs.calls if c.startswith("merge"))
    # the transitions follow the order the units landed on the wave lane, and T-1 and T-2 run at once
    assert sorted(_transitions(_events(outcome.events_path))) == [("T-1", "failure"), ("T-2", "failure")]
    for tid in ("T-1", "T-2"):
        task = tasks.get_task(tid)
        assert task.status == "blocked"
        assert any(f"dopflow wave run {outcome.run_id} failed" in n for n in task.meta["notes"])


@pytest.mark.order_free
def test_no_land_keeps_the_wave_lane_and_applies_no_landed(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), execs, land=False))
    assert outcome.ok and not outcome.landed
    merges = [p.name for c, p in execs.calls if c.startswith("merge")]
    assert merges == ["lane-T-1"]  # the unit still lands on the wave lane, the wave does not land
    assert _transitions(_events(outcome.events_path)) == []
    assert tasks.get_task("T-1").status == "in_review"


# ------------------------------------------------------------------ #3 a unit run reads the wave's outputs


@pytest.mark.order_free
def test_a_unit_run_reads_the_outputs_of_the_wave_steps_before_its_pool_journaled_at_its_start(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), execs))
    assert outcome.ok
    unit_start = next(e for e in _unit_runs(outcome)["T-1"].read_events() if isinstance(e, RunStartedEvent))
    assert unit_start.wave_outputs == {"prep.note": "from-the-wave"}
    assert "commit T-1 from-the-wave" in execs.cmds()


@pytest.mark.order_free
def test_validate_refuses_a_pool_flow_reading_an_output_of_a_wave_step_after_the_pool() -> None:
    data = _data()
    data["modules"]["finish"]["outputs"] = ["finish.note"]
    data["modules"]["commit"]["cmd"] = "commit {{finish.note}}"
    with pytest.raises(ValidationError, match="output 'finish.note' of wave step 'finish', which runs only after pool 'lanes'"):
        WorkflowSpec.model_validate(data)
    data["modules"]["commit"]["cmd"] = "commit {{prep.note}}"
    WorkflowSpec.model_validate(data)  # an output of a wave step before the pool is fine
    data["flows"]["unit"].append({"use": "impl", "id": "again", "when": "finish.note"})
    with pytest.raises(ValidationError, match="step 'again' when reads output 'finish.note'"):
        WorkflowSpec.model_validate(data)


@pytest.mark.order_free
def test_validate_takes_a_pool_flow_reading_an_output_it_delivers_that_a_later_wave_step_delivers_too() -> None:
    data = _data()
    data["modules"]["finish"]["outputs"] = ["shared.note"]
    data["modules"]["commit"]["cmd"] = "commit {{shared.note}}"
    data["modules"]["impl"]["outputs"] = ["shared.note"]
    WorkflowSpec.model_validate(data)


@pytest.mark.order_free
def test_validate_refuses_a_pool_flow_file_tasks_step_reading_an_output_of_a_wave_step_after_the_pool() -> None:
    data = _data()
    data["modules"]["finish"]["outputs"] = ["finish.note"]
    data["modules"]["plan"] = {"type": "agent", "prompt": "Plan", "outputs": ["plan.drafts"]}
    data["flows"]["unit"] += [
        {"use": "plan"},
        {"id": "file", "type": "file-tasks", "from": "plan.drafts", "into": "plan.created", "labels": ["{{finish.note}}"]},
    ]
    with pytest.raises(ValidationError, match="step 'file' labels reads output 'finish.note' of wave step 'finish'"):
        WorkflowSpec.model_validate(data)


@pytest.mark.order_free
def test_validate_refuses_a_pool_flow_reading_the_created_tasks_of_a_file_tasks_wave_step_after_the_pool() -> None:
    data = _data()
    data["modules"]["plan"] = {"type": "agent", "prompt": "Plan", "outputs": ["plan.drafts"]}
    data["flows"]["build"] += [
        {"use": "plan"},
        {"id": "file", "type": "file-tasks", "from": "plan.drafts", "into": "plan.created"},
    ]
    data["modules"]["commit"]["cmd"] = "commit {{plan.created}}"
    with pytest.raises(ValidationError, match="reads output 'plan.created' of wave step 'file', which runs only after pool 'lanes'"):
        WorkflowSpec.model_validate(data)


# ------------------------------------------------------------------ #4 the validator and the run-start refusals


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["modules"]["finish"].update(cmd="finish {{task.id}}"), "module 'finish' cmd reads task.id"),
        (lambda d: d["flows"]["build"][2].update(when="unit.tier"), "step 'finish' when reads unit.tier"),
        (lambda d: d["modules"]["merge"].update(cmd="merge {{task.title}}"), "module 'merge' cmd reads task.title"),
        (
            lambda d: (
                d["modules"].update(plan={"type": "exec", "cmd": "plan {{wave.id}}", "outputs": ["plan.drafts"]}),
                d["flows"]["build"].insert(
                    1,
                    {"use": "plan"},
                ),
                d["flows"]["build"].insert(
                    2,
                    {"id": "file", "type": "file-tasks", "from": "plan.drafts", "into": "plan.created", "labels": ["for-{{task.id}}"]},
                ),
            ),
            "step 'file' labels reads task.id",
        ),
        (lambda d: d.update(scheduler={"land": "land", "concurrency": 2}), "scheduler.concurrency"),
        (lambda d: d["scheduler"].pop("land"), "needs scheduler.land"),
        (
            lambda d: d["flows"]["unit"].append({"id": "inner", "type": "pool", "items": "wave.units", "run": "land"}),
            "nests no pools",
        ),
    ],
)
def test_validate_refuses_what_a_wave_workflow_does_not_take(change: Any, message: str) -> None:
    data = _data()
    change(data)
    with pytest.raises(ValidationError, match=message):
        WorkflowSpec.model_validate(data)


@pytest.mark.order_free
def test_task_names_stay_free_in_a_pool_flow_and_in_a_workflow_without_a_pool() -> None:
    WorkflowSpec.model_validate(_data())  # commit and impl read task.id inside the pool's flow
    flat = _data(flows={"build": [{"use": "finish"}, {"use": "impl"}], "land": [{"use": "merge"}]})
    flat["modules"]["finish"]["cmd"] = "finish {{task.id}}"
    flat["scheduler"] = {"land": "land", "concurrency": 2}
    assert not WorkflowSpec.model_validate(flat).is_wave


@pytest.mark.order_free
def test_lane_concurrency_is_gone_and_the_scheduler_mode_counts_scheduler_concurrency_else_one() -> None:
    assert not hasattr(WorkflowSpec, "lane_concurrency")
    flat = WorkflowSpec.model_validate(_data(flows={"build": [{"use": "impl"}], "land": [{"use": "merge"}]}))
    assert flat.lane_count() == (1, "default, no scheduler.concurrency")


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("items", "message"),
    [
        ("finish.ids", "items: finish.ids, which is no output a wave step before the pool delivers"),
        ("plan.nope", "items: plan.nope, which is no output a wave step before the pool delivers"),
        ("plan.ids or wave.units", "items: names one output"),
    ],
)
def test_validate_refuses_pool_items_that_no_earlier_wave_step_delivers(items: str, message: str) -> None:
    data = _fix_data()
    data["modules"]["finish"]["outputs"] = ["finish.ids"]
    data["flows"]["build"][3]["items"] = items
    with pytest.raises(ValidationError, match=re.escape(message)):
        WorkflowSpec.model_validate(data)
    for good in ("plan.ids", "lanes.not_landed", "wave.units"):
        data["flows"]["build"][3]["items"] = good
        WorkflowSpec.model_validate(data)


# ------------------------------------------------------------------ items from a declared output


class PlanExecs(Execs):
    """`plan` files the tasks `create` lists on the board and delivers `ids` as `plan.ids`."""

    def __init__(self, tasks: FakeTaskProvider, ids: Any, create: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.tasks, self.ids, self.create = tasks, ids, create or []

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd.startswith("plan"):
            self.calls.append((cmd, cwd))
            for spec in self.create:
                self.tasks.create_task(TaskSpec.model_validate(spec))
            return ExecResult(0, stdout=json.dumps({"plan.ids": self.ids}))
        return await super().__call__(cmd, cwd, env, **kw)


def _fix_data() -> dict[str, Any]:
    """A wave whose second pool `fixes` runs the tasks `plan` names in `plan.ids`."""
    data = _data()
    data["modules"]["plan"] = {"type": "exec", "cmd": "plan {{wave.id}}", "outputs": ["plan.ids"]}
    data["modules"]["finish"]["cmd"] = "finish {{wave.id}} fixed={{fixes.landed}} not={{fixes.not_landed}}"
    data["flows"]["build"] = [
        {"use": "prepare"},
        {"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"},
        {"use": "plan"},
        {"id": "fixes", "type": "pool", "concurrency": 2, "items": "plan.ids", "run": "unit"},
        {"use": "finish"},
    ]
    return data


@pytest.mark.order_free
def test_a_pool_with_items_from_a_declared_output_starts_one_unit_run_per_unit_the_intake_keeps(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "TASK-1"},
        {"id": "TASK-2", "status": "todo"},
    )
    # plan files TASK-3 (ready, after TASK-1 of the wave) and TASK-4 (todo), and names an unknown task
    execs = PlanExecs(
        tasks,
        ["TASK-3", "TASK-4", "TASK-2", "TASK-404", "TASK-3"],
        create=[
            {"title": "fix one", "status": "ready", "dependencies": ["TASK-1"]},
            {"title": "fix two", "status": "todo"},
        ],
    )
    harness = FakeHarness()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_fix_data()), tmp_path, tasks, harness, execs))

    assert outcome.ok and outcome.landed, outcome.error
    events = _events(outcome.events_path)
    pools = [e for e in events if isinstance(e, PoolStartedEvent)]
    assert [(p.node_id, p.items, p.units) for p in pools] == [
        ("build/lanes", "wave.units", ["TASK-1"]),
        ("build/fixes", "plan.ids", ["TASK-3"]),
    ]
    kept = {k.task: k.reason for k in pools[1].kept_out}
    assert list(kept) == ["TASK-4", "TASK-2", "TASK-404"]
    assert kept["TASK-4"] == kept["TASK-2"] == "status todo, intake takes ready"
    assert kept["TASK-404"].startswith("not on the board")
    assert sorted(harness.tasks()) == ["TASK-1", "TASK-3"]
    # TASK-3 depends on TASK-1, which landed on the wave lane in the first pool, so it starts
    assert {u.unit_id: u.status for u in outcome.units} == {"TASK-1": "ok", "TASK-3": "ok"}
    assert f"finish {outcome.run_id} fixed='[\"TASK-3\"]' not='[]'" in execs.cmds()
    assert tasks.get_task("TASK-3").status == "done" and tasks.get_task("TASK-4").status == "todo"


def test_the_board_decides_whatever_the_output_names(tmp_path: Path) -> None:
    # a task the wave already ran is no longer ready, so naming it again starts no second unit run
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    execs = PlanExecs(tasks, ["T-1", "T-2"])
    harness = FakeHarness()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_fix_data()), tmp_path, tasks, harness, execs))
    assert outcome.ok, outcome.error
    assert sorted(harness.tasks()) == ["T-1", "T-2"]
    fixes = [e for e in _events(outcome.events_path) if isinstance(e, PoolStartedEvent)][1]
    assert fixes.units == [] and [k.task for k in fixes.kept_out] == ["T-1", "T-2"]
    assert all(k.reason.startswith("status in_review") for k in fixes.kept_out)


@pytest.mark.order_free
def test_an_empty_list_starts_no_unit_run_and_the_pool_ends_ok(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = PlanExecs(tasks, [])
    outcome = _wave(_engine(WorkflowSpec.model_validate(_fix_data()), tmp_path, tasks, FakeHarness(), execs))
    assert outcome.ok and outcome.landed, outcome.error
    events = _events(outcome.events_path)
    fixes_started = [e for e in events if isinstance(e, PoolStartedEvent) and e.node_id == "build/fixes"]
    assert [(e.units, e.kept_out) for e in fixes_started] == [([], [])]
    assert not [e for e in events if isinstance(e, UnitRunStartedEvent) and e.node_id == "build/fixes"]
    fixes_ended = [e for e in events if isinstance(e, PoolEndedEvent) and e.node_id == "build/fixes"]
    assert [(e.landed, e.not_landed) for e in fixes_ended] == [([], [])]
    assert f"finish {outcome.run_id} fixed='[]' not='[]'" in execs.cmds()


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("ids", "message"),
    [
        ("TASK-3", "items: plan.ids is no list of task IDs"),
        ([1, 2], "items: plan.ids is no list of task IDs"),
        (None, "items: plan.ids is no list of task IDs"),
    ],
)
def test_a_pool_whose_items_is_no_list_of_task_ids_fails_the_wave(tmp_path: Path, ids: Any, message: str) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = PlanExecs(tasks, ids)
    outcome = _wave(_engine(WorkflowSpec.model_validate(_fix_data()), tmp_path, tasks, FakeHarness(), execs))
    assert not outcome.ok and message in (outcome.error or "")
    assert not any(c.startswith("finish") for c in execs.cmds())


@pytest.mark.order_free
def test_a_provider_error_reading_a_pool_task_fails_the_wave_instead_of_keeping_it_out(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = PlanExecs(tasks, ["T-7"])
    real = tasks.get_task

    def get_task(task_id: str) -> Any:
        if task_id == "T-7":
            raise RuntimeError("backlog CLI failed")
        return real(task_id)

    tasks.get_task = get_task  # type: ignore[method-assign]
    outcome = _wave(_engine(WorkflowSpec.model_validate(_fix_data()), tmp_path, tasks, FakeHarness(), execs))
    assert not outcome.ok and not outcome.landed
    assert "pool 'fixes' cannot read task T-7 from the board: RuntimeError: backlog CLI failed" in (outcome.error or "")
    assert not any(c.startswith("finish") for c in execs.cmds())


@pytest.mark.order_free
def test_a_pool_whose_items_output_was_never_delivered_fails_the_wave(tmp_path: Path) -> None:
    data = _fix_data()
    data["flows"]["build"][2]["when"] = "lanes.not_landed"  # plan is skipped: every unit landed
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), PlanExecs(tasks, [])))
    assert not outcome.ok
    assert "items: plan.ids, which no step delivered" in (outcome.error or "")
    data["flows"]["build"][3]["when"] = "lanes.not_landed"  # the pool skips with it
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path / "again", _tasks(tmp_path / "t2.yaml", {"id": "T-1"}), FakeHarness(), Execs()))
    assert outcome.ok, outcome.error


@pytest.mark.order_free
def test_dop_run_refuses_a_new_wave_while_another_workflows_wave_is_interrupted_and_names_dop_close(
    tmp_path: Path,
) -> None:
    wf = WorkflowSpec.model_validate(_data())
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    old = EventJournal(tmp_path / "runs" / "20261211-0900-aaaa")
    old.append(RunStartedEvent(run_id=old.run_id, workflow="other", entry="build", wave_units=["T-1"]))
    execs = Execs()
    with pytest.raises(WaveRefused, match=f"wave run {old.run_id} of workflow 'other' is interrupted.*dop close {old.run_id}"):
        _wave(_engine(wf, tmp_path, tasks, FakeHarness(), execs))
    assert execs.calls == []
    close_run(tmp_path / "runs", old.run_id)
    assert _wave(_engine(wf, tmp_path, tasks, FakeHarness(), execs)).ok


@pytest.mark.order_free
def test_dop_resume_on_a_wave_workflow_names_another_workflows_interrupted_wave_for_dop_close(tmp_path: Path) -> None:
    wave_file = tmp_path / "wave.yaml"
    wave_file.write_text(yaml.safe_dump(_data()), encoding="utf-8")
    runs = tmp_path / "runs"
    old = EventJournal(runs / "20261211-0900-aaaa")
    old.append(RunStartedEvent(run_id=old.run_id, workflow="other", entry="build", wave_units=["T-1"]))
    res = CliRunner().invoke(app, ["resume", str(wave_file), "--runs-dir", str(runs)])
    assert res.exit_code == 1
    assert f"dop close {old.run_id}" in " ".join(res.output.split())


@pytest.mark.order_free
def test_a_wave_step_sees_no_task(tmp_path: Path) -> None:
    data = _data()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    engine = _engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), Execs())
    outcome = _wave(engine)
    started = [e for e in _events(outcome.events_path) if isinstance(e, NodeStartedEvent)]
    assert [e.node_id for e in started] == ["build/prepare", "build/finish", "land/merge"]
    journal = EventJournal(outcome.events_path.parent)
    ctx = engine._context(engine.tasks.get_task("T-1"), fresh=True, outputs={}, journal=journal)  # type: ignore[union-attr]
    landed = [{"id": "T-1", "title": "T-1", "description": "", "criteria": [], "rulings": []}]
    assert ctx["wave"]["landed_tasks"] == landed
    assert ctx["task"] == {} and ctx["wave"] == {"id": outcome.run_id, "units": ["T-1"], "landed_tasks": landed}


# ------------------------------------------------------------------ #5 the example


@pytest.mark.order_free
def test_the_build_example_is_a_wave_workflow_whose_wave_steps_name_the_wave() -> None:
    wf = load_workflow(EXAMPLES / "build.yaml")
    assert wf.is_wave and wf.scheduler.land
    assert "{{wave.id}}" in (wf.modules["fixme-commit"].cmd or "")
    assert [s.step_id for _, s in wf.wave_pools()] == ["build-lanes", "fix-lanes"]


@pytest.mark.order_free
def test_status_json_names_the_running_wave(tmp_path: Path) -> None:
    from dopflow.journal import find_open_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "scheduler.json").write_text(
        json.dumps({"pid": os.getpid(), "wave": "w-1", "stopped_at": None, "units": {}}), encoding="utf-8"
    )
    wave = EventJournal(runs / "w-1")
    wave.append(RunStartedEvent(run_id="w-1", workflow="wave-demo", entry="build", wave_units=[]))
    assert [j.run_id for j, _ in find_open_runs(runs)] == ["w-1"]


@pytest.mark.order_free
def test_plan_names_the_wave_and_each_pools_concurrency(tmp_path: Path) -> None:
    wave_file = tmp_path / "wave.yaml"
    wave_file.write_text(yaml.safe_dump(_data()), encoding="utf-8")
    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"})
    res = CliRunner().invoke(
        app, ["plan", str(wave_file), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--harness", "claude"]
    )
    assert res.exit_code == 0, res.output
    assert "Wave: dop run runs one wave run; unit runs at once per pool: lanes 2" in " ".join(res.output.split())


# ------------------------------------------------------------------ prompt files, live waves, closing a wave


def _prompted(tmp_path: Path, finish_prompt: str, impl_prompt: str) -> Path:
    data = _data()
    data["modules"]["finish"] = {"type": "agent", "prompt": "prompts/finish.md", "outputs": ["finish.note"]}
    data["modules"]["impl"]["prompt"] = "prompts/impl.md"
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "finish.md").write_text(finish_prompt, encoding="utf-8")
    (tmp_path / "prompts" / "impl.md").write_text(impl_prompt, encoding="utf-8")
    wf_file = tmp_path / "wave.yaml"
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    return wf_file


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("finish_prompt", "impl_prompt", "message"),
    [
        (
            "Review {{task.id}} of wave {{wave.id}}",
            "Implement {{task.id}}",
            "module 'finish' prompt file 'prompts/finish.md' reads task.id, but a wave step has no task",
        ),
        (
            "Review wave {{wave.id}}",
            "Implement {{task.id}} after {{finish.note}}",
            (
                "module 'impl' prompt file 'prompts/impl.md' reads output 'finish.note' of wave step 'finish', "
                "which runs only after pool 'lanes'"
            ),
        ),
    ],
)
def test_a_prompt_file_that_reads_what_its_side_of_the_wave_lacks_fails_validate_and_run(
    tmp_path: Path, finish_prompt: str, impl_prompt: str, message: str
) -> None:
    wf_file = _prompted(tmp_path, finish_prompt, impl_prompt)
    res = CliRunner().invoke(app, ["validate", str(wf_file)])
    assert res.exit_code == 1, res.output
    assert message in " ".join(res.output.split())
    execs = Execs()
    engine = _engine(load_workflow(wf_file), tmp_path, _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}), FakeHarness(), execs)
    engine.workflow_dir = tmp_path
    with pytest.raises(WaveRefused, match=re.escape(message)):
        _wave(engine)
    assert execs.calls == []


@pytest.mark.order_free
def test_prompt_files_that_read_their_own_side_of_the_wave_validate(tmp_path: Path) -> None:
    wf_file = _prompted(tmp_path, "Review wave {{wave.id}}: {{prep.note}}", "Implement {{task.id}}: {{prep.note}}")
    res = CliRunner().invoke(app, ["validate", str(wf_file)])
    assert res.exit_code == 0, res.output


@pytest.mark.order_free
def test_a_wave_another_process_runs_is_reported_as_running_not_interrupted(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    live = EventJournal(runs / "20261211-0900-aaaa")
    live.append(RunStartedEvent(run_id=live.run_id, workflow="wave-demo", entry="build", wave_units=["T-1"]))
    (runs / "scheduler.json").write_text(
        json.dumps({"pid": os.getppid(), "wave": live.run_id, "stopped_at": None, "units": {}}), encoding="utf-8"
    )
    assert interrupted_waves(runs) == []
    engine = _engine(
        WorkflowSpec.model_validate(_data()), tmp_path, _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}), FakeHarness(), Execs()
    )
    with pytest.raises(WaveRefused, match="another scheduler"):
        _wave(engine)


@pytest.mark.order_free
def test_closing_an_interrupted_wave_closes_its_open_unit_runs_and_the_refusal_names_them(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    wave = EventJournal(runs / "20261211-0900-aaaa")
    wave.append(RunStartedEvent(run_id=wave.run_id, workflow="wave-demo", entry="build", wave_units=["T-1", "T-2"]))
    unit = EventJournal(runs / "20261211-0901-bbbb")
    unit.append(RunStartedEvent(run_id=unit.run_id, workflow="wave-demo", entry="build", only_task="T-1", wave_run=wave.run_id))
    message = interrupted_wave_message(runs, wave)
    assert f"dop close {wave.run_id}" in message and f"{unit.run_id} (T-1)" in message
    assert "board status" in message

    res = CliRunner().invoke(app, ["close", wave.run_id, "--runs-dir", str(runs)])
    assert res.exit_code == 0, res.output
    assert f"unit run {unit.run_id} closed with its wave" in " ".join(res.output.split())
    assert wave.reconstruct().status == "closed"
    assert unit.reconstruct().status == "closed"
    assert interrupted_waves(runs) == []


def test_wave_cli_concurrency_overrides_each_pools_concurrency_and_accounts_cap_it(tmp_path: Path) -> None:
    from dopflow.harnesses import register_harness, unregister_harness

    data = _data()
    data["modules"]["prepare"]["cmd"] = """printf '{"prep.note": "ok"}'"""
    for name in ("commit", "finish", "merge"):
        data["modules"][name]["cmd"] = "true"
    data["flows"]["build"][1]["concurrency"] = 3
    wave_file = tmp_path / "wave.yaml"
    wave_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    # --concurrency 1 overrides the pool's concurrency: 3
    tasks_one = tmp_path / "tasks-one.yaml"
    _tasks(tasks_one, {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    pol_four = tmp_path / "policy-four.yaml"
    pol_four.write_text(yaml.safe_dump(_policy(max_concurrent=4).model_dump(mode="json")), encoding="utf-8")
    harness_one = FakeHarness(delay=0.05)
    register_harness("claude", lambda: harness_one)
    try:
        res = CliRunner().invoke(
            app,
            [
                "run",
                str(wave_file),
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
    assert harness_one.peak == 1

    # the accounts' combined max_concurrent still caps --concurrency on a wave workflow
    tasks_cap = tmp_path / "tasks-cap.yaml"
    _tasks(tasks_cap, {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"}, {"id": "T-4"})
    pol_two = tmp_path / "policy-two.yaml"
    pol_two.write_text(yaml.safe_dump(_policy(max_concurrent=2).model_dump(mode="json")), encoding="utf-8")
    harness_cap = FakeHarness(together=2)
    register_harness("claude", lambda: harness_cap)
    try:
        res = CliRunner().invoke(
            app,
            [
                "run",
                str(wave_file),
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
    assert harness_cap.peak == 2

    # dop plan shows the effective pool concurrency and names --concurrency as its source
    plan_one = CliRunner().invoke(
        app,
        [
            "plan",
            str(wave_file),
            "--concurrency",
            "1",
            "--tasks",
            str(tasks_one),
            "--repo",
            str(tmp_path),
            "--harness",
            "claude",
        ],
        env={"COLUMNS": "200"},
    )
    assert plan_one.exit_code == 0, plan_one.output
    assert "lanes 1 (--concurrency)" in " ".join(plan_one.output.split())

    plan_cap = CliRunner().invoke(
        app,
        [
            "plan",
            str(wave_file),
            "--concurrency",
            "4",
            "--policy",
            str(pol_two),
            "--tasks",
            str(tasks_one),
            "--repo",
            str(tmp_path),
        ],
        env={"COLUMNS": "200"},
    )
    assert plan_cap.exit_code == 0, plan_cap.output
    assert (
        "lanes 2 (--concurrency 4, capped by the accounts' combined max_concurrent 2)"
        in " ".join(plan_cap.output.split())
    )


# ------------------------------------------------------------------ the task while a lane lands, the landed tasks of a wave


def _landing(tmp_path: Path, land_prompt: str, **modules: Any) -> Path:
    """The demo wave whose land flow runs the agent `settle` before the merge, with its prompt in a file."""
    data = _data()
    data["modules"]["settle"] = {"type": "agent", "requires": "llm(task)", "prompt": "prompts/settle.md"}
    for name, change in modules.items():
        data["modules"][name].update(change)
    data["flows"]["land"].insert(0, {"use": "settle"})
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "settle.md").write_text(land_prompt, encoding="utf-8")
    wf_file = tmp_path / "wave.yaml"
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    return wf_file


def _run_file(wf_file: Path, tasks: FakeTaskProvider) -> tuple[WaveOutcome, FakeHarness, Execs]:
    harness, execs = FakeHarness(), Execs()
    engine = _engine(load_workflow(wf_file), wf_file.parent, tasks, harness, execs)
    engine.workflow_dir = wf_file.parent
    return _wave(engine), harness, execs


@pytest.mark.order_free
def test_a_land_prompt_reads_the_landing_task_and_nothing_when_the_wave_lands(tmp_path: Path) -> None:
    wf_file = _landing(tmp_path, "Settle [{{task.id}}|{{task.title}}|{{unit.id}}|{{task.criteria}}]")
    res = CliRunner().invoke(app, ["validate", str(wf_file)])
    assert res.exit_code == 0, res.output
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "title": "Dots", "criteria": ["a dot shows"]})
    outcome, harness, _ = _run_file(wf_file, tasks)
    assert outcome.ok and outcome.landed, outcome.error
    settled = [r.prompt for r in harness.calls if r.prompt.startswith("Settle")]
    assert settled == ["Settle [T-1|Dots|T-1|#1 [verifier: agent] a dot shows]", "Settle [|||]"]


@pytest.mark.order_free
def test_a_land_prompt_that_a_wave_step_also_runs_may_not_read_the_task(tmp_path: Path) -> None:
    wf_file = _landing(tmp_path, "Settle {{task.id}}")
    data = yaml.safe_load(wf_file.read_text(encoding="utf-8"))
    data["flows"]["build"].append({"use": "settle"})
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf_file)])
    assert res.exit_code == 1, res.output
    assert "prompt file 'prompts/settle.md' reads task.id, but a wave step has no task" in " ".join(res.output.split())


@pytest.mark.order_free
@pytest.mark.parametrize("key", ["requires", "prompt"])
def test_a_land_module_reads_the_task_in_its_prompt_file_only(tmp_path: Path, key: str) -> None:
    value = {"requires": "llm(task:{{task.tier}})", "prompt": "prompts/{{task.kind}}.md"}[key]
    wf_file = _landing(tmp_path, "Settle", settle={key: value})
    with pytest.raises(ValidationError, match=f"module 'settle' {key} reads task"):
        load_workflow(wf_file)


def test_a_wave_step_reads_the_landed_tasks_with_title_and_criteria(tmp_path: Path) -> None:
    data = _data()
    data["modules"]["prepare"]["cmd"] = "prepare {{wave.landed_tasks}}"
    data["modules"]["finish"]["cmd"] = "finish {{wave.landed_tasks}}"
    data["modules"]["commit"]["cmd"] = "commit {{task.id}} [{{wave.landed_tasks}}]"
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "title": "Dots", "criteria": ["a dot shows", "it clears"]},
        {"id": "T-2", "title": "Broken"},
    )
    execs = Execs()
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(fail={"T-2"}), execs))
    assert outcome.landed, outcome.error
    listed = json.dumps(
        [{"id": "T-1", "title": "Dots", "description": "", "criteria": ["a dot shows", "it clears"], "rulings": []}]
    )
    assert "prepare '[]'" in execs.cmds()
    assert f"finish '{listed}'" in execs.cmds()
    assert "commit T-1 []" in execs.cmds()


@pytest.mark.order_free
def test_a_landed_task_the_provider_cannot_read_keeps_its_id(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "title": "Dots"})
    engine = _engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), Execs())
    assert engine._landed_tasks(["GONE", "T-1"]) == [
        {"id": "GONE"},
        {"id": "T-1", "title": "Dots", "description": "", "criteria": [], "rulings": []},
    ]


@pytest.mark.order_free
def test_a_landed_task_carries_its_description_and_only_the_ruling_paragraphs_of_its_notes(tmp_path: Path) -> None:
    notes = (
        "Plan: build it in two steps.\n\n"
        "Ruling (author, 2026-12-17): one walk per wave,\nheadless.\n\n"
        "Operator, 2026-12-18 (build round): leave the trial open.\n\n"
        "Author ruling (2026-12-19): keep the dots.\n\n"
        "Rulings are listed elsewhere.\n\n"
        "Author rulings are pending.\n\n"
        "Built 2026-12-18: the Operator said nothing new."
    )
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "title": "Dots", "description": "Show dots.", "meta": {"notes": notes}},
        {"id": "T-2", "title": "Plain", "meta": {"notes": ["Ruling: a list", "Operator: of notes", "other"]}},
        {"id": "T-3", "title": "Bare"},
    )
    engine = _engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), Execs())
    one, two, three = engine._landed_tasks(["T-1", "T-2", "T-3"])
    assert one["description"] == "Show dots."
    assert one["rulings"] == [
        "Ruling (author, 2026-12-17): one walk per wave,\nheadless.",
        "Operator, 2026-12-18 (build round): leave the trial open.",
        "Author ruling (2026-12-19): keep the dots.",
    ]
    assert two["rulings"] == ["Ruling: a list", "Operator: of notes"]
    assert three["rulings"] == []


@pytest.mark.order_free
def test_a_wave_whose_templates_do_not_name_the_landed_tasks_reads_no_board_for_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(StepEngine, "_landed_tasks", lambda self, ids: asked.append(list(ids)) or [])
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), Execs()))
    assert outcome.ok and asked == []


# ------------------------------------------------------------------ the board commit of an ended run


class _CommittingTasks(FakeTaskProvider):
    """Notes, per `commit_writes` call, its reason and the board writes made until then."""

    def __init__(self, tasks: list[dict[str, Any]], error: Exception | None = None) -> None:
        super().__init__(tasks)
        self.commits: list[tuple[str, int]] = []
        self.error = error

    def commit_writes(self, reason: str) -> None:
        self.commits.append((reason, len(self.status_updates)))
        if self.error is not None:
            raise self.error


def test_each_unit_run_commits_its_board_writes_and_the_wave_run_after_them(tmp_path: Path) -> None:
    tasks = _CommittingTasks([{"id": i, "title": i, "status": "ready"} for i in ("T-1", "T-2")])
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), Execs()))
    assert outcome.ok, outcome.error
    unit_reasons = {f"dopflow run {j.run_id}" for j in _unit_runs(outcome).values()}
    assert {reason for reason, _ in tasks.commits[:-1]} == unit_reasons and len(unit_reasons) == 2
    # the last commit follows every write, the wave's `landed` transitions included
    assert tasks.commits[-1] == (f"dopflow wave run {outcome.run_id}", len(tasks.status_updates))


@pytest.mark.order_free
def test_a_run_that_crashes_commits_its_board_writes_and_a_failing_commit_keeps_the_outcome(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Crashing(FakeHarness):
        async def _run_session(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
            raise RuntimeError("simulated crash")

    item = {"id": "T-1", "title": "T-1", "status": "ready"}
    data = _data(entry="unit", flows={"unit": [{"use": "impl"}], "land": [{"use": "merge"}]})
    crashed = _CommittingTasks([item])
    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(
            _engine(WorkflowSpec.model_validate(data), tmp_path / "a", crashed, Crashing(), Execs()).run(only_task="T-1")
        )
    assert crashed.commits == [("dopflow run of T-1", 1)]

    refused = _CommittingTasks([item], error=RuntimeError("no repo"))
    outcome = asyncio.run(
        _engine(WorkflowSpec.model_validate(data), tmp_path / "b", refused, FakeHarness(), Execs()).run(only_task="T-1")
    )
    assert outcome.ok, outcome.error
    assert "stay uncommitted: no repo" in caplog.text


class _ScopedCommittingTasks(FakeTaskProvider):
    """Records `(reason, scope)` for every `commit_writes` call."""

    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        super().__init__(tasks)
        self.commits: list[tuple[str, str]] = []

    def commit_writes(self, reason: str, *, scope: str = "run") -> None:
        self.commits.append((reason, scope))


def test_engine_passes_commit_scope_for_unit_wave_and_standalone_runs(tmp_path: Path) -> None:
    tasks = _ScopedCommittingTasks([{"id": i, "title": i, "status": "ready"} for i in ("T-1", "T-2")])
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path / "w", tasks, FakeHarness(), Execs()))
    assert outcome.ok, outcome.error
    assert [scope for _, scope in tasks.commits] == ["unit", "unit", "wave"]

    standalone = _ScopedCommittingTasks([{"id": "T-1", "title": "T-1", "status": "ready"}])
    data = _data(entry="unit", flows={"unit": [{"use": "impl"}], "land": [{"use": "merge"}]})
    res = asyncio.run(
        _engine(WorkflowSpec.model_validate(data), tmp_path / "s", standalone, FakeHarness(), Execs()).run(
            only_task="T-1"
        )
    )
    assert res.ok, res.error
    assert [scope for _, scope in standalone.commits] == ["run"]


def _backlog_board_repo(root: Path, *task_ids: str) -> Path:
    """A git-initialized Backlog.md board with `task_ids` in Ready."""
    tasks_dir = root / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    for tid in task_ids:
        (tasks_dir / f"{tid.lower()} - {tid}.md").write_text(
            f"---\nid: {tid}\ntitle: {tid}\nstatus: Ready\nlabels: []\ndependencies: []\n---\n",
            encoding="utf-8",
        )
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Fixture"),
        ("config", "user.email", "fixture@example.invalid"),
        ("add", "."),
        ("commit", "-qm", "start"),
    ):
        subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True, text=True)
    return root


def _fake_backlog_edit(args: list[str], cwd: Path) -> str:
    """Minimal `backlog task edit` that updates front-matter `status:` and appends a marker line."""
    tid = args[2]
    path = next((cwd / ".backlog" / "tasks").glob(f"{tid.lower()} - *.md"))
    text = path.read_text(encoding="utf-8")
    if "-s" in args:
        new_status = args[args.index("-s") + 1]
        text = re.sub(r"^status: .*$", f"status: {new_status}", text, count=1, flags=re.MULTILINE)
    path.write_text(text + f"<!-- {' '.join(args[3:])} -->\n", encoding="utf-8")
    return ""


def _board_git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def test_wave_with_backlog_md_commit_wave_makes_one_board_commit_holding_both_tasks_done(tmp_path: Path) -> None:
    from dopflow_backlog_md.provider import BacklogMdProvider

    board = _backlog_board_repo(tmp_path / "board", "TASK-1", "TASK-2")
    wf = WorkflowSpec.model_validate(_data())
    provider = BacklogMdProvider(board, rules=wf.rules(), command=_fake_backlog_edit, commit="wave")

    commits_before_wave_end: list[str] = []

    class ObservingExecs(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
            if cmd.startswith("finish"):
                commits_before_wave_end.append(_board_git(board, "rev-list", "--count", "HEAD"))
            return await super().__call__(cmd, cwd, env, **kwargs)

    outcome = _wave(_engine(wf, tmp_path / "run", provider, FakeHarness(), ObservingExecs()))
    assert outcome.ok, outcome.error
    # neither unit run committed the board before the wave ended
    assert commits_before_wave_end == ["1"]
    # after the wave lands, exactly one board commit holds both tasks as Done
    assert _board_git(board, "rev-list", "--count", "HEAD") == "2"
    assert _board_git(board, "show", "--name-only", "--format=").splitlines() == [
        ".backlog/tasks/task-1 - TASK-1.md",
        ".backlog/tasks/task-2 - TASK-2.md",
    ]
    for tid in ("TASK-1", "TASK-2"):
        committed = _board_git(board, "show", f"HEAD:.backlog/tasks/{tid.lower()} - {tid}.md")
        assert "\nstatus: Done\n" in committed


def test_wave_with_backlog_md_commit_wave_commits_once_when_wave_fails(tmp_path: Path) -> None:
    from dopflow_backlog_md.provider import BacklogMdProvider

    board = _backlog_board_repo(tmp_path / "board", "TASK-1", "TASK-2")
    wf = WorkflowSpec.model_validate(_data())
    provider = BacklogMdProvider(board, rules=wf.rules(), command=_fake_backlog_edit, commit="wave")

    class FailingFinish(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
            if cmd.startswith("finish"):
                return ExecResult(1, stderr="finish failed")
            return await super().__call__(cmd, cwd, env, **kwargs)

    outcome = _wave(_engine(wf, tmp_path / "run", provider, FakeHarness(), FailingFinish()))
    assert not outcome.ok
    assert _board_git(board, "rev-list", "--count", "HEAD") == "2"
    assert _board_git(board, "show", "--name-only", "--format=").splitlines() == [
        ".backlog/tasks/task-1 - TASK-1.md",
        ".backlog/tasks/task-2 - TASK-2.md",
    ]


def test_standalone_run_with_commit_wave_and_wave_with_commit_true(tmp_path: Path) -> None:
    from dopflow_backlog_md.provider import BacklogMdProvider

    # standalone run outside a wave with commit: wave commits when it ends
    board_single = _backlog_board_repo(tmp_path / "board-single", "TASK-1")
    wf_single = WorkflowSpec.model_validate(
        _data(entry="unit", flows={"unit": [{"use": "impl"}], "land": [{"use": "merge"}]})
    )
    provider_single = BacklogMdProvider(board_single, rules=wf_single.rules(), command=_fake_backlog_edit, commit="wave")
    res = asyncio.run(
        _engine(wf_single, tmp_path / "run-single", provider_single, FakeHarness(), Execs()).run(only_task="TASK-1")
    )
    assert res.ok, res.error
    assert _board_git(board_single, "rev-list", "--count", "HEAD") == "2"

    # wave with commit: true commits after each unit run and after the wave run (as before)
    board_true = _backlog_board_repo(tmp_path / "board-true", "TASK-1", "TASK-2")
    wf_wave = WorkflowSpec.model_validate(_data())
    provider_true = BacklogMdProvider(board_true, rules=wf_wave.rules(), command=_fake_backlog_edit, commit=True)
    outcome = _wave(_engine(wf_wave, tmp_path / "run-true", provider_true, FakeHarness(), Execs()))
    assert outcome.ok, outcome.error
    assert _board_git(board_true, "rev-list", "--count", "HEAD") == "4"


@pytest.mark.order_free
def test_dopflow_yaml_sets_commit_wave() -> None:
    wf = load_workflow(Path(__file__).resolve().parents[1] / "dopflow.yaml")
    assert wf.tasks.options.get("commit") == "wave"


def test_a_unit_run_that_raises_ends_failed_and_its_sibling_still_lands(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    engine = _engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(delay=0), Execs())
    run_unit = engine.run

    async def run(**kwargs: Any) -> Any:
        if kwargs["only_task"] == "T-1":
            raise RuntimeError("disk on fire")
        return await run_unit(**kwargs)

    engine.run = run  # type: ignore[method-assign]
    outcome = _wave(engine)

    assert outcome.ok and outcome.landed, outcome.error
    units = {u.unit_id: u for u in outcome.units}
    assert units["T-2"].landed and units["T-2"].status == "ok"
    assert not units["T-1"].landed and units["T-1"].status == "failed"
    assert units["T-1"].error == "RuntimeError: disk on fire"
