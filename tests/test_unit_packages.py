"""A unit plan splits a unit's tasks into packages and each package runs as one pass (ADR-0005):
a pool's `split:` module delivers `unit.packages`, the engine checks it before the first pass, and a
unit run journals it and keeps it on resume."""

import json
from pathlib import Path
from typing import Any

import pytest
from test_wave import Execs, FakeHarness, _data, _engine, _events, _tasks, _unit_runs, _wave
from test_wave_resume import HangingHarness, _interrupt

from dopflow.engine import ExecResult, ResumeConfigChanged, StepEngine, interrupted_waves
from dopflow.engine.plan import build_plan
from dopflow.engine.resume_config import diff_run_config
from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    NodeStartedEvent,
    PassEndedEvent,
    ResumeConfigChangedEvent,
    RunStartedEvent,
    UnitPlannedEvent,
    UnitRunEndedEvent,
)
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec
from dopflow.unit_plan import PlanRefused, UnitPlan, check_plan, default_plan, parse_plan

pytestmark = [pytest.mark.usefixtures("pool_order"), pytest.mark.order_free]


class PlanExecs(Execs):
    """`split` answers with `plan`; `review` with `criteria`; `commit` records `$DOP_TASK_IDS`; the
    commit of a package in `park` delivers `task.park`."""

    def __init__(
        self,
        plan: dict[str, Any] | None = None,
        *,
        criteria: list[dict[str, Any]] | None = None,
        park: str | None = None,
    ) -> None:
        super().__init__()
        self.plan = plan
        self.criteria = criteria
        self.park = park
        self.task_ids: list[str] = []

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd.startswith("split"):
            self.calls.append((cmd, cwd))
            return ExecResult(0, stdout=json.dumps({"unit.packages": self.plan}))
        if cmd.startswith("review"):
            self.calls.append((cmd, cwd))
            return ExecResult(0, stdout=json.dumps({"review.criteria": self.criteria or []}))
        if cmd.startswith("commit"):
            self.task_ids.append(env["DOP_TASK_IDS"])
            if self.park is not None and f" {self.park} " in f" {cmd} ":
                self.calls.append((cmd, cwd))
                return ExecResult(0, stdout=json.dumps({"task.park": {"reason": "which API?", "kind": "question"}}))
        return await super().__call__(cmd, cwd, env, **kw)

    def splits(self) -> int:
        return sum(1 for c, _ in self.calls if c.startswith("split"))


def _split_data(*, land_per: str | None = None) -> dict[str, Any]:
    data = _data()
    data["units"] = {"by": "parent"}
    data["tasks"]["transitions"]["parked"] = {"to": "blocked"}
    data["modules"]["impl"]["prompt"] = "Implement {{package.tasks}} led by {{task.id}}"
    data["modules"]["split"] = {
        "type": "exec",
        "access": "read-only",
        "cmd": "split {{unit.tasks}}",
        "outputs": ["unit.packages"],
    }
    data["modules"]["review"] = {"type": "exec", "cmd": "review {{package.tasks}}", "outputs": ["review.criteria"]}
    data["modules"]["commit"] = {
        "type": "exec",
        "cmd": "commit {{task.id}} {{package.tasks}}",
        "outputs": ["task.park"],
    }
    data["modules"]["merge"]["cmd"] = "merge {{lane.branch}}"
    pool: dict[str, Any] = {
        "id": "lanes", "type": "pool", "concurrency": 1, "items": "wave.units", "run": "unit", "split": "split",
    }
    if land_per is not None:
        pool["land_per"] = land_per
    data["flows"]["build"] = [pool]
    data["flows"]["unit"] = [{"use": "impl"}, {"use": "review"}, {"use": "commit"}]
    return data


def _board(tmp_path: Path, *, criteria: list[str] | None = None) -> Any:
    ac = {"criteria": criteria} if criteria else {}
    return _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", **ac},
        {"id": "T-2", "parent_id": "P", **ac},
        {"id": "T-3", "parent_id": "P", "dependencies": ["T-2"], **ac},
    )


def _plan(*packages: list[str], left_out: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {"packages": [{"tasks": p, "reason": "share files"} for p in packages], "left_out": left_out or []}


def _status(tasks: Any) -> dict[str, str]:
    return {t.id: t.status for t in tasks.list_tasks()}


def _run(tmp_path: Path, plan: dict[str, Any], *, harness: Any = None, tasks: Any = None, execs: Any = None,
         data: dict[str, Any] | None = None) -> tuple[Any, Any, Any, Any]:
    tasks = tasks or _board(tmp_path)
    harness = harness or FakeHarness()
    execs = execs or PlanExecs(plan)
    wf = WorkflowSpec.model_validate(data or _split_data())
    return _wave(_engine(wf, tmp_path, tasks, harness, execs)), tasks, harness, execs


# ------------------------------------------------------------------ the plan itself


def test_a_default_plan_is_one_package_per_task() -> None:
    assert [p.tasks for p in default_plan(["A", "B"]).packages] == [["A"], ["B"]]


def _unit(*specs: dict[str, Any]) -> list[Task]:
    return [Task(id=s["id"], title=s["id"], **{k: v for k, v in s.items() if k != "id"}) for s in specs]


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        (_plan(["T-1", "T-9"], ["T-2", "T-3"]), "T-9, which is not a task of the unit"),
        (_plan(["T-1", "T-2"], ["T-2", "T-3"]), "T-2 is named twice"),
        (_plan(["T-1"], ["T-2"], left_out=[{"task": "T-1", "reason": "q"}, {"task": "T-3", "reason": "q"}]),
         "T-1 is named twice"),
        (_plan(["T-1", "T-2"]), "T-3 is in no package and not in left_out"),
        (_plan(["T-3"], ["T-2"], ["T-1"]), "T-3 (package 1) depends on T-2, which does not run before it"),
        (_plan(["T-3", "T-2"], ["T-1"]), "T-3 (package 1) depends on T-2, which does not run before it"),
        (_plan(["T-1"], ["T-3"], left_out=[{"task": "T-2", "reason": "open question"}]), "T-3 depends on T-2, which is left out"),
        (_plan(left_out=[{"task": t, "reason": "q"} for t in ("T-1", "T-2", "T-3")]), "no package"),
    ],
)
def test_the_engine_refuses_a_split_that_does_not_hold_for_the_unit(plan: dict[str, Any], message: str) -> None:
    tasks = _unit({"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "dependencies": ["T-2"]})
    with pytest.raises(PlanRefused, match=message.replace("(", r"\(").replace(")", r"\)")):
        check_plan(parse_plan(plan), tasks)


def test_a_split_that_leaves_a_task_out_by_name_holds() -> None:
    tasks = _unit({"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    plan = parse_plan(_plan(["T-1", "T-2"], left_out=[{"task": "T-3", "reason": "needs a ruling"}]))
    assert check_plan(plan, tasks) == [["T-1", "T-2"]]
    assert plan.left_out[0].kind == "question"


def test_a_package_holds_tasks_of_one_tier_and_one_experiment_arm() -> None:
    tasks = _unit({"id": "T-1", "tier": "reasoning"}, {"id": "T-2"})
    with pytest.raises(PlanRefused, match="mixes tiers"):
        check_plan(parse_plan(_plan(["T-1", "T-2"])), tasks)
    plain = _unit({"id": "T-1"}, {"id": "T-2"})
    arms = {"T-1": "unit", "T-2": "unit-b"}
    with pytest.raises(PlanRefused, match="mixes experiment arms"):
        check_plan(parse_plan(_plan(["T-1", "T-2"])), plain, arm_of=lambda t: arms[t.id])


def test_the_shape_of_unit_packages_is_checked_like_any_output() -> None:
    with pytest.raises(PlanRefused, match="not an object"):
        parse_plan(["T-1"])
    with pytest.raises(PlanRefused, match="packages"):
        parse_plan({"left_out": []})
    with pytest.raises(PlanRefused, match="tasks"):
        parse_plan({"packages": [{"tasks": []}]})
    assert UnitPlan.model_json_schema()["required"] == ["packages"]


def test_the_workflow_refuses_a_split_module_that_does_not_deliver_unit_packages() -> None:
    data = _split_data()
    data["modules"]["split"]["outputs"] = ["split.note"]
    with pytest.raises(ValueError, match="must declare the output unit.packages"):
        WorkflowSpec.model_validate(data)
    data = _split_data()
    data["flows"]["build"][0]["split"] = "nothing"
    with pytest.raises(ValueError, match="'nothing' is not a module"):
        WorkflowSpec.model_validate(data)
    data = _split_data()
    data["flows"]["unit"][0]["split"] = "split"
    with pytest.raises(ValueError, match="split: only a pool step takes it"):
        WorkflowSpec.model_validate(data)


# ------------------------------------------------------------------ #2 two packages, two passes, two commits


def test_a_unit_of_three_tasks_split_into_two_packages_runs_two_passes_and_makes_two_commits(tmp_path: Path) -> None:
    outcome, tasks, harness, execs = _run(tmp_path, _plan(["T-1", "T-2"], ["T-3"]))

    assert outcome.ok and outcome.landed, outcome.error
    # one session per package, led by the package's first task
    assert harness.tasks() == ["T-1", "T-3"]
    assert [r.env["DOP_TASK_IDS"] for r in harness.calls] == ["T-1,T-2", "T-3"]
    assert 'Implement ["T-1", "T-2"] led by T-1' in harness.calls[0].prompt
    # one commit per package, and each names its tasks
    assert execs.task_ids == ["T-1,T-2", "T-3"]
    commits = [c for c, _ in execs.calls if c.startswith("commit")]
    assert commits == ["commit T-1 '[\"T-1\", \"T-2\"]'", "commit T-3 '[\"T-3\"]'"]
    run = _unit_runs(outcome)["P"]
    state = run.reconstruct()
    assert state.packages == [["T-1", "T-2"], ["T-3"]] and state.passed_tasks == ["T-1", "T-2", "T-3"]
    planned = [e for e in run.read_events() if isinstance(e, UnitPlannedEvent)]
    assert len(planned) == 1 and planned[0].source == "split" and planned[0].packages[0].reason == "share files"
    # the split ran once, as a node of the unit flow, before any task started
    events = run.read_events()
    split_at = next(i for i, e in enumerate(events) if isinstance(e, NodeStartedEvent) and e.node_id == "unit/split")
    first_start = next(i for i, e in enumerate(events) if isinstance(e, BoardTransitionEvent))
    assert split_at < first_start and execs.splits() == 1
    assert _status(tasks) == {"T-1": "done", "T-2": "done", "T-3": "done"}


def test_the_split_reads_every_task_of_the_unit_with_its_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # the prompt file is read from the workflow directory
    (tmp_path / "split.md").write_text("Split: {{unit.details}}", encoding="utf-8")
    data = _split_data()
    data["modules"]["split"] = {"type": "agent", "prompt": "split.md", "outputs": ["unit.packages"]}

    class SplitHarness(FakeHarness):
        async def _run_session(self, req: Any, on_event: Any) -> Any:
            if "Split:" in req.prompt:
                self.seen = req.prompt
                out = Path(req.env["DOP_OUTPUT_DIR"]) / "unit.packages.json"
                out.write_text(json.dumps(_plan(["T-1", "T-2", "T-3"])), encoding="utf-8")
            return await super()._run_session(req, on_event)

    harness = SplitHarness()
    board = _board(tmp_path, criteria=["first criterion"])
    outcome, _, _, _ = _run(tmp_path, _plan(), harness=harness, data=data, tasks=board)
    assert outcome.ok, outcome.error
    details = json.loads(harness.seen.split("Split: ", 1)[1])
    assert [d["id"] for d in details] == ["T-1", "T-2", "T-3"]
    assert details[2]["dependencies"] == ["T-2"]
    assert details[0]["criteria"][0] == {"number": 1, "text": "first criterion", "verifier": "agent"}
    # one package of all three: a single pass led by T-1
    assert harness.tasks()[-1:] == ["T-1"] and harness.calls[-1].env["DOP_TASK_IDS"] == "T-1,T-2,T-3"


# ------------------------------------------------------------------ #3 the engine refuses a bad split


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        (_plan(["T-1", "T-9"], ["T-2", "T-3"]), "not a task of the unit"),
        (_plan(["T-1", "T-2"], ["T-2", "T-3"]), "T-2 is named twice"),
        (_plan(["T-1", "T-2"]), "T-3 is in no package and not in left_out"),
        (_plan(["T-3"], ["T-1", "T-2"]), "does not run before it"),
    ],
)
def test_a_refused_split_fails_the_unit_before_any_task_starts(
    tmp_path: Path, plan: dict[str, Any], message: str
) -> None:
    outcome, tasks, harness, execs = _run(tmp_path, plan)

    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.status == "failed" and not unit.landed
    assert "unit plan" in (unit.error or "") and message in (unit.error or "")
    assert harness.tasks() == [] and execs.task_ids == []
    # nothing started: the tasks stay as they were on the board, and the run holds no plan
    assert _status(tasks) == {"T-1": "ready", "T-2": "ready", "T-3": "ready"}
    run = _unit_runs(outcome)["P"]
    assert not any(isinstance(e, UnitPlannedEvent | BoardTransitionEvent) for e in run.read_events())


# ------------------------------------------------------------------ #4 per-task transitions and criteria


def test_each_task_of_a_package_keeps_its_own_transitions_and_only_its_own_met_criteria_are_checked(
    tmp_path: Path,
) -> None:
    criteria = [
        {"task": "T-1", "kind": "ac", "index": 1, "met": True},
        {"task": "T-1", "kind": "ac", "index": 2, "met": False},
        {"task": "T-2", "kind": "ac", "index": 1, "met": False},
        {"task": "T-2", "kind": "ac", "index": 2, "met": True},
        {"kind": "ac", "index": 1, "met": True},  # names no task: counts for none in a package
    ]
    execs = PlanExecs(_plan(["T-1", "T-2"], ["T-3"]), criteria=criteria)
    board = _board(tmp_path, criteria=["first criterion", "second criterion"])
    outcome, tasks, _, _ = _run(tmp_path, _plan(), execs=execs, tasks=board)

    assert outcome.ok, outcome.error
    run = _unit_runs(outcome)["P"]
    transitions = [(e.task_id, e.task_event) for e in run.read_events() if isinstance(e, BoardTransitionEvent)]
    assert transitions == [
        ("T-1", "start"), ("T-2", "start"), ("T-1", "success"), ("T-2", "success"),
        ("T-3", "start"), ("T-3", "success"),
    ]
    # in the package T-1 gets its own #1 and T-2 its own #2; the item without a task counts for none of
    # them, and T-3, a pass of one task, takes it as its own
    assert sorted(tasks.checked_criteria) == [("T-1", [1], []), ("T-2", [2], []), ("T-3", [1], [])]
    state = run.reconstruct()
    assert {t: m.ac for t, m in state.met_criteria.items()} == {"T-1": [1], "T-2": [2], "T-3": [1]}
    passes = [e for e in run.read_events() if isinstance(e, PassEndedEvent)]
    assert [(e.task_id, e.met_ac) for e in passes] == [("T-1", [1]), ("T-2", [2]), ("T-3", [1])]
    # each task misses a criterion, so the wave's landing keeps all three in review
    assert _status(tasks) == {"T-1": "in_review", "T-2": "in_review", "T-3": "in_review"}


def test_a_criterion_without_task_counts_for_the_task_of_a_single_task_pass(tmp_path: Path) -> None:
    execs = PlanExecs(_plan(["T-1"], ["T-2"], ["T-3"]), criteria=[{"kind": "ac", "index": 1, "met": True}])
    board = _board(tmp_path, criteria=["first criterion", "second criterion"])
    outcome, tasks, _, _ = _run(tmp_path, _plan(), execs=execs, tasks=board)
    assert outcome.ok, outcome.error
    assert sorted(tasks.checked_criteria) == [("T-1", [1], []), ("T-2", [1], []), ("T-3", [1], [])]


# ------------------------------------------------------------------ #5 what parks


def test_a_question_in_a_package_parks_that_package_and_loses_no_finished_work(tmp_path: Path) -> None:
    # T-1 is a package of its own and lands (`land_per: task`); the question comes up in T-2 + T-3
    execs = PlanExecs(_plan(["T-1"], ["T-2", "T-3"]), park="T-2")
    outcome, tasks, harness, _ = _run(tmp_path, _plan(), execs=execs, data=_split_data(land_per="task"))

    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.status == "parked" and not unit.landed
    # the package that finished is on the wave lane and lands with the wave
    assert unit.landed_tasks == ["T-1"]
    status = _status(tasks)
    assert status["T-1"] == "done"
    # every task of the parked package waits for the person, and the lane stays with its work
    assert status["T-2"] == "blocked" and status["T-3"] == "blocked"
    assert (tmp_path / "lanes" / "lane-P").exists()
    run = _unit_runs(outcome)["P"]
    transitions = [(e.task_id, e.task_event) for e in run.read_events() if isinstance(e, BoardTransitionEvent)]
    assert transitions == [
        ("T-1", "start"), ("T-1", "success"), ("T-2", "start"), ("T-3", "start"), ("T-2", "parked"), ("T-3", "parked"),
    ]
    assert harness.tasks() == ["T-1", "T-2"]  # T-2 leads its package
    from dopflow.report import build_report

    by_task = {t["task"]: t for t in build_report(run)["tasks"]}
    assert {tid: t["outcome"] for tid, t in by_task.items()} == {"T-1": "completed", "T-2": "parked", "T-3": "parked"}
    assert by_task["T-3"]["park"] == by_task["T-2"]["park"] == {"reason": "which API?", "kind": "question"}
    assert by_task["T-1"]["park"] is None


def test_a_park_stops_the_unit_and_a_package_that_has_not_started_keeps_its_board_state(tmp_path: Path) -> None:
    execs = PlanExecs(_plan(["T-1", "T-2"], ["T-3"]), park="T-1")
    outcome, tasks, harness, _ = _run(tmp_path, _plan(), execs=execs)
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.status == "parked" and unit.landed_tasks == []
    assert _status(tasks) == {"T-1": "blocked", "T-2": "blocked", "T-3": "ready"}
    assert harness.tasks() == ["T-1"]


def test_dop_report_shows_a_package_that_never_started_as_not_run(tmp_path: Path) -> None:
    from dopflow.report import build_report

    execs = PlanExecs(_plan(["T-1"], ["T-2", "T-3"]), park="T-1")
    outcome, _, _, _ = _run(tmp_path, _plan(), execs=execs)
    tasks = build_report(_unit_runs(outcome)["P"])["tasks"]
    assert {t["task"]: t["outcome"] for t in tasks} == {"T-1": "parked", "T-2": "not_run", "T-3": "not_run"}
    assert [t["park"] for t in tasks if t["task"] != "T-1"] == [None, None]


def test_a_task_the_split_leaves_out_parks_and_the_other_packages_run(tmp_path: Path) -> None:
    plan = _plan(["T-1"], left_out=[{"task": "T-2", "reason": "which API is meant?"}, {"task": "T-3", "reason": "needs T-2"}])
    outcome, tasks, harness, _ = _run(tmp_path, plan)

    assert outcome.ok and outcome.landed, outcome.error
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.landed and unit.landed_tasks == ["T-1"]
    assert harness.tasks() == ["T-1"]
    assert _status(tasks) == {"T-1": "done", "T-2": "blocked", "T-3": "blocked"}
    run = _unit_runs(outcome)["P"]
    parked = [(e.task_id, e.task_event) for e in run.read_events() if isinstance(e, BoardTransitionEvent) and e.task_event == "parked"]
    assert parked == [("T-2", "parked"), ("T-3", "parked")]
    assert run.reconstruct().left_out[0].reason == "which API is meant?"
    assert any(tid == "T-2" and "which API is meant?" in (note or "") for tid, _, note, _ in tasks.status_updates)
    from dopflow.report import build_report

    by_task = {t["task"]: t for t in build_report(run)["tasks"]}
    assert {tid: t["outcome"] for tid, t in by_task.items()} == {"T-1": "completed", "T-2": "parked", "T-3": "parked"}
    assert by_task["T-2"]["park"] == {"reason": "which API is meant?", "kind": run.reconstruct().left_out[0].kind}


# ------------------------------------------------------------------ #6 resume keeps the split


def test_a_resumed_unit_run_keeps_the_split_its_journal_records(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    wf = WorkflowSpec.model_validate(_split_data())
    execs = PlanExecs(_plan(["T-1", "T-2"], ["T-3"]))
    engine: StepEngine = _engine(wf, tmp_path, tasks, HangingHarness(hang={"T-3"}), execs)

    _interrupt(engine, hung="T-3")
    (journal,) = interrupted_waves(engine.runs_dir)
    assert execs.splits() == 1
    # the board changed meanwhile, and the split would now say something else
    execs.plan = _plan(["T-1"], ["T-2"], ["T-3"])

    harness = FakeHarness()
    outcome = _wave(_engine(wf, tmp_path, tasks, harness, execs))

    assert outcome.run_id == journal.run_id and outcome.ok and outcome.landed, outcome.error
    assert execs.splits() == 1  # not split again
    # T-1 + T-2 ran once (before the interruption); the resume runs only T-3's package
    assert harness.tasks() == ["T-3"]
    assert execs.task_ids == ["T-1,T-2", "T-3"] or execs.task_ids[-1] == "T-3"
    run = _unit_runs(outcome)["P"]
    assert run.reconstruct().packages == [["T-1", "T-2"], ["T-3"]]
    assert sum(1 for e in run.read_events() if isinstance(e, UnitPlannedEvent)) == 1
    starts = [(e.task_id, e.task_event) for e in run.read_events() if isinstance(e, BoardTransitionEvent) and e.task_event == "start"]
    assert starts == [("T-1", "start"), ("T-2", "start"), ("T-3", "start")]


def test_a_resumed_unit_run_that_began_before_it_had_a_plan_runs_one_package_per_task(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    data = _split_data()
    del data["flows"]["build"][0]["split"]
    wf = WorkflowSpec.model_validate(data)
    engine = _engine(wf, tmp_path, tasks, HangingHarness(hang={"T-2"}), PlanExecs(None))

    _interrupt(engine, hung="T-2")
    # the workflow gains a split while the run is interrupted: the run began, so it keeps its passes
    execs = PlanExecs(_plan(["T-1", "T-2", "T-3"]))
    harness = FakeHarness()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_split_data()), tmp_path, tasks, harness, execs))
    assert execs.splits() == 0
    assert harness.tasks() == ["T-2", "T-3"]
    assert outcome.ok, outcome.error


# ------------------------------------------------------------------ #7 as before


def test_a_workflow_without_the_step_and_a_unit_of_one_task_run_as_before(tmp_path: Path) -> None:
    data = _split_data()
    tasks = _board(tmp_path)
    harness, execs = FakeHarness(), PlanExecs(None)
    # a unit of one task runs no split, though the pool names one
    solo = _tasks(tmp_path / "solo.yaml", {"id": "S-1"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, solo, harness, execs))
    assert outcome.ok and execs.splits() == 0
    assert harness.tasks() == ["S-1"] and execs.task_ids == ["S-1"]
    assert not any(isinstance(e, UnitPlannedEvent) for e in _unit_runs(outcome)["S-1"].read_events())

    # without the step every task of a unit of several is its own pass, and no plan is journaled
    del data["flows"]["build"][0]["split"]
    tmp2 = tmp_path / "two"
    tmp2.mkdir()
    harness, execs = FakeHarness(), PlanExecs(None)
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp2, _board(tmp2), harness, execs))
    assert outcome.ok, outcome.error
    assert harness.tasks() == ["T-1", "T-2", "T-3"] and execs.task_ids == ["T-1", "T-2", "T-3"]
    run = _unit_runs(outcome)["P"]
    assert not any(isinstance(e, UnitPlannedEvent) for e in run.read_events())
    assert run.reconstruct().packages is None
    del tasks


def test_land_per_task_lands_after_each_package(tmp_path: Path) -> None:
    execs = PlanExecs(_plan(["T-1", "T-2"], ["T-3"]))
    outcome, _, _, _ = _run(tmp_path, _plan(), execs=execs, data=_split_data(land_per="task"))
    lane = tmp_path / "lanes" / "lane-P"
    steps = [c.split(" ")[0] for c, p in execs.calls if p == lane and c.startswith(("commit", "merge"))]
    assert steps == ["commit", "merge", "commit", "merge"]
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.landed and unit.landed_tasks == ["T-1", "T-2", "T-3"]


def test_a_reset_of_any_task_of_a_package_starts_the_rounds_of_the_package_again(tmp_path: Path) -> None:
    from dopflow.journal import RoundsResetEvent
    from dopflow.resets import TaskResetEvent, append_reset, open_resets

    runs = tmp_path / "runs"
    runs.mkdir()
    append_reset(runs, TaskResetEvent(task_id="T-2", reason="the task changed"))
    outcome, _, _, _ = _run(tmp_path, _plan(["T-1", "T-2"], ["T-3"]))
    assert outcome.ok, outcome.error
    resets = [e for e in _unit_runs(outcome)["P"].read_events() if isinstance(e, RoundsResetEvent)]
    # the package's rounds are held under its lead, and the reset of its other task is spent
    assert [(e.task_id, e.reason) for e in resets] == [("T-1", "the task changed")]
    assert open_resets(runs) == {}


def test_the_pass_spends_the_resets_of_the_lead_and_of_every_other_task_of_its_package(tmp_path: Path) -> None:
    from dopflow.resets import TaskResetEvent, append_reset, open_resets

    runs = tmp_path / "runs"
    runs.mkdir()
    append_reset(runs, TaskResetEvent(task_id="T-1", reason="the lead changed"))
    append_reset(runs, TaskResetEvent(task_id="T-2", reason="the other task changed"))
    assert set(open_resets(runs)) == {"T-1", "T-2"}
    outcome, _, _, _ = _run(tmp_path, _plan(["T-1", "T-2"], ["T-3"]))
    assert outcome.ok, outcome.error
    assert open_resets(runs) == {}


def _events_of(outcome: Any) -> list[Any]:
    return _events(outcome.events_path)


def test_unit_run_ended_names_only_the_tasks_that_reached_the_wave_lane(tmp_path: Path) -> None:
    plan = _plan(["T-1"], left_out=[{"task": "T-2", "reason": "q"}, {"task": "T-3", "reason": "q"}])
    outcome, _, _, _ = _run(tmp_path, plan)
    ended = next(e for e in _events_of(outcome) if isinstance(e, UnitRunEndedEvent))
    assert ended.landed and ended.landed_tasks == ["T-1"]
    started = next(e for e in _unit_runs(outcome)["P"].read_events() if isinstance(e, RunStartedEvent))
    assert started.unit_tasks == ["T-1", "T-2", "T-3"]
    assert EventJournal(_unit_runs(outcome)["P"].run_dir).reconstruct().packages == [["T-1"]]


# ------------------------------------------------------------------ #8 plan, report, status, audit


def test_dop_plan_lists_the_split_node_and_the_pools_split() -> None:
    from dopflow.engine.plan import build_plan

    plan = build_plan(WorkflowSpec.model_validate(_split_data()))
    steps = {(s.flow, s.step_id): s for s in plan.steps}
    assert "split->split" in steps[("build", "lanes")].edges
    split = steps[("unit", "split")]
    assert split.module == "split" and split.outputs == ["unit.packages"]
    order = [(s.flow, s.step_id) for s in plan.steps]
    assert order.index(("unit", "split")) < order.index(("unit", "impl"))


def test_dop_plan_names_the_packages_of_the_unit_run_it_would_continue(tmp_path: Path) -> None:
    from dopflow.engine.plan import build_plan

    tasks = _board(tmp_path)
    wf = WorkflowSpec.model_validate(_split_data())
    execs = PlanExecs(_plan(["T-1", "T-2"], ["T-3"], left_out=[]))
    engine = _engine(wf, tmp_path, tasks, HangingHarness(hang={"T-3"}), execs)

    _interrupt(engine, hung="T-3")
    plan = build_plan(wf, runs_dir=tmp_path / "runs", task=Task(id="P", title="P"))
    assert plan.packages == [["T-1", "T-2"], ["T-3"]]


def test_dop_report_shows_the_packages_and_each_task_of_a_package(tmp_path: Path) -> None:
    from dopflow.report import build_report, render_report

    plan = _plan(["T-1", "T-2"], ["T-3"])
    outcome, _, _, _ = _run(tmp_path, plan)
    report = build_report(_unit_runs(outcome)["P"], repo=tmp_path)
    assert report["packages"] == [["T-1", "T-2"], ["T-3"]] and report["left_out"] == []
    by_task = {t["task"]: t for t in report["tasks"]}
    assert sorted(by_task) == ["T-1", "T-2", "T-3"]
    assert by_task["T-1"]["package"] == by_task["T-2"]["package"] == {"lead": "T-1", "tasks": ["T-1", "T-2"]}
    assert "package" not in by_task["T-3"]
    # the pass's nodes and cost belong to the lead; the member reports the board transition of its own
    assert by_task["T-1"]["nodes"] and not by_task["T-2"]["nodes"]
    assert by_task["T-2"]["last_transition"]["event"] == "success"
    text = render_report(report)
    assert "Packages: T-1 + T-2 | T-3" in text
    assert "package: T-1 + T-2 (in the package of T-1; nodes, cost and commit are the lead's)" in text


def test_dop_report_lists_the_criteria_each_task_of_a_package_met(tmp_path: Path) -> None:
    from dopflow.report import build_report

    criteria = [
        {"task": "T-1", "kind": "ac", "index": 1, "met": True},
        {"task": "T-2", "kind": "ac", "index": 2, "met": True},
    ]
    execs = PlanExecs(_plan(["T-1", "T-2"], ["T-3"]), criteria=criteria)
    board = _board(tmp_path, criteria=["first criterion", "second criterion"])
    outcome, _, _, _ = _run(tmp_path, _plan(), execs=execs, tasks=board)
    by_task = {t["task"]: t for t in build_report(_unit_runs(outcome)["P"], repo=tmp_path)["tasks"]}
    assert by_task["T-1"]["criteria_checked"] == ["ac #1"]
    assert by_task["T-2"]["criteria_checked"] == ["ac #2"]


def test_dop_status_shows_the_packages_of_each_unit(tmp_path: Path) -> None:
    from dopflow.run_read import read_wave, workflow_read
    from dopflow.wave_view import build_wave_view

    outcome, _, _, _ = _run(tmp_path, _plan(["T-1", "T-2"], ["T-3"]))
    wave = EventJournal(outcome.events_path.parent)
    view = build_wave_view(tmp_path / "runs", wave)
    (unit,) = view["pools"][0]["units"]
    assert unit["id"] == "P" and unit["packages"] == [["T-1", "T-2"], ["T-3"]]
    read = read_wave(tmp_path / "runs", wave.run_id)
    assert read is not None and read.units[0].packages == [["T-1", "T-2"], ["T-3"]]
    assert read.runs[0].packages == [["T-1", "T-2"], ["T-3"]]
    assert workflow_read(_split_data()).flows["build"][0].split == "split"


def test_dop_audit_reads_a_package_commit_that_names_its_tasks(tmp_path: Path) -> None:
    from dopflow.audit import AuditTarget, _parse_trailer, build_audit, render_audit

    assert _parse_trailer("T-1,T-2 | 20261220-2237-a98d | joke") == (["T-1", "T-2"], "20261220-2237-a98d")
    assert _parse_trailer("T-1 | 20261220-2237-a98d") == (["T-1"], "20261220-2237-a98d")
    assert _parse_trailer(" | 20261220-2237-a98d") == ([], "20261220-2237-a98d")
    outcome, _, _, _ = _run(tmp_path, _plan(["T-1", "T-2"], ["T-3"]))
    run_id = _unit_runs(outcome)["P"].run_id
    runs = tmp_path / "runs"
    audit = build_audit(AuditTarget("abc", run_id, "T-1", "trailer", ("T-1", "T-2")), runs_dir=runs, repo=tmp_path)
    assert audit["tasks"] == ["T-1", "T-2"]
    assert sorted(t["task"] for t in audit["report"]["tasks"]) == ["T-1", "T-2"]
    transitions = {(e["task_id"], e["task_event"]) for e in audit["events"] if e["event"] == "board_transition"}
    assert transitions == {("T-1", "start"), ("T-2", "start"), ("T-1", "success"), ("T-2", "success")}
    assert "task T-1, T-2" in render_audit(audit, runs_dir=runs)


# ------------------------------------------------------------------ the split node, arms, the task a unit stopped at


def test_no_flow_of_a_workflow_with_a_split_names_a_step_split() -> None:
    data = _split_data()
    data["flows"]["unit"][0] = {"use": "impl", "id": "split"}
    with pytest.raises(ValueError, match="has a step 'split'"):
        WorkflowSpec.model_validate(data)
    data = _split_data()
    data["flows"]["other"] = [{"use": "split"}]
    with pytest.raises(ValueError, match="flow 'other' has a step 'split'"):
        WorkflowSpec.model_validate(data)


def test_a_package_holds_tasks_of_one_arm_even_when_the_arms_differ_only_by_model(tmp_path: Path) -> None:
    from dopflow.routing import PolicyRouter, assign_experiment_arm
    from dopflow.schema import PolicySpec

    policy = PolicySpec.model_validate(
        {
            "accounts": {"acct": {"harness": "claude", "models": {"session": "opus"}}},
            "routes": {"task": ["acct"]},
            "experiments": {
                "models": {
                    "applies_to": "implement",
                    "arms": {"a": {"account": "acct", "model": "opus"}, "b": {"account": "acct", "model": "sonnet"}},
                }
            },
        }
    )
    arms = policy.experiments["models"].arms
    ids = [f"T-{n}" for n in range(1, 60)]
    on_a = next(i for i in ids if assign_experiment_arm(i, arms) == "a")
    on_b = next(i for i in ids if assign_experiment_arm(i, arms) == "b")
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": on_a, "parent_id": "P"}, {"id": on_b, "parent_id": "P"})
    wf = WorkflowSpec.model_validate(_split_data())
    execs = PlanExecs(_plan([on_a, on_b]))
    engine = _engine(wf, tmp_path, tasks, FakeHarness(), execs, router=PolicyRouter(policy))
    outcome = _wave(engine)
    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.status == "failed" and "mixes experiment arms" in (unit.error or "")
    assert _status(tasks) == {on_a: "ready", on_b: "ready"}

    # the same split holds when both tasks fall on one arm
    same = [i for i in ids if assign_experiment_arm(i, arms) == "a"][:2]
    tasks = _tasks(tmp_path / "tasks2.yaml", *({"id": i, "parent_id": "P"} for i in same))
    execs = PlanExecs(_plan(same))
    outcome = _wave(_engine(wf, tmp_path / "again", tasks, FakeHarness(), execs, router=PolicyRouter(policy)))
    assert outcome.ok, outcome.error


def test_a_unit_run_with_packages_stopped_at_the_task_of_the_package_that_stopped(tmp_path: Path) -> None:
    from dopflow.wave_commands import stopped_task

    plan = _plan(["T-2"], ["T-3"], left_out=[{"task": "T-1", "reason": "which API?"}])
    execs = PlanExecs(plan, park="T-2")
    outcome, _, _, _ = _run(tmp_path, _plan(), execs=execs)
    run_id = _unit_runs(outcome)["P"].run_dir.name
    # T-1 was left out and parked before the first pass; the package [T-2] parked and [T-3] never began
    assert stopped_task(tmp_path / "runs", run_id, ["T-1", "T-2", "T-3"]) == "T-2"
    # a unit run without packages keeps the first task that did not pass
    assert stopped_task(tmp_path / "runs", None, ["T-1", "T-2"]) == "T-1"


def test_a_package_holds_one_arm_of_an_experiment_on_a_tier_the_tasks_do_not_have(tmp_path: Path) -> None:
    """A module that requires a fixed tier falls under an experiment of that tier for tasks of any tier."""
    from dopflow.routing import PolicyRouter, assign_experiment_arm
    from dopflow.schema import PolicySpec

    policy = PolicySpec.model_validate(
        {
            "accounts": {"acct": {"harness": "claude", "models": {"session": "opus"}}},
            "routes": {"task": ["acct"]},
            "experiments": {
                "reviewers": {
                    "applies_to": "review:standard",
                    "arms": {"a": {"account": "acct", "model": "opus"}, "b": {"account": "acct", "model": "sonnet"}},
                }
            },
        }
    )
    arms = policy.experiments["reviewers"].arms
    ids = [f"T-{n}" for n in range(1, 60)]
    on_a = next(i for i in ids if assign_experiment_arm(i, arms) == "a")
    on_b = next(i for i in ids if assign_experiment_arm(i, arms) == "b")
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": on_a, "parent_id": "P", "tier": "mechanical"},
        {"id": on_b, "parent_id": "P", "tier": "mechanical"},
    )
    data = _split_data()
    data["modules"]["review"] = {
        "type": "exec", "cmd": "review {{package.tasks}}", "outputs": ["review.criteria"], "requires": "llm(review:standard)",
    }
    engine = _engine(
        WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), PlanExecs(_plan([on_a, on_b])),
        router=PolicyRouter(policy),
    )
    unit = next(u for u in _wave(engine).units if u.unit_id == "P")
    assert unit.status == "failed" and "mixes experiment arms" in (unit.error or "")


# ------------------------------------------------------------------ resume compares the split node


def _interrupted_split(tmp_path: Path, data: dict[str, Any], *, router: Any = None) -> tuple[Any, str]:
    """A unit of the two tasks T-1 and T-2, split into two packages and interrupted in the second."""
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    engine = _split_engine(data, tmp_path, tasks, HangingHarness(hang={"T-2"}), router=router)
    _interrupt(engine, hung="T-2")
    return tasks, _events_of_unit(tmp_path)


def _split_engine(
    data: dict[str, Any], tmp_path: Path, tasks: Any, harness: Any, *, router: Any = None, execs: Any = None
) -> StepEngine:
    engine = _engine(
        WorkflowSpec.model_validate(data), tmp_path, tasks, harness, execs or PlanExecs(_plan(["T-1"], ["T-2"])),
        router=router,
    )
    engine.workflow_dir = tmp_path
    return engine


def _events_of_unit(tmp_path: Path) -> str:
    (path,) = [
        p
        for p in (tmp_path / "runs").glob("*/events.jsonl")
        if any(isinstance(e, UnitPlannedEvent) for e in EventJournal(p.parent).read_events())
    ]
    return path.parent.name


def _split_agent_data() -> dict[str, Any]:
    data = _split_data()
    data["resume"] = {"on_change": "stop"}
    data["modules"]["split"] = {
        "type": "agent",
        "requires": "llm(task)",
        "access": "read-only",
        "prompt": "split.md",
        "outputs": ["unit.packages"],
    }
    return data


class SplitHarness(HangingHarness):
    """The split session delivers one package per task."""

    async def run(self, req: Any, *, on_event: Any = None) -> Any:
        result = await super().run(req, on_event=on_event)
        if req.prompt.startswith("Split"):
            return result.model_copy(update={"text": json.dumps({"unit.packages": _plan(["T-1"], ["T-2"])})})
        return result


def _arm_router() -> Any:
    from dopflow.routing import PolicyRouter
    from dopflow.schema import PolicySpec

    return PolicyRouter(
        PolicySpec.model_validate(
            {
                "accounts": {"acct": {"harness": "claude", "models": {"session": "opus"}}},
                "routes": {"task": ["acct"]},
                "experiments": {
                    "flows": {
                        "applies_to": "task",
                        "arms": {"a": {"account": "acct", "flow": "other"}, "b": {"account": "acct", "flow": "other"}},
                    }
                },
            }
        )
    )


@pytest.mark.parametrize("arm_flow", [False, True], ids=["the pool's flow", "an experiment arm's flow"])
def test_resuming_a_split_unit_of_two_tasks_reports_no_configuration_change(tmp_path: Path, arm_flow: bool) -> None:
    data = _split_data()
    data["resume"] = {"on_change": "stop"}
    router = None
    if arm_flow:
        data["flows"]["other"] = data["flows"]["unit"]
        # a later pool with another split runs the arm's flow itself
        data["modules"]["split2"] = dict(data["modules"]["split"], cmd="split2 {{unit.tasks}}")
        data["flows"]["build"].append(dict(data["flows"]["build"][0], id="more", run="other", split="split2"))
        router = _arm_router()
    tasks, run_id = _interrupted_split(tmp_path, data, router=router)
    flow = "other" if arm_flow else "unit"
    journal = EventJournal(tmp_path / "runs" / run_id)
    assert any(isinstance(e, NodeStartedEvent) and e.node_id == f"{flow}/split" for e in journal.read_events())

    execs = PlanExecs(None)
    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness(), router=router, execs=execs))

    assert outcome.ok and outcome.landed, outcome.error
    assert execs.splits() == 0
    assert not [e for e in journal.read_events() if isinstance(e, ResumeConfigChangedEvent)]
    assert not [e for e in _events(outcome.events_path) if isinstance(e, ResumeConfigChangedEvent)]


@pytest.mark.parametrize("change", ["module", "prompt", "another module", "removed"])
def test_a_changed_split_is_reported_on_resume(tmp_path: Path, change: str) -> None:
    (tmp_path / "split.md").write_text("Split {{unit.tasks}}")
    data = _split_agent_data()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    _interrupt(_split_engine(data, tmp_path, tasks, SplitHarness(hang={"T-2"})), hung="T-2")

    if change == "prompt":
        (tmp_path / "split.md").write_text("Split {{unit.tasks}} carefully")
    elif change == "module":
        data["modules"]["split"]["access"] = "worktree-write"
    elif change == "another module":
        data["modules"]["split2"] = dict(data["modules"]["split"], access="worktree-write")
        data["flows"]["build"][0]["split"] = "split2"
    else:
        del data["flows"]["build"][0]["split"]

    with pytest.raises(ResumeConfigChanged) as err:
        _wave(_split_engine(data, tmp_path, tasks, FakeHarness()))

    assert [c.item for c in err.value.changes if c.item.startswith("node:")] == ["node:T-1::unit/split"]


# ------------------------------------------------------------------ every task of a package


def test_every_task_of_the_last_package_gets_its_status(tmp_path: Path) -> None:
    data = _split_data()
    data["tasks"]["transitions"]["success"] = {"to": "in_review", "labels": {"add": ["passed"]}}
    outcome, tasks, _, _ = _run(tmp_path, _plan(["T-1"], ["T-2", "T-3"]), data=data)

    assert outcome.ok, outcome.error
    assert {t.id: t.labels for t in tasks.list_tasks()} == {t: ["passed"] for t in ("T-1", "T-2", "T-3")}


def test_every_task_of_a_failed_package_gets_the_failure_transition(tmp_path: Path) -> None:
    harness = FakeHarness(fail={"T-1"}, delay=0)
    outcome, tasks, _, _ = _run(tmp_path, _plan(["T-1", "T-2"], ["T-3"]), harness=harness)

    unit = next(u for u in outcome.units if u.unit_id == "P")
    assert unit.status == "failed", unit.error
    assert _status(tasks) == {"T-1": "blocked", "T-2": "blocked", "T-3": "ready"}


class HangingSplit(HangingHarness):
    """The split session hangs while `hang` names its task; else it delivers one package of all."""

    async def run(self, req: Any, *, on_event: Any = None) -> Any:
        result = await super().run(req, on_event=on_event)
        if req.prompt.startswith("Split"):
            return result.model_copy(update={"text": json.dumps({"unit.packages": _plan(["T-1", "T-2", "T-3"])})})
        return result


def test_a_unit_run_stopped_in_its_split_splits_again_and_starts_every_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "split.md").write_text("Split", encoding="utf-8")
    tasks = _board(tmp_path)
    data = _split_data()
    data["modules"]["split"] = {"type": "agent", "prompt": "split.md", "outputs": ["unit.packages"]}
    wf = WorkflowSpec.model_validate(data)
    _interrupt(_engine(wf, tmp_path, tasks, HangingSplit(hang={"T-1"}), PlanExecs(None)), hung="T-1")

    harness = HangingSplit()
    outcome = _wave(_engine(wf, tmp_path, tasks, harness, PlanExecs(None)))

    assert outcome.ok, outcome.error
    run = _unit_runs(outcome)["P"]
    assert run.reconstruct().packages == [["T-1", "T-2", "T-3"]]
    starts = [e.task_id for e in run.read_events() if isinstance(e, BoardTransitionEvent) and e.task_event == "start"]
    assert starts == ["T-1", "T-2", "T-3"]


def test_a_task_the_split_left_out_is_parked_once_across_a_resume(tmp_path: Path) -> None:
    tasks = _board(tmp_path)
    wf = WorkflowSpec.model_validate(_split_data())
    execs = PlanExecs(_plan(["T-1"], ["T-2"], left_out=[{"task": "T-3", "reason": "which API?"}]))
    _interrupt(_engine(wf, tmp_path, tasks, HangingHarness(hang={"T-2"}), execs), hung="T-2")

    outcome = _wave(_engine(wf, tmp_path, tasks, FakeHarness(delay=0), execs))

    assert outcome.ok, outcome.error
    events = _unit_runs(outcome)["P"].read_events()
    parks = [e.task_id for e in events if isinstance(e, BoardTransitionEvent) and e.task_event == "parked"]
    assert parks == ["T-3"]
    assert [tid for tid, status, *_ in tasks.status_updates if status == "blocked"] == ["T-3"]


# ------------------------------------------------------------------ templated prompt paths


def _templated_unit(tmp_path: Path, module: str, prompt: str) -> tuple[dict[str, Any], Any]:
    """A unit of T-1 and T-2 under `resume.on_change: stop` whose `module` has the templated path
    `prompt`, interrupted in T-2."""
    for name in ("split.md", "split-P.md"):
        (tmp_path / name).write_text("Split {{unit.tasks}}")
    for task_id in ("T-1", "T-2"):
        (tmp_path / f"impl-{task_id}.md").write_text("Implement {{task.id}} " + task_id)
    data = _split_agent_data()
    data["modules"][module]["prompt"] = prompt
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    _interrupt(_split_engine(data, tmp_path, tasks, SplitHarness(hang={"T-2"})), hung="T-2")
    return data, tasks


@pytest.mark.parametrize(
    ("module", "prompt"),
    [("split", "split-{{unit.id}}.md"), ("impl", "impl-{{task.id}}.md"), ("impl", "impl-{{task.title}}.md")],
)
def test_an_unchanged_templated_prompt_path_is_no_change_on_resume(tmp_path: Path, module: str, prompt: str) -> None:
    data, tasks = _templated_unit(tmp_path, module, prompt)

    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness()))

    assert outcome.ok, outcome.error
    for path in (tmp_path / "runs").glob("*/events.jsonl"):
        assert not [e for e in _events(path) if isinstance(e, ResumeConfigChangedEvent)]


@pytest.mark.parametrize(
    ("module", "prompt", "file", "node"),
    [
        ("split", "split-{{unit.id}}.md", "split-P.md", "node:T-1::unit/split"),
        ("impl", "impl-{{task.id}}.md", "impl-T-2.md", "node:T-2::unit/impl"),
    ],
)
def test_a_changed_file_behind_a_templated_prompt_path_is_reported_on_resume(
    tmp_path: Path, module: str, prompt: str, file: str, node: str
) -> None:
    data, tasks = _templated_unit(tmp_path, module, prompt)
    (tmp_path / file).write_text("changed")

    with pytest.raises(ResumeConfigChanged) as err:
        _wave(_split_engine(data, tmp_path, tasks, FakeHarness()))

    assert [c.item for c in err.value.changes if c.item.startswith("node:")] == [node]


def test_a_split_module_deleted_under_a_dead_pool_flow_is_reported_as_removed(tmp_path: Path) -> None:
    (tmp_path / "split.md").write_text("Split {{unit.tasks}}")
    data = _split_agent_data()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    _interrupt(_split_engine(data, tmp_path, tasks, SplitHarness(hang={"T-2"})), hung="T-2")
    run = EventJournal(tmp_path / "runs" / _events_of_unit(tmp_path))

    del data["modules"]["split"]
    pool = {k: v for k, v in data["flows"]["build"][0].items() if k != "split"}
    data["flows"]["main"] = [pool]
    data["entry"] = "main"
    changes = diff_run_config(
        run.read_events(), WorkflowSpec.model_validate(data), workflow_dir=tmp_path, runs_dir=tmp_path / "runs"
    )

    assert [(c.item, c.new) for c in changes if c.item.startswith("node:")] == [("node:T-1::unit/split", None)]


@pytest.mark.parametrize("on_change", ["warn", "stop"])
@pytest.mark.parametrize("gone", ["T-1", "T-2"])
def test_a_task_of_an_interrupted_unit_that_left_the_board_does_not_end_the_resume(
    tmp_path: Path, on_change: str, gone: str
) -> None:
    (tmp_path / "split.md").write_text("Split {{unit.tasks}}")
    for task_id in ("T-1", "T-2"):
        (tmp_path / f"impl-{task_id}.md").write_text("Implement {{task.id}} " + task_id)
    data = _split_agent_data()
    data["resume"] = {"on_change": on_change}
    data["modules"]["impl"]["prompt"] = "impl-{{task.id}}.md"
    tasks = _tasks(
        tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"}, {"id": "X-1"}
    )
    _interrupt(_split_engine(data, tmp_path, tasks, SplitHarness(hang={"T-2"})), hung="T-2")
    tasks._tasks = [t for t in tasks._tasks if t.id != gone]

    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness()))

    assert {u.unit_id: u.status for u in outcome.units} == {"P": "not_started", "X-1": "ok"}
    # `dop plan` previews the same resume
    plan = build_plan(
        WorkflowSpec.model_validate(data),
        task=Task(id="P", title="P"),
        runs_dir=tmp_path / "runs",
        workflow_dir=tmp_path,
        read_task=tasks.get_task,
    )
    assert plan.resume_run_id is not None


@pytest.mark.parametrize("prompt", ["impl-{{package.id}}.md", "impl-{{package.ids}}.md", "impl-{{triage.kind}}.md"])
def test_a_prompt_path_of_the_pass_is_no_change_on_resume(tmp_path: Path, prompt: str) -> None:
    class Triage(PlanExecs):
        """`triage` delivers the kind of its task: the task's own ID."""

        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("triage"):
                return ExecResult(0, stdout=json.dumps({"triage.kind": cmd.split()[1]}))
            return await super().__call__(cmd, cwd, env, **kw)

    (tmp_path / "split.md").write_text("Split {{unit.tasks}}")
    for task_id in ("T-1", "T-2"):
        (tmp_path / f"impl-{task_id}.md").write_text("Implement {{task.id}} " + task_id)
    data = _split_agent_data()
    data["modules"]["triage"] = {"type": "exec", "cmd": "triage {{task.id}}", "outputs": ["triage.kind"]}
    data["flows"]["unit"].insert(0, {"use": "triage"})
    data["modules"]["impl"]["prompt"] = prompt
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    execs = Triage(_plan(["T-1"], ["T-2"]))
    _interrupt(_split_engine(data, tmp_path, tasks, SplitHarness(hang={"T-2"}), execs=execs), hung="T-2")

    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness(), execs=Triage(None)))

    assert outcome.ok, outcome.error
    for path in (tmp_path / "runs").glob("*/events.jsonl"):
        assert not [e for e in _events(path) if isinstance(e, ResumeConfigChangedEvent)]


def test_an_output_of_the_split_node_is_in_no_pass_of_a_resumed_prompt_path(tmp_path: Path) -> None:
    for name in ("k-.md", "k-split.md"):
        (tmp_path / name).write_text("Implement {{task.id}} " + name)
    data = _split_data()
    data["resume"] = {"on_change": "stop"}
    data["modules"]["split"]["outputs"] = ["unit.packages", "split.note"]
    data["modules"]["impl"]["prompt"] = "k-{{split.note}}.md"
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})

    class Noting(PlanExecs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("split"):
                return ExecResult(0, stdout=json.dumps({"unit.packages": self.plan, "split.note": "split"}))
            return await super().__call__(cmd, cwd, env, **kw)

    execs = Noting(_plan(["T-1"], ["T-2"]))
    _interrupt(_split_engine(data, tmp_path, tasks, HangingHarness(hang={"T-2"}), execs=execs), hung="T-2")

    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness(), execs=Noting(None)))

    assert outcome.ok, outcome.error


def test_an_optional_output_left_out_on_a_later_round_is_no_change_on_resume(tmp_path: Path) -> None:
    class OptionalTriage(PlanExecs):
        n = 0

        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd == "triage T-1":
                self.n += 1
                return ExecResult(0, stdout=json.dumps({"triage.kind": "a"} if self.n == 1 else {}))
            if cmd == "gate T-1" and self.n == 1:
                return ExecResult(1, stderr="bad")
            return await super().__call__(cmd, cwd, env, **kw)

    for k in ("", "a"):
        (tmp_path / f"k-{k}.md").write_text("Implement {{task.id}} file " + k)
    data = _split_data()
    data["resume"] = {"on_change": "stop"}
    data["modules"]["triage"] = {
        "type": "exec",
        "cmd": "triage {{task.id}}",
        "outputs": [{"name": "triage.kind", "optional": True}],
    }
    data["modules"]["gate"] = {"type": "exec", "cmd": "gate {{task.id}}"}
    data["flows"]["unit"][:0] = [{"use": "triage"}, {"use": "gate", "on_fail": {"goto": "triage", "max": 2}}]
    data["modules"]["impl"]["prompt"] = "k-{{triage.kind}}.md"
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    _interrupt(
        _split_engine(data, tmp_path, tasks, HangingHarness(hang={"T-2"}), execs=OptionalTriage(_plan(["T-1"], ["T-2"]))),
        hung="T-2",
    )

    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness(), execs=OptionalTriage(None)))

    assert outcome.ok, outcome.error


def test_wave_outputs_in_a_prompt_path_are_no_change_on_resume(tmp_path: Path) -> None:
    class Prep(PlanExecs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd == "prepare":
                return ExecResult(0, stdout=json.dumps({"prep.note": "from-the-wave"}))
            return await super().__call__(cmd, cwd, env, **kw)

    (tmp_path / "k-from-the-wave.md").write_text("Implement {{task.id}} from wave")
    data = _split_data()
    data["resume"] = {"on_change": "stop"}
    data["modules"]["prepare"] = {"type": "exec", "cmd": "prepare", "outputs": ["prep.note"]}
    data["flows"][data["entry"]].insert(0, {"use": "prepare"})
    data["modules"]["impl"]["prompt"] = "k-{{prep.note}}.md"
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    _interrupt(
        _split_engine(data, tmp_path, tasks, HangingHarness(hang={"T-2"}), execs=Prep(_plan(["T-1"], ["T-2"]))),
        hung="T-2",
    )

    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness(), execs=Prep(None)))

    assert outcome.ok, outcome.error


def test_an_earlier_pass_output_does_not_leak_into_a_later_pass_prompt_path(tmp_path: Path) -> None:
    class Late(PlanExecs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd == "late T-1":
                return ExecResult(0, stdout=json.dumps({"late.kind": "a"}))
            if cmd.startswith("late "):
                return ExecResult(0, stdout=json.dumps({}))
            return await super().__call__(cmd, cwd, env, **kw)

    for k in ("", "a"):
        (tmp_path / f"k-{k}.md").write_text("Implement {{task.id}} " + k)
    data = _split_data()
    data["resume"] = {"on_change": "stop"}
    data["modules"]["late"] = {
        "type": "exec",
        "cmd": "late {{task.id}}",
        "outputs": [{"name": "late.kind", "optional": True}],
    }
    data["flows"]["unit"].append({"use": "late"})
    data["modules"]["impl"]["prompt"] = "k-{{late.kind}}.md"
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"})
    _interrupt(
        _split_engine(data, tmp_path, tasks, HangingHarness(hang={"T-2"}), execs=Late(_plan(["T-1"], ["T-2"]))),
        hung="T-2",
    )

    outcome = _wave(_split_engine(data, tmp_path, tasks, FakeHarness(), execs=Late(None)))

    assert outcome.ok, outcome.error
