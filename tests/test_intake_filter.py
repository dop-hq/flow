"""`--intake <field>=<value>`: an ad-hoc filter that narrows the workflow's intake for `dop plan`
and `dop run`, journaled with each run and kept by a run that is continued."""

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow import cli
from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine, WaveRefused
from dopflow.journal import EventJournal, PoolStartedEvent, RunStartedEvent, format_event
from dopflow.protocols import Task
from dopflow.rules import BuiltinRules, filtered, parse_intake_filters, unknown_filter_keys
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

pytestmark = pytest.mark.usefixtures("pool_order")

TASKS: list[dict[str, Any]] = [
    {"id": "T-1", "title": "one", "status": "ready", "labels": ["host"], "meta": {"milestone": "m-0"}},
    {"id": "T-2", "title": "two", "status": "ready", "labels": ["core"], "meta": {"milestone": "m-0"}},
    {"id": "T-3", "title": "three", "status": "ready", "labels": [], "meta": {"milestone": "m-1"}},
]


def _clauses(*values: str) -> list[str]:
    return [str(f) for f in parse_intake_filters(values)]


# ------------------------------------------------------------------ parsing and matching


def test_clauses_repeat_and_separate_by_comma() -> None:
    assert _clauses("milestone=m-0,label!=host", "kind=task", "kind=task") == [
        "milestone=m-0",
        "label!=host",
        "kind=task",
    ]
    assert parse_intake_filters([]) == ()


def test_the_first_operator_splits_so_a_value_may_hold_an_equals_sign() -> None:
    (one, two) = parse_intake_filters(["note=a=b", "note!=c!=d"])
    assert (one.field, one.op, one.value) == ("note", "=", "a=b")
    assert (two.field, two.op, two.value) == ("note", "!=", "c!=d")


def test_blanks_around_a_key_and_a_value_are_dropped() -> None:
    assert _clauses("milestone = m-0 , label != host") == ["milestone=m-0", "label!=host"]


@pytest.mark.parametrize("bad", ["a= ", "a!=  ", " =b", "", "milestone", "=m-0", "!=m-0", "milestone=", "milestone!=", "a=1,", "a=1,,b=2"])
def test_malformed_clauses_are_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="--intake"):
        parse_intake_filters([bad])


def _task(**over: Any) -> Task:
    return Task(id="T", title="t", **over)


@pytest.mark.parametrize(
    ("task", "clause", "admitted"),
    [
        (_task(), "status=ready", True),
        (_task(), "status!=ready", False),
        (_task(), "status=Ready", False),
        (_task(kind="bug"), "kind=bug", True),
        (_task(tier="deep"), "tier=deep", True),
        (_task(), "tier=deep", False),
        (_task(), "tier!=deep", True),
        (_task(parent_id="P-1"), "parent=P-1", True),
        (_task(), "parent!=P-1", True),
        (_task(labels=["a", "b"]), "label=b", True),
        (_task(labels=["a", "b"]), "labels=b", True),
        (_task(labels=["a", "b"]), "label!=b", False),
        (_task(labels=["a"]), "label!=b", True),
        (_task(meta={"milestone": "m-0"}), "milestone=m-0", True),
        (_task(meta={"milestone": "m-0"}), "milestone!=m-0", False),
        (_task(meta={"milestone": None}), "milestone=None", False),
        (_task(meta={"milestone": None}), "milestone!=m-0", True),
        (_task(meta={"milestone": ""}), "milestone!=m-0", True),
        (_task(), "milestone=m-0", False),
        (_task(), "milestone!=m-0", True),
        (_task(meta={"priority": 1}), "priority=1", True),
        (_task(meta={"urgent": True}), "urgent=true", True),
        (_task(meta={"areas": ["cli", "docs"]}), "areas=docs", True),
        (_task(meta={"areas": ["cli", "docs"]}), "areas!=docs", False),
        (_task(meta={"areas": []}), "areas!=docs", True),
    ],
)
def test_matching(task: Task, clause: str, admitted: bool) -> None:
    rules = filtered(BuiltinRules(), parse_intake_filters([clause]))
    assert (rules.intake(task) is None) is admitted


def test_clauses_are_and_combined_and_the_reason_names_the_unmet_one() -> None:
    rules = filtered(BuiltinRules(), parse_intake_filters(["milestone=m-0,label!=host"]))
    assert rules.intake(_task(meta={"milestone": "m-0"})) is None
    assert rules.intake(_task(meta={"milestone": "m-0"}, labels=["host"])) == "does not meet --intake label!=host"


def test_the_filter_never_admits_more_than_the_workflow_intake() -> None:
    rules = filtered(BuiltinRules(), parse_intake_filters(["status=todo"]))
    assert rules.intake(_task(status="todo")) == "status todo, intake takes ready"
    assert rules.units([_task()]) == BuiltinRules().units([_task()])
    base = BuiltinRules()
    assert filtered(base, ()) is base


def test_unknown_keys_are_those_no_task_carries() -> None:
    board = [_task(meta={"milestone": None})]
    filters = parse_intake_filters(["milestone=m,nope=1,nope!=2,tier=deep,label=x"])
    assert unknown_filter_keys(filters, board) == ["nope"]


# ------------------------------------------------------------------ the command line


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **over: Any) -> list[str]:
    monkeypatch.chdir(tmp_path)
    workflow: dict[str, Any] = {
        "name": "filter-demo",
        "entry": "build",
        "tasks": {"provider": "yaml"},
        "modules": {"work": {"type": "exec", "cmd": "true"}},
        "flows": {"build": [{"use": "work"}]},
        **over,
    }
    Path("workflow.yaml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    Path("tasks.yaml").write_text(yaml.safe_dump({"tasks": TASKS}), encoding="utf-8")
    return ["--tasks", "tasks.yaml", "--runs-dir", "runs", "--harness", "claude"]


def _invoke(*args: str) -> Any:
    return CliRunner().invoke(app, list(args), env={"COLUMNS": "200"})


def _started(runs: Path) -> list[RunStartedEvent]:
    return [
        e
        for journal in sorted(runs.glob("*/events.jsonl"))
        for e in EventJournal(journal.parent).read_events()
        if isinstance(e, RunStartedEvent)
    ]


def test_dop_plan_names_the_unmet_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _project(tmp_path, monkeypatch)
    res = _invoke("plan", *args, "--intake", "milestone=m-0", "--intake", "label!=host")
    assert res.exit_code == 0, res.output
    assert "Intake filters (--intake): milestone=m-0, label!=host" in res.output
    assert "T-1: does not meet --intake label!=host" in res.output
    assert "T-3: does not meet --intake milestone=m-0" in res.output
    assert "would start first:\n  T-2" in res.output
    assert "warning" not in res.output


def test_dop_plan_warns_once_about_a_key_no_task_carries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _project(tmp_path, monkeypatch)
    res = _invoke("plan", *args, "--intake", "sprint=1,sprint!=2")
    assert res.exit_code == 0, res.output
    assert res.output.count("no task on the board carries 'sprint'") == 1


@pytest.mark.parametrize("command", ["plan", "run"])
def test_a_malformed_filter_or_only_stops_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    args = _project(tmp_path, monkeypatch)
    res = _invoke(command, *args, "--intake", "milestone")
    assert res.exit_code == 1 and "--intake" in res.output and "milestone" in res.output
    res = _invoke(command, *args, "--only", "T-1", "--intake", "milestone=m-0")
    assert res.exit_code == 1 and "--intake" in res.output and "--only" in res.output
    assert not Path("runs").exists()


def test_dop_run_runs_what_the_filter_admits_and_journals_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _project(tmp_path, monkeypatch)
    res = _invoke("run", *args, "--intake", "milestone=m-0,label!=host")
    assert res.exit_code == 0, res.output
    (start,) = _started(tmp_path / "runs")
    assert start.only_task == "T-2"
    assert start.intake_filters == ["milestone=m-0", "label!=host"]
    assert "intake milestone=m-0,label!=host" in format_event(start)


def test_dop_run_without_a_filter_journals_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _project(tmp_path, monkeypatch)
    assert _invoke("run", *args).exit_code == 0
    assert [s.intake_filters for s in _started(tmp_path / "runs")] == [None, None, None]


def test_detach_forwards_the_filters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _project(tmp_path, monkeypatch)
    calls: list[list[str]] = []
    real_popen = subprocess.Popen

    class Fake:
        pid = 4242

        def poll(self) -> None:
            return None

    def popen(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return real_popen(argv, **kw)
        calls.append(argv)
        Path("runs/scheduler.json").write_text(json.dumps({"pid": 4242, "units": {}}), encoding="utf-8")
        return Fake()

    monkeypatch.setattr(cli.subprocess, "Popen", popen)
    res = _invoke("run", *args, "--detach", "--intake", "milestone=m-0,label!=host", "--intake", "sprint!=1")
    assert res.exit_code == 0, res.output
    (argv,) = calls
    forwarded = [argv[i + 1] for i, a in enumerate(argv) if a == "--intake"]
    assert forwarded == ["milestone=m-0", "label!=host", "sprint!=1"]
    assert res.output.count("no task on the board carries 'sprint'") == 1


# ------------------------------------------------------------------ waves and resumes


def _wave_data() -> dict[str, Any]:
    return {
        "name": "wave-filter",
        "entry": "build",
        "scheduler": {"land": "land"},
        "tasks": {"provider": "yaml", "transitions": {"landed": {"to": "done"}}},
        "modules": {
            "impl": {"type": "exec", "cmd": "impl {{task.id}}"},
            "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "merge"},
            "finish": {"type": "exec", "cmd": "finish"},
        },
        "flows": {
            "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}, {"use": "finish"}],
            "unit": [{"use": "impl"}],
            "land": [{"use": "merge"}],
        },
    }


class _Execs:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.cmds: list[str] = []

    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        self.cmds.append(cmd)
        if self.fail and cmd == "finish":
            return ExecResult(1, stderr="boom")
        return ExecResult(0, stdout="ok")


def _engine(tmp_path: Path, execs: _Execs, *clauses: str) -> StepEngine:
    return StepEngine(
        WorkflowSpec.model_validate(_wave_data()),
        runs_dir=tmp_path / "runs",
        tasks=FakeTaskProvider(TASKS),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=execs,
        installed_harnesses=["claude"],
        intake_filters=parse_intake_filters(clauses),
    )


def test_a_wave_takes_in_what_the_filter_admits(tmp_path: Path) -> None:
    execs = _Execs()
    outcome = asyncio.run(_engine(tmp_path, execs, "milestone=m-0").run_wave())
    assert outcome.ok, outcome.error
    assert sorted(c for c in execs.cmds if c.startswith("impl")) == ["impl T-1", "impl T-2"]
    starts = _started(tmp_path / "runs")
    assert len(starts) == 3 and all(s.intake_filters == ["milestone=m-0"] for s in starts)
    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    assert [e.units for e in events if isinstance(e, PoolStartedEvent)] == [["T-1", "T-2"]]


def test_a_continued_wave_keeps_the_filters_it_started_with_and_takes_no_others(tmp_path: Path) -> None:
    failed = asyncio.run(_engine(tmp_path, _Execs(fail=True), "milestone=m-0").run_wave())
    assert not failed.ok
    with pytest.raises(WaveRefused, match=r"milestone=m-0.*milestone=m-1"):
        asyncio.run(_engine(tmp_path, _Execs(), "milestone=m-1").run_wave(resume=True))
    engine = _engine(tmp_path, _Execs())
    outcome = asyncio.run(engine.run_wave(resume=True))
    assert outcome.run_id == failed.run_id
    wave = EventJournal(tmp_path / "runs" / outcome.run_id)
    assert wave.reconstruct().intake_filters == ["milestone=m-0"]
    starts = [e for e in wave.read_events() if isinstance(e, RunStartedEvent)]
    assert [s.intake_filters for s in starts] == [["milestone=m-0"], ["milestone=m-0"]]


def test_dop_run_on_a_wave_workflow_takes_the_filters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _project(tmp_path, monkeypatch, **_wave_data())
    data = yaml.safe_load(Path("workflow.yaml").read_text(encoding="utf-8"))
    data["modules"] = {name: {**mod, "cmd": "true"} for name, mod in data["modules"].items()}
    Path("workflow.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    res = _invoke("run", *args, "--repo", str(tmp_path), "--intake", "label!=host", "--intake", "milestone=m-0")
    assert res.exit_code == 0, res.output
    starts = _started(tmp_path / "runs")
    assert sorted(s.only_task or "wave" for s in starts) == ["T-2", "wave"]
    assert all(s.intake_filters == ["label!=host", "milestone=m-0"] for s in starts)


@pytest.mark.parametrize(("clause", "admitted"), [("milestone=m-0", True), ("milestone=m-1", False)])
def test_the_commands_of_a_running_wave_read_its_filters(tmp_path: Path, clause: str, admitted: bool) -> None:
    journal = EventJournal(tmp_path / "20261201-0900-aaaa")
    journal.append(
        RunStartedEvent(run_id=journal.run_id, workflow="w", entry="build", wave_units=[], intake_filters=[clause])
    )
    rules = cli._wave_rules(journal, WorkflowSpec.model_validate(_wave_data()))
    assert (rules.intake(Task(id="T", title="t", meta={"milestone": "m-0"})) is None) is admitted


def test_an_older_journal_without_filters_loads(tmp_path: Path) -> None:
    journal = EventJournal(tmp_path / "20261201-0900-aaaa")
    journal.append(RunStartedEvent(run_id=journal.run_id, workflow="w", entry="build", only_task="T-1"))
    assert journal.reconstruct().intake_filters == []


def test_a_resumed_run_outside_a_wave_keeps_its_filters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _project(tmp_path, monkeypatch)
    old = EventJournal(tmp_path / "runs" / "20261201-0900-aaaa")
    old.append(
        RunStartedEvent(
            run_id=old.run_id, workflow="filter-demo", entry="build", only_task="T-3",
            intake_filters=["milestone=m-1"],
        )
    )
    res = _invoke("resume", *args)
    assert res.exit_code == 0, res.output
    starts = _started(tmp_path / "runs")
    assert [(s.only_task, s.intake_filters) for s in starts] == [("T-3", ["milestone=m-1"])] * 2
