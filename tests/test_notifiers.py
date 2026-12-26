"""Notifier plugins (`dopflow.notifiers`): they receive round and run events, a failing one is
journaled and harmless, and the landed event carries findings re-anchored to the landed commit."""

import asyncio
import json
import os
import subprocess
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest

from dopflow import notifiers as registry
from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.journal import EventJournal, NotifierFailedEvent, UnitRunStartedEvent
from dopflow.notifiers import load_notifier, parse_hunks, reanchor_findings, shift_line
from dopflow.plugin import (
    CONTRACT_VERSION,
    NotifierEvent,
    RoundEnded,
    RoundStarted,
    RunLanded,
    UnitEnded,
    VerifyResults,
)
from dopflow.plugins import build_workspace_provider
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider


class Recorder:
    name = "recorder"
    contract_version = CONTRACT_VERSION

    def __init__(self) -> None:
        self.events: list[Any] = []

    def notify(self, event: NotifierEvent) -> None:
        self.events.append(event)

    def kinds(self) -> list[str]:
        return [e.kind for e in self.events]


class Broken:
    name = "broken"
    contract_version = CONTRACT_VERSION

    def notify(self, event: NotifierEvent) -> None:
        raise RuntimeError(f"cannot deliver {event.kind}")


def _tasks(path: Path, *ids: str) -> FakeTaskProvider:
    return FakeTaskProvider([{"id": i, "title": i, "status": "ready"} for i in ids])


class Execs:
    async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        return ExecResult(0, stdout="ok")


def _wave_workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "wave-demo",
            "entry": "build",
            "scheduler": {"land": "land"},
            "tasks": {"provider": "yaml", "transitions": {"landed": {"to": "done"}}},
            "modules": {
                "commit": {"type": "exec", "cmd": "commit {{task.id}}"},
                "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "merge"},
            },
            "flows": {
                "build": [{"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "commit"}],
                "land": [{"use": "merge"}],
            },
        }
    )


def _wave(tmp_path: Path, *notifiers: Any) -> Any:
    engine = StepEngine(
        _wave_workflow(),
        runs_dir=tmp_path / "runs",
        tasks=_tasks(tmp_path / "tasks.yaml", "T-1", "T-2"),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=Execs(),
        installed_harnesses=["claude"],
        notifiers=list(notifiers),
    )
    return asyncio.run(engine.run_wave())


def _registered(monkeypatch: pytest.MonkeyPatch, **named: type) -> None:
    real = registry.entry_points

    def fake(*, group: str) -> list[EntryPoint]:
        eps = list(real(group=group))
        if group == registry.NOTIFIER_GROUP:
            eps += [EntryPoint(name=n, value=f"{__name__}:{c.__name__}", group=group) for n, c in named.items()]
        return eps

    monkeypatch.setattr(registry, "entry_points", fake)


# ------------------------------------------------------------------ #1 registry and events


def test_a_notifier_from_the_entry_point_group_is_named_in_the_policy_and_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registered(monkeypatch, recorder=Recorder)
    accounts = {"acct": {"harness": "claude", "models": {"session": "opus"}}}
    policy = PolicySpec.model_validate({"accounts": accounts, "notifiers": ["recorder"]})
    assert policy.notifiers == ["recorder"]
    assert isinstance(load_notifier("recorder"), Recorder)
    with pytest.raises(ValueError, match="unknown notifier 'nope'"):
        PolicySpec.model_validate({"accounts": accounts, "notifiers": ["nope"]})


@pytest.mark.usefixtures("pool_order")
def test_a_notifier_receives_round_start_unit_end_verify_results_and_round_end(tmp_path: Path) -> None:
    recorder = Recorder()
    outcome = _wave(tmp_path, recorder)
    assert outcome.ok and outcome.landed, outcome.error

    kinds = recorder.kinds()
    assert kinds[0] == "round_started" and kinds[-1] == "round_ended"
    assert sorted(kinds[1:-1]) == ["run_landed"] * 2 + ["unit_ended"] * 2 + ["verify_results"] * 2
    started, ended = recorder.events[0], recorder.events[-1]
    assert isinstance(started, RoundStarted) and started.round_id == outcome.run_id
    assert started.units == ["T-1", "T-2"]
    assert isinstance(ended, RoundEnded) and ended.ok and ended.landed and ended.units == ["T-1", "T-2"]
    assert ended.report["run_id"] == outcome.run_id  # the report data of the wave run
    units = [e for e in recorder.events if isinstance(e, UnitEnded)]
    assert sorted(u.unit_id for u in units) == ["T-1", "T-2"]
    assert all(u.round_id == outcome.run_id and u.status == "ok" and u.landed for u in units)
    assert all(u.report is not None and u.report["run_id"] == u.run_id for u in units)
    assert sorted(e.round_id for e in recorder.events if isinstance(e, RunLanded)) == [outcome.run_id] * 2
    verified = [e for e in recorder.events if isinstance(e, VerifyResults)]
    assert sorted(v.unit_id for v in verified) == ["T-1", "T-2"] and all(v.ok for v in verified)
    # each unit's verify results come before its end
    for unit in units:
        assert kinds.index("verify_results") < recorder.events.index(unit)


def test_a_run_outside_a_wave_notifies_its_verify_results_and_end(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "plain",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"work": {"type": "exec", "cmd": "work"}},
            "flows": {"build": [{"use": "work"}]},
        }
    )
    recorder = Recorder()
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_tasks(tmp_path / "tasks.yaml", "T-1"),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=Execs(),
        installed_harnesses=["claude"],
        notifiers=[recorder],
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok
    assert recorder.kinds() == ["verify_results", "unit_ended"]
    assert recorder.events[1].round_id is None and recorder.events[1].run_id == outcome.run_id


# ------------------------------------------------------------------ #2 a failing notifier


@pytest.mark.usefixtures("pool_order")
def test_a_failing_notifier_is_journaled_and_fails_neither_the_run_nor_the_round(tmp_path: Path) -> None:
    recorder = Recorder()
    outcome = _wave(tmp_path, Broken(), recorder)
    assert outcome.ok and outcome.landed, outcome.error
    # the notifier after the broken one still receives every event
    assert recorder.kinds()[0] == "round_started" and recorder.kinds()[-1] == "round_ended"
    wave_failures = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NotifierFailedEvent)]
    assert {e.notified for e in wave_failures} >= {"round_started", "unit_ended", "round_ended"}
    assert all(e.notifier == "broken" and e.error.startswith("cannot deliver") for e in wave_failures)
    # a unit run journals its own failures
    started = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, UnitRunStartedEvent)]
    unit = EventJournal(outcome.events_path.parent.parent / str(started[0].run_id))
    assert [e.notified for e in unit.read_events() if isinstance(e, NotifierFailedEvent)] == ["verify_results", "run_landed"]
    assert unit.reconstruct().status == "completed"


@pytest.mark.usefixtures("pool_order")
def test_a_notifier_that_removes_the_runs_dir_variable_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Unsetter(Recorder):
        def notify(self, event: NotifierEvent) -> None:
            super().notify(event)
            os.environ.pop(registry.RUNS_DIR_ENV, None)

    monkeypatch.delenv(registry.RUNS_DIR_ENV, raising=False)
    unsetter = Unsetter()
    outcome = _wave(tmp_path, unsetter)
    assert outcome.ok and outcome.landed, outcome.error
    assert unsetter.kinds()[-1] == "round_ended"
    assert registry.RUNS_DIR_ENV not in os.environ


# ------------------------------------------------------------------ #3 re-anchored findings


def test_a_line_outside_the_hunks_moves_by_their_offset_and_one_inside_a_hunk_loses_its_line() -> None:
    # two lines inserted after line 0, line 4 replaced by two lines, line 7 deleted
    hunks = parse_hunks("@@ -0,0 +1,2 @@\n+x\n+y\n@@ -4 +6,2 @@\n-l4\n+a\n+b\n@@ -7 +10,0 @@\n-l7\n")
    assert hunks == [(0, 0, 1, 2), (4, 1, 6, 2), (7, 1, 10, 0)]
    assert [shift_line(hunks, n) for n in (1, 3)] == [3, 5]
    assert shift_line(hunks, 4) is None and shift_line(hunks, 7) is None
    assert [shift_line(hunks, n) for n in (5, 6, 8)] == [8, 9, 10]  # after 2 inserted, +1, then -1
    assert shift_line([], 9) == 9


def test_findings_are_re_anchored_per_file_and_those_without_a_line_stay() -> None:
    found = [
        {"file": "a.txt", "line": 8, "severity": "low", "body": "moves"},
        {"file": "a.txt", "line": 4, "severity": "high", "body": "changed"},
        {"file": "b.txt", "line": 4, "severity": "low", "body": "untouched file"},
        {"file": "a.txt", "severity": "low", "body": "file level"},
        {"severity": "low", "body": "general"},
    ]
    anchored = reanchor_findings(found, lambda file: [(0, 0, 1, 2), (4, 1, 6, 1)] if file == "a.txt" else [])
    assert anchored == [
        {"file": "a.txt", "line": 10, "severity": "low", "body": "moves"},
        {"file": "a.txt", "severity": "high", "body": "changed", "changed_during_landing": True},
        {"file": "b.txt", "line": 4, "severity": "low", "body": "untouched file"},
        {"file": "a.txt", "severity": "low", "body": "file level"},
        {"severity": "low", "body": "general"},
    ]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_the_landed_event_carries_findings_re_anchored_to_the_landed_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    (repo / "README").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "base")

    findings = [
        {"file": "a.txt", "line": 8, "severity": "low", "body": "outside"},
        {"file": "a.txt", "line": 4, "severity": "high", "body": "inside"},
        {"file": "../escape.txt", "line": 3, "severity": "low", "body": "outside the repository"},
        {"file": "/etc/hostname", "line": 1, "severity": "low", "body": "absolute"},
    ]
    wf = WorkflowSpec.model_validate(
        {
            "name": "land-demo",
            "entry": "build",
            "scheduler": {"land": "land"},
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {
                    "type": "exec",
                    "cmd": "seq 1 10 | sed 's/^/l/' > a.txt && git add a.txt && git commit -qm impl",
                },
                "review": {
                    "type": "exec",
                    "cmd": f"echo '{json.dumps({'review.findings': findings})}'",
                    "outputs": ["review.findings"],
                },
                # the landing changes the file: two lines inserted on top, line 4 replaced
                "rework": {
                    "type": "exec",
                    "cmd": "sed -i -e '4s/.*/changed/' -e '1i x\\ny' a.txt && git commit -qam rework",
                },
                "merge": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "git -C {{base.dir}} merge -q --ff-only {{lane.branch}}",
                },
            },
            "flows": {"build": [{"use": "impl"}, {"use": "review"}], "land": [{"use": "rework"}, {"use": "merge"}]},
        }
    )
    recorder = Recorder()
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_tasks(tmp_path / "tasks.yaml", "T-1"),
        workspace=build_workspace_provider(repo),
        exec_runner=default_exec_runner,
        installed_harnesses=["claude"],
        notifiers=[recorder],
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok and outcome.landed, outcome.error

    landed = [e for e in recorder.events if isinstance(e, RunLanded)]
    assert len(landed) == 1 and recorder.kinds()[-1] == "run_landed"
    assert landed[0].commit == _git(repo, "rev-parse", "main")
    assert [{k: v for k, v in f.items() if k != "id"} for f in landed[0].findings] == [
        {"file": "a.txt", "line": 10, "severity": "low", "body": "outside", "actionable": True},
        {"file": "a.txt", "severity": "high", "body": "inside", "actionable": True, "changed_during_landing": True},
        {"file": "../escape.txt", "line": 3, "severity": "low", "body": "outside the repository", "actionable": True},
        {"file": "/etc/hostname", "line": 1, "severity": "low", "body": "absolute", "actionable": True},
    ]
    # the events before the landed one were sent too
    assert recorder.kinds() == ["verify_results", "unit_ended", "run_landed"]


# ------------------------------------------------------------------ #4 public API


def test_the_notifier_protocol_and_its_event_types_are_exported_from_the_plugin_module() -> None:
    from dopflow import plugin

    for name in ("Notifier", "NotifierEvent", "RoundStarted", "UnitEnded", "VerifyResults", "RoundEnded", "RunLanded"):
        assert name in plugin.__all__ and hasattr(plugin, name)
