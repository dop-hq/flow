"""A `when:` result is journaled per step pass and read back on replay, and a step that has not
passed runs whatever its `when:` says, so no resume skips an unpassed gate or review."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_wave import Execs, FakeHarness, _data, _engine, _tasks, _wave

from dopflow.engine import ExecResult, RunOutcome, StepEngine, WaveOutcome
from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    WhenEvaluatedEvent,
    list_run_journals,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, Task
from dopflow.schema import WorkflowSpec, load_workflow
from dopflow.testing import FakeRunnerAdapter, FakeTaskProvider, FakeWorkspaceProvider

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "build.yaml"

TEST_FILE = [("tests/test_a.py", 1, 0)]
CODE_FILE = [("src/a.py", 1, 0)]


class Died(BaseException):
    """Stands for dop dying in the middle of a node: nothing after it is journaled."""


class Script:
    """Fake exec runner: per command, the results of its runs in order, the last one repeating.
    `Died` in place of a result stops the run there."""

    def __init__(self, **results: list[ExecResult | type[Died]]) -> None:
        self.results = results
        self.calls: list[str] = []

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        self.calls.append(cmd)
        if cmd.startswith("prepare"):  # the wave workflow's step with a declared output
            return ExecResult(0, stdout=_out(prep__note="note"))
        queue = self.results.get(cmd) or [ExecResult(0)]
        result = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(result, type):
            raise result()
        return result


def _out(**outputs: Any) -> str:
    return "```json\n" + json.dumps({k.replace("__", "."): v for k, v in outputs.items()}) + "\n```"


FAIL = ExecResult(1, stderr="red")


def _workflow(modules: dict[str, Any], flows: dict[str, Any]) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {"version": 1, "name": "w", "entry": "build", "modules": modules, "flows": flows}
    )


def _exec(*names: str) -> dict[str, Any]:
    return {n: {"type": "exec", "cmd": n} for n in names}


def _run(
    wf: WorkflowSpec,
    tmp_path: Path,
    *,
    execs: Script | None = None,
    harness: FakeRunnerAdapter | None = None,
    tasks: FakeTaskProvider | None = None,
    diff: list[tuple[str, int, int]] | None = None,
) -> RunOutcome:
    """A run of task T-1: a second call in the same `tmp_path` continues an interrupted one."""
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", diff=None if diff is None else lambda _ws: list(diff)),
        harness_factory=None if harness is None else lambda name: harness,
        exec_runner=execs,
    )
    return asyncio.run(engine.run(only_task="T-1"))


def _events(tmp_path: Path) -> list[Any]:
    (journal,) = list_run_journals(tmp_path / "runs")
    return journal.read_events()


def _decisions(events: list[Any]) -> list[tuple[str, str | None, bool]]:
    return [(e.node_id, e.edge, e.holds) for e in events if isinstance(e, WhenEvaluatedEvent)]


def _forget_decisions(tmp_path: Path) -> None:
    """The journal as one without `when_evaluated` events holds it."""
    (journal,) = list_run_journals(tmp_path / "runs")
    lines = journal.events_path.read_text(encoding="utf-8").split("\n")
    kept = [line for line in lines if '"when_evaluated"' not in line]
    journal.events_path.write_text("\n".join(kept), encoding="utf-8")


# ------------------------------------------------------------------ journaled per step pass


def test_a_when_is_journaled_per_step_pass_and_read_back_on_replay(tmp_path: Path) -> None:
    wf = _workflow(
        _exec("go", "later", "last"),
        {
            "build": [
                {"use": "go", "when": "'go' in task.labels"},
                {"use": "later", "when": "'later' in task.labels"},
                {"use": "last"},
            ]
        },
    )
    tasks = FakeTaskProvider([Task(id="T-1", title="t", status="ready", labels=["go"])])
    with pytest.raises(Died):
        _run(wf, tmp_path, execs=Script(last=[Died]), tasks=tasks)
    decided = [("build/go", None, True), ("build/later", None, False)]
    assert _decisions(_events(tmp_path)) == decided

    tasks.edit_labels("T-1", ["later"], ["go"])
    execs = Script()
    outcome = _run(wf, tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok and outcome.resumed, outcome.error
    assert execs.calls == ["last"]  # `go` replays, `later` stays skipped
    assert _decisions(_events(tmp_path)) == decided


def test_an_edge_when_is_journaled_and_read_back_on_replay(tmp_path: Path) -> None:
    wf = _workflow(
        _exec("check", "repair"),
        {"build": [{"use": "check", "on_fail": {"call": "repair", "when": "'fix' in task.labels", "max": 1}}]},
    )
    tasks = FakeTaskProvider([Task(id="T-1", title="t", status="ready", labels=["fix"])])
    with pytest.raises(Died):
        _run(wf, tmp_path, execs=Script(check=[FAIL], repair=[Died]), tasks=tasks)

    tasks.edit_labels("T-1", [], ["fix"])
    execs = Script()
    outcome = _run(wf, tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    assert execs.calls == ["repair", "check"]  # the edge taken stays taken
    assert _decisions(_events(tmp_path)) == [("build/check", "on_fail", True)]


# ------------------------------------------------------------------ an unpassed review


REVIEWED = {
    "implement": {"type": "agent", "requires": "llm(task)", "prompt": "Implement"},
    "review": {
        "type": "agent",
        "requires": "llm(review)",
        "access": "read-only",
        "session": "fresh",
        "prompt": "Review",
        "outputs": ["review.findings"],
    },
    **_exec("push"),
}


def _review_flow() -> WorkflowSpec:
    return _workflow(
        REVIEWED,
        {
            "build": [
                {"use": "implement"},
                {"use": "review", "when": "diff.touches_tests", "on_findings": {"goto": "implement", "max": 1}},
                {"use": "push"},
            ]
        },
    )


class _Sessions:
    """`implement` removes the touched test in its second session and dies there; `review` finds
    something until `clean_from` sessions of it ran."""

    def __init__(self, diff: list[tuple[str, int, int]], *, clean_from: int = 99, die: bool = True) -> None:
        self.diff, self.clean_from, self.die = diff, clean_from, die
        self.implements = self.reviews = 0

    async def __call__(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.prompt.startswith("Implement"):
            self.implements += 1
            if self.implements == 2:
                self.diff[:] = CODE_FILE
                if self.die:
                    raise Died
            return SessionResult(ok=True, session_id=f"i{self.implements}", text="done")
        self.reviews += 1
        found = [{"body": "weak test", "severity": "high"}] if self.reviews < self.clean_from else []
        return SessionResult(ok=True, session_id=f"r{self.reviews}", text=_out(review__findings=found))


@pytest.mark.parametrize("journaled", [True, False], ids=["journaled", "no-decisions-in-journal"])
def test_a_review_with_findings_runs_again_after_a_resume_although_its_when_no_longer_holds(
    tmp_path: Path, journaled: bool
) -> None:
    diff = list(TEST_FILE)
    sessions = _Sessions(diff)
    harness = FakeRunnerAdapter("claude", handler=sessions)
    with pytest.raises(Died):
        _run(_review_flow(), tmp_path, execs=Script(), harness=harness, diff=diff)
    if not journaled:
        _forget_decisions(tmp_path)

    execs = Script()
    outcome = _run(_review_flow(), tmp_path, execs=execs, harness=harness, diff=diff)

    # the interrupted `implement` continues, and the review runs again and still finds something
    assert not outcome.ok and "max=1" in (outcome.error or ""), outcome.error
    assert (sessions.implements, sessions.reviews) == (3, 2)
    assert execs.calls == []


def test_a_review_with_findings_runs_again_in_a_run_nothing_interrupted(tmp_path: Path) -> None:
    diff = list(TEST_FILE)
    sessions = _Sessions(diff, clean_from=2, die=False)
    harness = FakeRunnerAdapter("claude", handler=sessions)

    outcome = _run(_review_flow(), tmp_path, execs=Script(), harness=harness, diff=diff)

    assert outcome.ok, outcome.error
    assert (sessions.implements, sessions.reviews) == (2, 2)
    forced = [e.forced for e in _events(tmp_path) if isinstance(e, WhenEvaluatedEvent)]
    assert forced == [False, True]


def test_a_step_whose_when_never_held_stays_skipped(tmp_path: Path) -> None:
    diff = list(CODE_FILE)
    sessions = _Sessions(diff)
    harness = FakeRunnerAdapter("claude", handler=sessions)

    outcome = _run(_review_flow(), tmp_path, execs=Script(), harness=harness, diff=diff)

    assert outcome.ok, outcome.error
    assert (sessions.implements, sessions.reviews) == (1, 0)


# ------------------------------------------------------------------ an unpassed gate


def _gate_flow(**gate: Any) -> WorkflowSpec:
    return _workflow(
        _exec("gate", "repair", "work"),
        {"build": [{"use": "gate", "when": "run.fresh", **gate}, {"use": "work"}]},
    )


@pytest.mark.parametrize("journaled", [True, False], ids=["journaled", "no-decisions-in-journal"])
def test_an_interrupted_gate_runs_again_on_resume_whatever_its_when_says_now(
    tmp_path: Path, journaled: bool
) -> None:
    with pytest.raises(Died):
        _run(_gate_flow(), tmp_path, execs=Script(gate=[Died]))
    if not journaled:
        _forget_decisions(tmp_path)

    execs = Script(gate=[FAIL])
    outcome = _run(_gate_flow(), tmp_path, execs=execs)

    assert not outcome.ok and execs.calls == ["gate"]


def test_a_failed_gate_runs_again_once_its_interrupted_repair_ended(tmp_path: Path) -> None:
    wf = _gate_flow(on_fail={"call": "repair", "max": 1})
    with pytest.raises(Died):
        _run(wf, tmp_path, execs=Script(gate=[FAIL], repair=[Died]))

    execs = Script(gate=[FAIL])
    outcome = _run(wf, tmp_path, execs=execs)

    assert not outcome.ok, "the gate never passed"
    assert execs.calls == ["repair", "gate"]


def _resume(engine: StepEngine) -> WaveOutcome:
    """`dop resume`: continue the interrupted or failed wave run."""
    return asyncio.run(engine.run_wave(resume=True))


def _gated_wave(**gate: Any) -> WorkflowSpec:
    data = _data()
    data["modules"]["gate"] = {"type": "exec", "cmd": "gate"}
    data["flows"]["build"].insert(0, {"use": "gate", "when": "run.fresh", **gate})
    return WorkflowSpec.model_validate(data)


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_a_failed_wave_gate_runs_again_on_resume_and_nothing_lands_while_it_is_red(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    first = _wave(_engine(_gated_wave(), tmp_path, tasks, FakeHarness(), Execs(fail={"gate"})))
    assert not first.ok

    execs = Execs(fail={"gate"})
    second = _resume(_engine(_gated_wave(), tmp_path, tasks, FakeHarness(), execs))
    assert second.run_id == first.run_id and not second.ok and not second.landed
    assert execs.cmds() == ["gate"]

    execs = Execs()
    third = _resume(_engine(_gated_wave(), tmp_path, tasks, FakeHarness(), execs))
    assert third.ok and third.landed, third.error
    assert execs.cmds()[0] == "gate"


# ------------------------------------------------------------------ decisions of an abandoned attempt


def _checked(red: bool) -> ExecResult:
    return ExecResult(1, stdout=_out(verify__red=red))


def test_a_step_that_runs_after_a_park_decides_its_edge_from_its_new_attempt(tmp_path: Path) -> None:
    modules = {"check": {"type": "exec", "cmd": "check", "outputs": ["verify.red"]}, **_exec("repair")}
    wf = _workflow(
        modules,
        {"build": [{"use": "check", "on_fail": {"call": "repair", "when": "verify.red", "max": 1, "park": True}}]},
    )
    parked = _run(wf, tmp_path, execs=Script(check=[_checked(True)], repair=[FAIL]))
    assert parked.parked, parked.error

    execs = Script(check=[_checked(False)])
    outcome = _run(wf, tmp_path, execs=execs)

    assert not outcome.ok and not outcome.parked
    assert execs.calls == ["check"]


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_a_rerun_of_the_node_that_failed_a_wave_decides_its_edge_from_its_new_attempt(tmp_path: Path) -> None:
    data = _data()
    data["modules"]["check"] = {"type": "exec", "cmd": "check", "outputs": ["verify.red"]}
    data["modules"]["repair"] = {"type": "exec", "cmd": "repair"}
    data["flows"]["build"].insert(0, {"use": "check", "on_fail": {"call": "repair", "when": "verify.red", "max": 1}})
    wf = WorkflowSpec.model_validate(data)
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})

    first = _wave(_engine(wf, tmp_path, tasks, FakeHarness(), Script(check=[_checked(False)])))
    assert not first.ok

    execs = Script(check=[_checked(True), ExecResult(0, stdout=_out(verify__red=False))])
    second = _resume(_engine(wf, tmp_path, tasks, FakeHarness(), execs))

    assert second.ok and second.landed, second.error
    assert [c for c in execs.calls if c in ("check", "repair")] == ["check", "repair", "check"]
    journal = EventJournal(tmp_path / "runs" / second.run_id)
    assert [e.attempt for e in journal.read_events() if isinstance(e, NodeStartedEvent) and e.step_id == "check"] == [
        1,
        2,
        3,
    ]


# ------------------------------------------------------------------ the example


def test_the_build_examples_local_gate_runs_whether_the_run_is_fresh_or_not() -> None:
    wf = load_workflow(EXAMPLE)
    (gate,) = [s for s in wf.flows[wf.entry] if s.step_id == "local-gate"]
    assert gate.when is None
