"""A wave run resumes from its journal (ADR-0005): a started pool reads its units from the journal,
ended unit runs are skipped, interrupted ones continue with their sessions, and a failed wave run
continues after a person repaired its lane."""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_wave import (
    Execs,
    FakeHarness,
    PlanExecs,
    _data,
    _engine,
    _events,
    _fix_data,
    _tasks,
    _wave,
)
from typer.testing import CliRunner
from waits import cancel_when, journaled

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine, WaveRefused, interrupted_waves
from dopflow.journal import (
    BoardTransitionEvent,
    EdgeTakenEvent,
    EventJournal,
    LoopEndedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    PoolEndedEvent,
    PoolStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    TaskCreatedEvent,
    UnitRunEndedEvent,
    UnitRunStartedEvent,
    build_replay_log,
    close_run,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, Task
from dopflow.run_read import read_attempt_log, read_attempt_prompt, read_run
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider

pytestmark = pytest.mark.usefixtures("pool_order")


class HangingHarness(FakeHarness):
    """The session of a task in `hang` binds its session id and then never ends."""

    def __init__(self, *, hang: set[str] | None = None) -> None:
        super().__init__()
        self.hang = hang or set()

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        task = req.env["DOP_TASK_ID"]
        if task in self.hang:
            self.calls.append(req)
            if on_event is not None:
                on_event({"type": "session", "session_id": f"s-{task}"})
            await asyncio.sleep(3600)
        return await super().run(req, on_event=on_event)


def _wave_data() -> dict[str, Any]:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 3
    return data


def _interrupt(engine: StepEngine, *, hung: str, ended: tuple[str, ...] = ()) -> str:
    """Run the wave until the session of task `hung` holds it and the units in `ended` ended, then
    cancel it, as a signal does."""

    def reached() -> bool:
        runs = engine.runs_dir
        return journaled(runs, SessionBoundEvent, session_id=f"s-{hung}") and all(
            journaled(runs, UnitRunEndedEvent, unit=unit) for unit in ended
        )

    asyncio.run(cancel_when(engine.run_wave(), reached, f"the hanging session of {hung} and {ended} ended"))
    (journal,) = interrupted_waves(engine.runs_dir)
    return journal.run_id


def _board(tmp_path: Path) -> FakeTaskProvider:
    # T-3 waits for T-2, which hangs, so it has not started when the wave is interrupted
    return _tasks(
        tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "dependencies": ["T-2"]}
    )


def _interrupted_wave(tmp_path: Path) -> tuple[FakeTaskProvider, str]:
    tasks = _board(tmp_path)
    wf = WorkflowSpec.model_validate(_wave_data())
    engine = _engine(wf, tmp_path, tasks, HangingHarness(hang={"T-2"}), Execs())
    return tasks, _interrupt(engine, hung="T-2", ended=("T-1",))


def test_a_wave_interrupted_inside_a_pool_continues_ended_units_skipped_interrupted_ones_with_their_sessions(
    tmp_path: Path,
) -> None:
    tasks, run_id = _interrupted_wave(tmp_path)
    runs = tmp_path / "runs"
    before = EventJournal(runs / run_id).read_events()
    started = [(e.unit, e.run_id) for e in before if isinstance(e, UnitRunStartedEvent)]
    assert [u for u, _ in started] == ["T-2", "T-1"]  # T-2 heads a chain, T-3 waits for it
    assert [(e.unit, e.landed) for e in before if isinstance(e, UnitRunEndedEvent)] == [("T-1", True)]
    t2_run = dict(started)["T-2"]
    assert EventJournal(runs / t2_run).reconstruct().status == "interrupted"
    # the intake would admit another task now, and the pool still reads its units from the journal
    tasks._tasks.append(Task(id="T-9", title="T-9", status="ready"))

    harness, execs = FakeHarness(), Execs()
    wf = WorkflowSpec.model_validate(_wave_data())
    outcome = _wave(_engine(wf, tmp_path, tasks, harness, execs))

    assert outcome.run_id == run_id
    assert outcome.ok and outcome.landed, outcome.error
    # T-1's unit run is not run again; T-2 continues its run with its session; T-3 starts
    assert sorted(harness.tasks()) == ["T-2", "T-3"]
    assert {r.env["DOP_TASK_ID"]: r.resume_session_id for r in harness.calls} == {"T-2": "s-T-2", "T-3": None}
    events = _events(outcome.events_path)
    assert [e.unit for e in events if isinstance(e, UnitRunStartedEvent)] == ["T-2", "T-1", "T-2", "T-3"]
    t2_runs = {e.run_id for e in events if isinstance(e, UnitRunStartedEvent) and e.unit == "T-2"}
    assert t2_runs == {t2_run}
    (pool_started,) = [e for e in events if isinstance(e, PoolStartedEvent)]
    assert pool_started.units == ["T-1", "T-2", "T-3"]
    (pool_end,) = [e for e in events if isinstance(e, PoolEndedEvent)]
    assert sorted(pool_end.landed) == ["T-1", "T-2", "T-3"] and pool_end.not_landed == []
    # the wave's steps before the pool replay; the ones after it run once
    assert [c.split()[0] for c in execs.cmds() if c.startswith(("prepare", "finish"))] == ["finish"]
    assert sum(1 for e in events if isinstance(e, RunStartedEvent)) == 2
    assert [u.unit_id for u in outcome.units] == ["T-1", "T-2", "T-3"]
    assert [tasks.get_task(t).status for t in ("T-1", "T-2", "T-3", "T-9")] == ["done", "done", "done", "ready"]


def test_a_unit_run_closed_with_dop_close_counts_as_not_landed_and_its_task_gets_failure(tmp_path: Path) -> None:
    tasks, run_id = _interrupted_wave(tmp_path)
    runs = tmp_path / "runs"
    t2_run = next(
        e.run_id for e in EventJournal(runs / run_id).read_events() if isinstance(e, UnitRunStartedEvent) and e.unit == "T-2"
    )
    close_run(runs, str(t2_run), reason="gave up on T-2")

    harness = FakeHarness()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, harness, Execs()))

    assert outcome.ok and outcome.landed, outcome.error
    assert harness.tasks() == []  # T-2's run is closed, and T-3 depends on it
    events = _events(outcome.events_path)
    ended = {e.unit: (e.status, e.landed) for e in events if isinstance(e, UnitRunEndedEvent)}
    assert ended["T-2"] == ("closed", False)
    assert ended["T-3"] == ("not_started", False)
    (pool_end,) = [e for e in events if isinstance(e, PoolEndedEvent)]
    assert pool_end.landed == ["T-1"] and sorted(pool_end.not_landed) == ["T-2", "T-3"]
    transitions = [(e.task_id, e.task_event) for e in events if isinstance(e, BoardTransitionEvent)]
    assert ("T-2", "failure") in transitions
    assert tasks.get_task("T-2").status == "blocked"
    assert tasks.get_task("T-1").status == "done"
    assert [u.status for u in outcome.units if u.unit_id == "T-2"] == ["closed"]


def test_an_ended_unit_run_missing_from_the_wave_journal_is_read_from_its_own_journal(tmp_path: Path) -> None:
    """The wave was stopped after T-1's unit run completed and before its pool journaled the end."""
    tasks, run_id = _interrupted_wave(tmp_path)
    wave_journal = tmp_path / "runs" / run_id / "events.jsonl"
    lines = wave_journal.read_text(encoding="utf-8").splitlines()
    wave_journal.write_text(
        "\n".join(ln for ln in lines if '"event":"unit_run_ended"' not in ln) + "\n", encoding="utf-8"
    )
    harness = FakeHarness()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, harness, Execs()))
    assert outcome.ok and outcome.landed, outcome.error
    assert sorted(harness.tasks()) == ["T-2", "T-3"]
    ended = {e.unit: e.landed for e in _events(outcome.events_path) if isinstance(e, UnitRunEndedEvent)}
    assert ended == {"T-1": True, "T-2": True, "T-3": True}
    assert tasks.get_task("T-1").status == "done"


@pytest.mark.order_free
def test_a_pool_that_had_not_started_reads_the_board_again_when_the_wave_resumes(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "TASK-1"})
    data = _fix_data()
    data["modules"]["gate"] = {"type": "exec", "cmd": "gate {{wave.id}}"}
    data["flows"]["build"].insert(3, {"use": "gate"})  # between `plan` and the `fixes` pool
    wf = WorkflowSpec.model_validate(data)

    class Gate(PlanExecs):
        hang = False

        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("gate") and self.hang:
                self.calls.append((cmd, cwd))
                await asyncio.sleep(3600)
            return await super().__call__(cmd, cwd, env, **kw)

    first = Gate(tasks, ["TASK-2"], create=[{"title": "fix", "status": "todo"}])
    first.hang = True
    engine = _engine(wf, tmp_path, tasks, FakeHarness(), first)
    hangs_in_gate = lambda: any(c.startswith("gate") for c in first.cmds())
    asyncio.run(cancel_when(engine.run_wave(), hangs_in_gate, "the hanging gate"))
    assert journaled(engine.runs_dir, NodeStartedEvent, node_id="build/gate")
    assert first.cmds()[-1].startswith("gate")
    tasks.set_status("TASK-2", "ready")  # while the wave was interrupted: the board decides at pool start

    second = Gate(tasks, ["TASK-404"])  # plan does not run again: its output replays from the journal
    harness = FakeHarness()
    outcome = _wave(_engine(wf, tmp_path, tasks, harness, second))
    assert outcome.ok, outcome.error
    assert not [c for c in second.cmds() if c.startswith(("prepare", "plan"))]
    fixes = [e for e in _events(outcome.events_path) if isinstance(e, PoolStartedEvent)][1]
    assert fixes.node_id == "build/fixes" and fixes.units == ["TASK-2"]
    assert sorted(harness.tasks()) == ["TASK-2"]
    assert tasks.get_task("TASK-2").status == "done"


# ------------------------------------------------------------------ a failed wave run


class FinishFails(Execs):
    """`finish` fails until `repaired` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.repaired = False

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        if cmd.startswith("finish") and not self.repaired:
            self.calls.append((cmd, cwd))
            return ExecResult(1, stderr="finish failed")
        return await super().__call__(cmd, cwd, env, **kw)


def _failed_wave(tmp_path: Path) -> tuple[FakeTaskProvider, FinishFails, str]:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    execs = FinishFails()
    outcome = _wave(_engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, FakeHarness(), execs))
    assert not outcome.ok and not outcome.landed
    assert outcome.state.status == "failed"
    assert tasks.get_task("T-1").status == "blocked"  # the failed wave gave its landed tasks `failure`
    return tasks, execs, outcome.run_id


def test_dop_run_starts_no_new_wave_while_a_failed_one_is_neither_landed_nor_closed(tmp_path: Path) -> None:
    tasks, execs, run_id = _failed_wave(tmp_path)
    wf = WorkflowSpec.model_validate(_wave_data())
    with pytest.raises(WaveRefused, match=rf"wave run {run_id} failed.*dop resume.*dop close {run_id}"):
        _wave(_engine(wf, tmp_path, tasks, FakeHarness(), execs))
    state = close_run(tmp_path / "runs", run_id)[0]
    assert state.status == "closed"
    tasks.set_status("T-1", "ready")
    tasks.set_status("T-2", "ready")
    outcome = _wave(_engine(wf, tmp_path / "again", tasks, FakeHarness(), Execs()))
    assert outcome.run_id != run_id


def test_dop_resume_continues_a_failed_wave_run_and_applies_landed_when_it_lands(tmp_path: Path) -> None:
    tasks, execs, run_id = _failed_wave(tmp_path)
    execs.repaired = True  # a person repaired the wave lane
    harness = FakeHarness()
    engine = _engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, harness, execs)
    outcome = asyncio.run(engine.run_wave(resume=True))

    assert outcome.run_id == run_id
    assert outcome.ok and outcome.landed, outcome.error
    assert harness.calls == []  # no unit run starts again
    events = _events(outcome.events_path)
    assert sum(1 for e in events if isinstance(e, UnitRunStartedEvent)) == 2
    assert [c.split()[0] for c in execs.cmds()].count("prepare") == 1
    assert [c.split()[0] for c in execs.cmds()].count("finish") == 2  # the failure, then the repaired run
    assert [(e.task_id, e.task_event) for e in events if isinstance(e, BoardTransitionEvent)].count(("T-1", "landed")) == 1
    assert tasks.get_task("T-1").status == "done" and tasks.get_task("T-2").status == "done"
    assert EventJournal(tmp_path / "runs" / run_id).reconstruct().status == "completed"


def test_dop_resume_continues_the_interrupted_wave_and_dop_run_does_too(tmp_path: Path) -> None:
    tasks, run_id = _interrupted_wave(tmp_path)
    harness = FakeHarness()
    outcome = asyncio.run(
        _engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, harness, Execs()).run_wave(resume=True)
    )
    assert outcome.run_id == run_id and outcome.ok


@pytest.mark.order_free
def test_dop_resume_with_no_wave_to_continue_starts_nothing(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = Execs()
    engine = _engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, FakeHarness(), execs)
    from dopflow.engine import NoWaveToResume

    with pytest.raises(NoWaveToResume):
        asyncio.run(engine.run_wave(resume=True))
    assert execs.calls == []


def test_only_does_not_start_a_wave_while_one_waits_to_be_continued(tmp_path: Path) -> None:
    tasks, _ = _interrupted_wave(tmp_path)
    engine = _engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, FakeHarness(), Execs())
    with pytest.raises(WaveRefused, match="--only"):
        _wave(engine, only="T-1")


@pytest.mark.order_free
def test_the_cli_resumes_a_wave_and_closes_a_failed_one(tmp_path: Path) -> None:
    wave_file = tmp_path / "wave.yaml"
    wave_file.write_text(yaml.safe_dump(_wave_data()), encoding="utf-8")
    runs = tmp_path / "runs"
    res = CliRunner().invoke(app, ["resume", str(wave_file), "--runs-dir", str(runs)])
    assert res.exit_code == 0 and "no interrupted or failed wave run" in " ".join(res.output.split())

    failed = EventJournal(runs / "20261211-0900-aaaa")
    failed.append(RunStartedEvent(run_id=failed.run_id, workflow="wave-demo", entry="build", wave_units=["T-1"]))
    failed.append(RunCompletedEvent(run_id=failed.run_id, ok=False, duration_ms=1, error="boom"))
    res = CliRunner().invoke(app, ["run", str(wave_file), "--runs-dir", str(runs)])
    assert res.exit_code == 1
    text = " ".join(res.output.split())
    assert f"wave run {failed.run_id} failed" in text and f"dop close {failed.run_id}" in text
    res = CliRunner().invoke(app, ["close", failed.run_id, "--runs-dir", str(runs)])
    assert res.exit_code == 0, res.output
    assert failed.reconstruct().status == "closed"
    assert os.path.exists(failed.events_path)


@pytest.mark.order_free
def test_a_failed_wave_run_of_another_workflow_blocks_dop_run_and_dop_resume_and_names_dop_close(
    tmp_path: Path,
) -> None:
    runs = tmp_path / "runs"
    old = EventJournal(runs / "20261211-0900-aaaa")
    old.append(RunStartedEvent(run_id=old.run_id, workflow="other", entry="build", wave_units=["T-1"]))
    old.append(RunCompletedEvent(run_id=old.run_id, ok=False, duration_ms=1, error="boom"))
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    wf = WorkflowSpec.model_validate(_wave_data())
    for resume in (False, True):
        engine = _engine(wf, tmp_path, tasks, FakeHarness(), Execs())
        with pytest.raises(WaveRefused, match=rf"wave run {old.run_id} of workflow 'other' failed.*dop close {old.run_id}"):
            asyncio.run(engine.run_wave(resume=resume))


def test_dop_resume_continues_the_failed_wave_of_its_workflow_beside_a_newer_one_of_another(tmp_path: Path) -> None:
    tasks, execs, run_id = _failed_wave(tmp_path)
    execs.repaired = True
    newer = EventJournal(tmp_path / "runs" / "29991211-0900-aaaa")
    newer.append(RunStartedEvent(run_id=newer.run_id, workflow="other", entry="build", wave_units=["T-1"]))
    newer.append(RunCompletedEvent(run_id=newer.run_id, ok=False, duration_ms=1, error="boom"))
    engine = _engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, FakeHarness(), execs)
    assert asyncio.run(engine.run_wave(resume=True)).run_id == run_id


def test_a_resumed_failed_wave_run_reports_its_duration_once(tmp_path: Path) -> None:
    tasks, execs, run_id = _failed_wave(tmp_path)
    execs.repaired = True
    engine = _engine(WorkflowSpec.model_validate(_wave_data()), tmp_path, tasks, FakeHarness(), execs)
    asyncio.run(engine.run_wave(resume=True))
    events = EventJournal(tmp_path / "runs" / run_id).read_events()
    completions = [e for e in events if isinstance(e, RunCompletedEvent)]
    assert len(completions) == 2
    assert EventJournal(tmp_path / "runs" / run_id).reconstruct().duration_ms == completions[-1].duration_ms


# ------------------------------------------------------------------ attempts of a resumed wave step


class WrapHarness(FakeHarness):
    """The wave's own `Wrap` sessions take their results from `results`, in order, and succeed once
    these are used up. Each logs its prompt as the text it says."""

    def __init__(self, *results: str, on_wrap: Any = None) -> None:
        super().__init__()
        self.results = list(results)
        self.on_wrap = on_wrap
        self.wraps: list[SessionRequest] = []

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        if not req.prompt.startswith("Wrap"):
            return await super().run(req, on_event=on_event)
        self.wraps.append(req)
        assert req.log_path is not None
        req.log_path.parent.mkdir(parents=True, exist_ok=True)
        said = {"type": "assistant", "message": {"content": [{"type": "text", "text": req.prompt}]}}
        req.log_path.write_text(json.dumps(said) + "\n", encoding="utf-8")
        if on_event is not None:
            on_event({"type": "session", "session_id": "s-wrap"})
        result = self.results.pop(0) if self.results else "ok"
        if self.on_wrap is not None:
            self.on_wrap(req, result)
        if result == "hang":
            await asyncio.sleep(3600)
        if result == "fail":
            return SessionResult(ok=False, session_id="s-wrap", end_kind="error", error="wrap failed")
        return SessionResult(ok=True, session_id="s-wrap", text="done")


def _wrap_data() -> dict[str, Any]:
    data = _wave_data()
    data["modules"]["wrap"] = {"type": "agent", "requires": "llm(task)", "prompt": "Wrap {{attempt.ref}}"}
    data["flows"]["build"][2] = {"use": "wrap"}
    return data


def _run_wrap(tmp_path: Path, tasks: FakeTaskProvider, harness: WrapHarness, *, resume: bool) -> Any:
    engine = _engine(WorkflowSpec.model_validate(_wrap_data()), tmp_path, tasks, harness, Execs())
    return asyncio.run(engine.run_wave(resume=resume))


def _attempts_of(tmp_path: Path, run_id: str, step: str) -> list[Any]:
    read = read_run(tmp_path / "runs", run_id)
    return [a for a in read.attempts if a.step_id == step]


@pytest.mark.order_free
def test_a_resumed_failed_wave_step_runs_as_the_next_attempt_and_continues_its_session(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    harness = WrapHarness("fail", "fail", "ok")
    first = _run_wrap(tmp_path, tasks, harness, resume=False)
    second = _run_wrap(tmp_path, tasks, harness, resume=True)
    third = _run_wrap(tmp_path, tasks, harness, resume=True)
    assert not first.ok and not second.ok and third.ok, third.error
    run_id = first.run_id

    attempts = _attempts_of(tmp_path, run_id, "wrap")
    assert [(a.attempt, a.status) for a in attempts] == [(1, "failed"), (2, "failed"), (3, "completed")]
    assert [a.ref.split("#")[1] for a in attempts] == ["1", "2", "3"]
    refs = [a.ref for a in read_run(tmp_path / "runs", run_id).attempts]
    assert len(refs) == len(set(refs))
    # each rerun continues the failed attempt's session
    assert [r.resume_session_id for r in harness.wraps] == [None, "s-wrap", "s-wrap"]
    # each attempt has a prompt and a log of its own
    node_id, task_id = attempts[0].node_id, attempts[0].task_id
    for a in attempts:
        prompt = read_attempt_prompt(tmp_path / "runs", run_id, node_id, a.attempt, task_id)
        assert prompt == f"Wrap {a.ref}"
        log = read_attempt_log(tmp_path / "runs", run_id, node_id, a.attempt, task_id)
        assert log is not None and a.ref in str(log.steps)


@pytest.mark.order_free
def test_a_rerun_attempt_that_was_interrupted_continues_under_its_number(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    harness = WrapHarness("fail", "hang", "ok")
    first = _run_wrap(tmp_path, tasks, harness, resume=False)

    engine = _engine(WorkflowSpec.model_validate(_wrap_data()), tmp_path, tasks, harness, Execs())

    def hangs() -> bool:
        return len(harness.wraps) == 2 and journaled(engine.runs_dir, NodeStartedEvent, module="wrap", attempt=2)

    asyncio.run(cancel_when(engine.run_wave(resume=True), hangs, "the hanging second attempt of wrap"))
    third = _run_wrap(tmp_path, tasks, harness, resume=True)
    assert third.ok, third.error
    attempts = _attempts_of(tmp_path, first.run_id, "wrap")
    assert [(a.attempt, a.status) for a in attempts] == [(1, "failed"), (2, "completed")]
    assert harness.wraps[-1].resume_session_id == "s-wrap"


@pytest.mark.order_free
def test_a_rerun_attempt_does_not_repeat_the_board_writes_of_the_failed_one(tmp_path: Path) -> None:
    created: list[str] = []

    def write(req: SessionRequest, result: str) -> None:
        res = CliRunner(env={"DOP_SOCKET": req.env["DOP_SOCKET"]}).invoke(app, ["board", "create", "--title", "Follow-up"])
        assert res.exit_code == 0, res.output
        created.append(res.stdout.strip())

    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    harness = WrapHarness("fail", "fail", "ok", on_wrap=write)
    for resume in (False, True, True):
        _run_wrap(tmp_path, tasks, harness, resume=resume)
    assert len(created) == 3 and len(set(created)) == 1
    assert [t.title for t in tasks.list_tasks() if t.title == "Follow-up"] == ["Follow-up"]


@pytest.mark.order_free
def test_a_resume_leaves_edge_rounds_and_their_max_as_they_were(tmp_path: Path) -> None:
    data = _wave_data()
    data["modules"]["repair"] = {"type": "exec", "cmd": "repair {{wave.id}}"}
    data["flows"]["build"][2] = {"use": "finish", "on_fail": {"call": "repair", "max": 1}}
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    execs = FinishFails()

    def run(resume: bool) -> Any:
        engine = _engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), execs)
        return asyncio.run(engine.run_wave(resume=resume))

    first, second = run(False), run(True)
    for outcome in (first, second):
        assert not outcome.ok and "on_fail max=1 exhausted" in str(outcome.error)
    assert [c.split()[0] for c in execs.cmds()].count("repair") == 1
    assert [a.attempt for a in _attempts_of(tmp_path, first.run_id, "finish")] == [1, 2, 3]
    events = EventJournal(tmp_path / "runs" / first.run_id).read_events()
    assert [e.count for e in events if isinstance(e, EdgeTakenEvent)] == [1]
    execs.repaired = True
    assert run(True).ok
    assert [a.attempt for a in _attempts_of(tmp_path, first.run_id, "finish")] == [1, 2, 3, 4]


@pytest.mark.order_free
def test_a_rerun_review_compares_its_findings_with_the_round_before_the_failed_attempt(tmp_path: Path) -> None:
    data = _wave_data()
    data["modules"]["wrap"] = {
        "type": "agent",
        "requires": "llm(task)",
        "prompt": "Wrap after {{attempt.previous_findings}}",
        "outputs": ["review.findings"],
    }
    data["modules"]["repair"] = {"type": "exec", "cmd": "repair {{wave.id}}"}
    data["flows"]["build"][2] = {
        "use": "wrap",
        "on_findings": {"call": "repair", "max": 5, "stop_on_stagnation": True},
    }

    def report(req: SessionRequest, result: str) -> None:
        if result == "ok":
            path = Path(req.env["DOP_OUTPUT_DIR"]) / "review.findings.json"
            path.write_text(json.dumps([{"severity": "high", "body": "broken"}]), encoding="utf-8")

    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    harness = WrapHarness("ok", "fail", "ok", "ok", on_wrap=report)

    def run(resume: bool) -> Any:
        engine = _engine(WorkflowSpec.model_validate(data), tmp_path, tasks, harness, Execs())
        return asyncio.run(engine.run_wave(resume=resume))

    first = run(False)
    assert not first.ok
    run(True)
    events = EventJournal(tmp_path / "runs" / first.run_id).read_events()
    (ended,) = [e for e in events if isinstance(e, LoopEndedEvent)]
    assert (ended.attempt, ended.reason) == (3, "stagnation")
    assert "broken" in harness.wraps[-1].prompt
    assert len(harness.wraps) == 3


_WRAP_NODE: dict[str, Any] = {"node_id": "build/wrap", "flow": "build", "step_id": "wrap", "node_type": "file-tasks"}
_WAVE_START: dict[str, Any] = {"run_id": "r", "workflow": "w", "entry": "build", "wave_units": []}


def _failed_wrap() -> list[Any]:
    return [
        RunStartedEvent(**_WAVE_START),
        NodeStartedEvent(**_WRAP_NODE, attempt=1),
        SessionBoundEvent(node_id="build/wrap", session_id="s-wrap"),
        TaskCreatedEvent(node_id="build/wrap", index=0, created="T-7"),
        NodeFailedEvent(node_id="build/wrap", error="boom"),
        RunCompletedEvent(run_id="r", ok=False),
        RunStartedEvent(**_WAVE_START, resumed=True),
    ]


@pytest.mark.order_free
def test_the_rerun_of_a_failed_step_holds_its_session_and_created_tasks_before_it_starts() -> None:
    # the resume stopped before the node started, and the run is resumed once more
    log = build_replay_log([*_failed_wrap(), RunStartedEvent(**_WAVE_START, resumed=True)])
    failed, rerun = log.executions["build/wrap"]
    assert failed.terminal == "failed" and failed.retried
    assert rerun.terminal is None and not rerun.retried
    assert rerun.session_id == "s-wrap" and rerun.created == {0: "T-7"}
    assert log.rerun_attempts("build/wrap", 2) == [1]
    assert log.rerun_attempts("build/wrap", 1) == []


@pytest.mark.order_free
def test_a_journal_that_reruns_a_failed_step_under_its_number_replays_it_as_one_execution() -> None:
    log = build_replay_log([*_failed_wrap(), NodeStartedEvent(**_WRAP_NODE, attempt=1)])
    (rec,) = log.executions["build/wrap"]
    assert rec.terminal is None and not rec.retried
