"""Cross-run edge round counts, discarded-work detection, `dop reset`, and `rounds.across_runs`."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EdgeTakenEvent,
    EventJournal,
    RoundsCarriedEvent,
    RoundsResetEvent,
    WorkDiscardedEvent,
)
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec, load_workflow
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider
from dopflow_git_worktree.workspace import GitWorktreeProvider
from dopflow_yaml.provider import YamlTaskProvider

cli_runner = CliRunner()


def _minimal_workflow(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": "rounds-demo",
        "modules": {"step": {"type": "exec", "cmd": "echo ok"}},
        "flows": {"build": [{"use": "step"}]},
    }
    if extra:
        doc.update(extra)
    return doc


def test_rounds_across_runs_defaults_to_keep() -> None:
    wf = WorkflowSpec.model_validate(_minimal_workflow())
    assert wf.rounds.across_runs == "keep"


def test_rounds_across_runs_accepts_keep_and_reset(tmp_path: Path) -> None:
    for value in ("keep", "reset"):
        path = tmp_path / f"wf-{value}.yaml"
        path.write_text(yaml.safe_dump(_minimal_workflow({"rounds": {"across_runs": value}})), encoding="utf-8")
        wf = load_workflow(path)
        assert wf.rounds.across_runs == value
        res = cli_runner.invoke(app, ["validate", str(path)])
        assert res.exit_code == 0, res.output


def test_dop_validate_rejects_invalid_rounds_across_runs(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump(_minimal_workflow({"rounds": {"across_runs": "never"}})), encoding="utf-8")
    res = cli_runner.invoke(app, ["validate", str(bad)])
    assert res.exit_code == 1
    assert "rounds" in res.output or "across_runs" in res.output

    extra_key = tmp_path / "extra.yaml"
    extra_key.write_text(yaml.safe_dump(_minimal_workflow({"rounds": {"unknown": True}})), encoding="utf-8")
    res2 = cli_runner.invoke(app, ["validate", str(extra_key)])
    assert res2.exit_code == 1


def _workflow_file(tmp_path: Path) -> Path:
    """A workflow without a board, so `dop reset` records the id as given."""
    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(_minimal_workflow()), encoding="utf-8")
    return path


def test_dop_reset_journals_reset_and_spend_consumes_it(tmp_path: Path) -> None:
    from dopflow.resets import open_resets, read_resets, spend_reset

    runs_dir = tmp_path / "runs"
    wf_path = _workflow_file(tmp_path)
    res = cli_runner.invoke(
        app,
        ["reset", "TASK-1", "-w", str(wf_path), "--runs-dir", str(runs_dir), "--reason", "task text changed"],
    )
    assert res.exit_code == 0, res.output
    assert "TASK-1" in res.output
    assert "resets.jsonl" in res.output

    pending = open_resets(runs_dir)
    assert "TASK-1" in pending
    assert pending["TASK-1"].reason == "task text changed"

    spent = spend_reset(runs_dir, "TASK-1", run_id="20261215-1200-aaaa")
    assert spent is not None and spent.reason == "task text changed"
    assert open_resets(runs_dir) == {}
    assert [e.event for e in read_resets(runs_dir)] == ["rounds_reset", "reset_used"]


def test_journal_reconstruct_and_replay_rounds_events(tmp_path: Path) -> None:
    from dopflow.journal import (
        EdgeTakenEvent,
        EventJournal,
        RoundsCarriedEvent,
        RoundsResetEvent,
        RunStartedEvent,
        WorkDiscardedEvent,
        build_replay_log,
        format_event,
        reconstruct_state,
    )

    j = EventJournal(tmp_path / "runs" / "20261215-1200-aaaa")
    j.append(RunStartedEvent(run_id=j.run_id, workflow="w", entry="build", only_task="TASK-1"))
    carried = RoundsCarriedEvent(
        task_id="TASK-1",
        from_run="20261215-1100-0000",
        edge_counts={"TASK-1::build/review:on_findings": 2},
        commit="a" * 40,
    )
    j.append(carried)
    j.append(
        EdgeTakenEvent(
            node_id="build/review",
            task_id="TASK-1",
            flow="build",
            step_id="review",
            edge="on_findings",
            target="implement",
            count=3,
        )
    )
    discarded = WorkDiscardedEvent(
        task_id="TASK-1",
        discarded_run="20261215-1100-0000",
        commit="b" * 40,
        prior_edge_counts={"TASK-1::build/review:on_findings": 2},
    )
    j.append(discarded)
    reset_ev = RoundsResetEvent(task_id="TASK-1", from_run="20261215-1100-0000", reason="spec updated")
    j.append(reset_ev)

    events = j.read_events()
    state = reconstruct_state(events)
    assert state.edge_counts["TASK-1::build/review:on_findings"] == 3
    assert any("20261215-1100-0000" in w and "bbbbbbbbbbbb" in w for w in state.warnings)

    replay = build_replay_log(events)
    assert replay.initial_edge_counts["TASK-1::build/review:on_findings"] == 2
    assert replay.edge_counts["TASK-1::build/review:on_findings"] == 3

    assert "20261215-1100-0000" in format_event(carried)
    assert "bbbbbbbbbbbb" in format_event(discarded)
    assert "spec updated" in format_event(reset_ev)


def _review_workflow(*, max_rounds: int = 2, across_runs: str | None = None) -> WorkflowSpec:
    doc: dict[str, Any] = {
        "name": "review-rounds",
        "tasks": {"provider": "yaml"},
        "modules": {
            "implement": {"type": "agent", "prompt": "impl {{review.findings}}"},
            "review": {"type": "agent", "prompt": "review", "outputs": ["review.findings"]},
        },
        "flows": {
            "build": [
                {"use": "implement"},
                {"use": "review", "on_findings": {"goto": "implement", "max": max_rounds}},
            ]
        },
    }
    if across_runs is not None:
        doc["rounds"] = {"across_runs": across_runs}
    return WorkflowSpec.model_validate(doc)


class _ScriptedHarness:
    name = "claude"
    supports_subagents = False

    def __init__(self, findings_seq: list[list[dict[str, Any]]], *, on_impl: Any = None) -> None:
        self.findings_seq = list(findings_seq)
        self.on_impl = on_impl
        self.impl_calls = 0
        self.review_calls = 0

    async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
        if req.prompt.startswith("impl"):
            self.impl_calls += 1
            if self.on_impl is not None:
                self.on_impl(req.cwd, self.impl_calls)
            return SessionResult(ok=True, session_id=f"impl-{self.impl_calls}")
        out_dir = Path(req.env["DOP_OUTPUT_DIR"])
        self.review_calls += 1
        findings = self.findings_seq.pop(0) if self.findings_seq else [{"severity": "high", "body": "still broken"}]
        (out_dir / "review.findings.json").write_text(json.dumps(findings), encoding="utf-8")
        return SessionResult(ok=True, session_id=f"rev-{self.review_calls}")

    def read_usage(self, bucket: str | None = None) -> None:
        return None


def test_second_run_escalates_at_once_when_first_run_reached_max(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        yaml.safe_dump({"tasks": [{"id": "TASK-1", "title": "Fix bug", "status": "ready"}]}),
        encoding="utf-8",
    )
    tasks = YamlTaskProvider(tasks_file)
    ws = FakeWorkspaceProvider(tmp_path / "ws")
    runs_dir = tmp_path / "runs"
    wf = _review_workflow(max_rounds=2)

    # Run 1: review always returns a blocking finding -> takes on_findings twice (count 1, 2), then escalates
    h1 = _ScriptedHarness(
        [
            [{"severity": "high", "body": "f1"}],
            [{"severity": "high", "body": "f2"}],
            [{"severity": "high", "body": "f3"}],
        ]
    )
    eng1 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h1)
    out1 = asyncio.run(eng1.run(only_task="TASK-1"))
    assert not out1.ok
    assert "max=2 exhausted" in (out1.error or "")
    assert h1.impl_calls == 3 and h1.review_calls == 3

    # Task file names Run 1
    reloaded = YamlTaskProvider(tasks_file)
    assert reloaded.get_task("TASK-1").runs == [out1.run_id]

    # Re-open task as ready for Run 2 (simulating operator re-running dop run)
    reloaded.set_status("TASK-1", "ready")

    # Run 2: starts at count=2 -> first review finding escalates at once (no edge taken, only 1 impl + 1 review)
    h2 = _ScriptedHarness([[{"severity": "high", "body": "still broken"}]])
    eng2 = StepEngine(wf, runs_dir=runs_dir, tasks=reloaded, workspace=ws, harness_factory=lambda _: h2)
    out2 = asyncio.run(eng2.run(only_task="TASK-1"))
    assert not out2.ok
    assert "max=2 exhausted" in (out2.error or "")
    assert h2.impl_calls == 1 and h2.review_calls == 1

    events2 = EventJournal(out2.events_path.parent).read_events()
    carried = [e for e in events2 if isinstance(e, RoundsCarriedEvent)]
    assert len(carried) == 1 and carried[0].from_run == out1.run_id
    assert carried[0].edge_counts == {"TASK-1::build/review:on_findings": 2}
    assert not [e for e in events2 if isinstance(e, EdgeTakenEvent)]
    assert YamlTaskProvider(tasks_file).get_task("TASK-1").runs == [out1.run_id, out2.run_id]


def test_new_run_reads_only_latest_run_journal_and_never_scans_runs_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = FakeTaskProvider([{"id": "TASK-1", "title": "Chain", "status": "ready"}])
    ws = FakeWorkspaceProvider(tmp_path / "ws")
    runs_dir = tmp_path / "runs"
    wf = _review_workflow(max_rounds=2)

    # Run 1 takes edge once (count=1), then clean? No, let's make Run 1 take edge once and fail on attempt 2
    calls = 0

    class _FailSecondImpl(_ScriptedHarness):
        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            nonlocal calls
            if req.prompt.startswith("impl"):
                calls += 1
                if calls == 2:
                    return SessionResult(ok=False, error="boom")
            return await super().run(req, on_event=on_event)

    eng1 = StepEngine(
        wf,
        runs_dir=runs_dir,
        tasks=tasks,
        workspace=ws,
        harness_factory=lambda _: _FailSecondImpl([[{"severity": "high", "body": "f1"}]]),
    )
    out1 = asyncio.run(eng1.run(only_task="TASK-1"))
    assert not out1.ok
    assert tasks.get_task("TASK-1").runs == [out1.run_id]

    # Run 2 fails on first impl (no edge taken in Run 2), but carries count=1 in RoundsCarriedEvent
    tasks.set_status("TASK-1", "ready")

    class _AlwaysFailImpl(_ScriptedHarness):
        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            return SessionResult(ok=False, error="impl fail")

    eng2 = StepEngine(
        wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: _AlwaysFailImpl([])
    )
    out2 = asyncio.run(eng2.run(only_task="TASK-1"))
    assert not out2.ok
    assert tasks.get_task("TASK-1").runs == [out1.run_id, out2.run_id]

    # Put a corrupt/unrelated run in runs_dir and delete Run 1's journal to prove Run 3 reads ONLY Run 2!
    (runs_dir / "20261215-0000-dead").mkdir(parents=True)
    (runs_dir / "20261215-0000-dead" / "events.jsonl").write_text("{corrupt\n", encoding="utf-8")
    out1.events_path.unlink()

    # Spy on list_run_journals to make sure round-loading does not scan runs_dir
    import dopflow.journal as journal_mod

    tasks.set_status("TASK-1", "ready")
    h3 = _ScriptedHarness(
        [[{"severity": "high", "body": "f2"}], [{"severity": "high", "body": "f3"}]]
    )
    eng3 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h3)
    # Run 3 with explicit run_id so find_resumable_run is not involved; verify only Run 2 is read
    read_ids: list[str] = []
    orig_read = EventJournal.read_events

    def spy_read(self: EventJournal) -> list[Any]:
        read_ids.append(self.run_id)
        return orig_read(self)

    monkeypatch.setattr(EventJournal, "read_events", spy_read)
    monkeypatch.setattr(
        journal_mod, "list_run_journals", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("scanned!"))
    )
    out3 = asyncio.run(eng3.run(only_task="TASK-1", run_id="20261215-1500-run3"))
    assert not out3.ok
    assert "max=2 exhausted" in (out3.error or "")
    # Run 3 carried count=1 from Run 2, took edge once as count=2, then escalated on the next review
    assert out2.run_id in read_ids
    assert out1.run_id not in read_ids
    assert "20261215-0000-dead" not in read_ids
    edges3 = [e for e in orig_read(EventJournal(out3.events_path.parent)) if isinstance(e, EdgeTakenEvent)]
    assert [e.count for e in edges3] == [2]


def test_discarded_work_warns_journals_and_restarts_rounds_from_one(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    base_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    ws_provider = GitWorktreeProvider(repo)
    tasks = FakeTaskProvider([{"id": "TASK-1", "title": "Discard test", "status": "ready"}])
    runs_dir = tmp_path / "runs"
    wf = _review_workflow(max_rounds=1)

    def commit_work(cwd: Path, call_num: int) -> None:
        (cwd / "work.txt").write_text(f"attempt {call_num}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(cwd), "add", "work.txt"], check=True)
        subprocess.run(["git", "-C", str(cwd), "commit", "-q", "-m", f"work {call_num}"], check=True)

    # Run 1 commits on the lane and reaches max=1
    h1 = _ScriptedHarness(
        [[{"severity": "high", "body": "f1"}], [{"severity": "high", "body": "f2"}]],
        on_impl=commit_work,
    )
    eng1 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws_provider, harness_factory=lambda _: h1)
    out1 = asyncio.run(eng1.run(only_task="TASK-1"))
    assert not out1.ok
    assert "max=1 exhausted" in (out1.error or "")

    # Discard the lane's commits by resetting the lane back to base
    ws = ws_provider.acquire("lane-TASK-1", "HEAD")
    ws_provider.reset(ws, base_sha, "manual-discard")
    tasks.set_status("TASK-1", "ready")

    # Run 2 detects earlier commits are gone -> warns, journals work_discarded, starts count from 1
    h2 = _ScriptedHarness([[{"severity": "high", "body": "f1"}], []], on_impl=commit_work)
    eng2 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws_provider, harness_factory=lambda _: h2)
    out2 = asyncio.run(eng2.run(only_task="TASK-1"))
    assert out2.ok, out2.error

    events2 = EventJournal(out2.events_path.parent).read_events()
    discarded = [e for e in events2 if isinstance(e, WorkDiscardedEvent)]
    assert len(discarded) == 1
    assert discarded[0].discarded_run == out1.run_id
    assert discarded[0].prior_edge_counts == {"TASK-1::build/review:on_findings": 1}
    assert any("not in the lane" in w for w in out2.state.warnings)
    edges2 = [e for e in events2 if isinstance(e, EdgeTakenEvent)]
    assert [e.count for e in edges2] == [1]


def test_dop_reset_restarts_rounds_from_one_and_journals_it(tmp_path: Path) -> None:
    tasks = FakeTaskProvider([{"id": "TASK-1", "title": "Reset test", "status": "ready"}])
    ws = FakeWorkspaceProvider(tmp_path / "ws")
    runs_dir = tmp_path / "runs"
    wf = _review_workflow(max_rounds=1)

    h1 = _ScriptedHarness([[{"severity": "high", "body": "f1"}], [{"severity": "high", "body": "f2"}]])
    eng1 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h1)
    out1 = asyncio.run(eng1.run(only_task="TASK-1"))
    assert not out1.ok
    assert "max=1 exhausted" in (out1.error or "")

    wf_path = _workflow_file(tmp_path)
    res = cli_runner.invoke(
        app, ["reset", "TASK-1", "-w", str(wf_path), "--runs-dir", str(runs_dir), "--reason", "task changed"]
    )
    assert res.exit_code == 0, res.output
    tasks.set_status("TASK-1", "ready")

    h2 = _ScriptedHarness([[{"severity": "high", "body": "f1"}], []])
    eng2 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h2)
    out2 = asyncio.run(eng2.run(only_task="TASK-1"))
    assert out2.ok, out2.error

    events2 = EventJournal(out2.events_path.parent).read_events()
    resets = [e for e in events2 if isinstance(e, RoundsResetEvent)]
    assert len(resets) == 1
    assert resets[0].from_run == out1.run_id
    assert resets[0].reason == "task changed"
    edges2 = [e for e in events2 if isinstance(e, EdgeTakenEvent)]
    assert [e.count for e in edges2] == [1]


def test_workflow_setting_rounds_across_runs_reset_starts_from_one(tmp_path: Path) -> None:
    tasks = FakeTaskProvider([{"id": "TASK-1", "title": "No carry", "status": "ready"}])
    ws = FakeWorkspaceProvider(tmp_path / "ws")
    runs_dir = tmp_path / "runs"
    wf = _review_workflow(max_rounds=1, across_runs="reset")

    h1 = _ScriptedHarness([[{"severity": "high", "body": "f1"}], [{"severity": "high", "body": "f2"}]])
    eng1 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h1)
    out1 = asyncio.run(eng1.run(only_task="TASK-1"))
    assert not out1.ok

    tasks.set_status("TASK-1", "ready")
    h2 = _ScriptedHarness([[{"severity": "high", "body": "f1"}], []])
    eng2 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h2)
    out2 = asyncio.run(eng2.run(only_task="TASK-1"))
    assert out2.ok, out2.error
    edges2 = [e for e in EventJournal(out2.events_path.parent).read_events() if isinstance(e, EdgeTakenEvent)]
    assert [e.count for e in edges2] == [1]


def test_on_fail_edge_also_carries_rounds_across_runs(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "fail-rounds",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "gate": {"type": "exec", "cmd": "gate"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "gate", "on_fail": {"goto": "impl", "max": 1}},
                ]
            },
        }
    )
    tasks = FakeTaskProvider([{"id": "TASK-1", "title": "Fail carry", "status": "ready"}])
    ws = FakeWorkspaceProvider(tmp_path / "ws")
    runs_dir = tmp_path / "runs"
    gate_calls = 0

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        nonlocal gate_calls
        if cmd == "gate":
            gate_calls += 1
            return ExecResult(1, stderr="fail")
        return ExecResult(0)

    eng1 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, exec_runner=exec_runner)
    out1 = asyncio.run(eng1.run(only_task="TASK-1"))
    assert not out1.ok and "on_fail max=1 exhausted" in (out1.error or "")
    assert gate_calls == 2

    tasks.set_status("TASK-1", "ready")
    gate_calls = 0
    eng2 = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, exec_runner=exec_runner)
    out2 = asyncio.run(eng2.run(only_task="TASK-1"))
    assert not out2.ok and "on_fail max=1 exhausted" in (out2.error or "")
    assert gate_calls == 1  # escalated at once without retrying impl!


def test_resuming_a_run_that_carried_rounds_keeps_cumulative_max(tmp_path: Path) -> None:
    tasks = FakeTaskProvider([{"id": "TASK-1", "title": "Resume carry", "status": "ready"}])
    ws = FakeWorkspaceProvider(tmp_path / "ws")
    runs_dir = tmp_path / "runs"
    wf = _review_workflow(max_rounds=2)

    # Run 1 takes on_findings once (count=1) and then fails on implement attempt 2
    impl_calls = 0

    class _FailOnSecondImpl(_ScriptedHarness):
        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            nonlocal impl_calls
            if req.prompt.startswith("impl"):
                impl_calls += 1
                if impl_calls == 2:
                    return SessionResult(ok=False, error="impl failed")
            return await super().run(req, on_event=on_event)

    eng1 = StepEngine(
        wf,
        runs_dir=runs_dir,
        tasks=tasks,
        workspace=ws,
        harness_factory=lambda _: _FailOnSecondImpl([[{"severity": "high", "body": "f1"}]]),
    )
    out1 = asyncio.run(eng1.run(only_task="TASK-1"))
    assert not out1.ok
    tasks.set_status("TASK-1", "ready")

    # Run 2 carries count=1, takes on_findings (count=2), then crashes during implement attempt 2
    crash_calls = 0

    class _CrashOnSecondImpl(_ScriptedHarness):
        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            nonlocal crash_calls
            if req.prompt.startswith("impl"):
                crash_calls += 1
                if crash_calls == 2:
                    raise KeyboardInterrupt
            return await super().run(req, on_event=on_event)

    eng2a = StepEngine(
        wf,
        runs_dir=runs_dir,
        tasks=tasks,
        workspace=ws,
        harness_factory=lambda _: _CrashOnSecondImpl([[{"severity": "high", "body": "f2"}]]),
    )
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(eng2a.run(only_task="TASK-1"))

    # Resume Run 2: replays edge (count=2) without duplicating EdgeTakenEvent, then escalates at max=2
    h2b = _ScriptedHarness([[{"severity": "high", "body": "f3"}]])
    eng2b = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h2b)
    out2 = asyncio.run(eng2b.run(only_task="TASK-1"))
    assert out2.resumed and not out2.ok
    assert "max=2 exhausted" in (out2.error or "")
    edges2 = [e for e in EventJournal(out2.events_path.parent).read_events() if isinstance(e, EdgeTakenEvent)]
    assert [e.count for e in edges2] == [2]


def test_report_summary_and_collector_name_run_beside_attempt_and_report_discarded_work(tmp_path: Path) -> None:
    import importlib.util

    from dopflow.journal import (
        NodeCompletedEvent,
        NodeStartedEvent,
        RunCompletedEvent,
        RunStartedEvent,
    )
    from dopflow.report import build_report, render_report, run_summary_note

    runs_dir = tmp_path / "runs"
    rid = "20261215-1600-abcd"
    j = EventJournal(runs_dir / rid)
    j.append(RunStartedEvent(run_id=rid, workflow="wf", entry="build", only_task="TASK-1"))
    j.append(
        WorkDiscardedEvent(
            task_id="TASK-1",
            discarded_run="20261215-1500-0000",
            commit="a" * 40,
            prior_edge_counts={"TASK-1::build/review:on_findings": 2},
        )
    )
    j.append(
        NodeStartedEvent(
            node_id="build/review",
            flow="build",
            step_id="review",
            module="review",
            node_type="agent",
            task_id="TASK-1",
            attempt=1,
            harness="claude",
            model="sonnet",
        )
    )
    j.append(
        NodeCompletedEvent(
            node_id="build/review",
            task_id="TASK-1",
            duration_ms=1000,
            outputs={"review.findings": [{"severity": "low", "body": "nit"}]},
        )
    )
    j.append(RunCompletedEvent(run_id=rid, ok=True, duration_ms=1000))

    rep = build_report(j)
    task = rep["tasks"][0]
    assert task["duration_ms"]["attempts"][0]["run_id"] == rid
    assert task["review_rounds"][0]["run_id"] == rid
    assert task["agents"][0]["run_id"] == rid
    assert len(task["work_discarded"]) == 1
    assert task["work_discarded"][0]["discarded_run"] == "20261215-1500-0000"

    text = render_report(rep)
    assert f"build/review attempt 1 (run {rid})" in text
    assert f"review.findings #1 build/review attempt 1 (run {rid})" in text

    note = run_summary_note(rep, "TASK-1")
    assert f"build/review attempt 1 (run {rid})" in note
    assert f"(build/review attempt 1, run {rid})" in note

    collect_path = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "evaluate-wave" / "scripts" / "collect.py"
    spec = importlib.util.spec_from_file_location("evaluate_wave_collect_test", collect_path)
    assert spec is not None and spec.loader is not None
    collect = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(collect)
    (runs_dir / rid / "logs").mkdir(parents=True, exist_ok=True)
    collected = collect.collect_run(runs_dir / rid, Path(__file__).resolve().parents[1], {})
    ctask = collected["tasks"][0]
    assert ctask["attempts"][0]["run_id"] == rid
    assert ctask["review_rounds"][0]["run_id"] == rid
    assert len(ctask["work_discarded"]) == 1
    assert collect.summary([collected], Path(__file__).resolve().parents[1])["work_discarded"] == 1


def test_missing_earlier_run_journal_warns_journals_and_starts_from_one(tmp_path: Path) -> None:
    tasks = FakeTaskProvider(
        [{"id": "TASK-1", "title": "Missing journal", "status": "ready", "runs": ["20261215-0900-gone"]}]
    )
    ws = FakeWorkspaceProvider(tmp_path / "ws")
    runs_dir = tmp_path / "runs"
    wf = _review_workflow(max_rounds=1)

    h = _ScriptedHarness([[{"severity": "high", "body": "f1"}], []])
    eng = StepEngine(wf, runs_dir=runs_dir, tasks=tasks, workspace=ws, harness_factory=lambda _: h)
    out = asyncio.run(eng.run(only_task="TASK-1"))
    assert out.ok, out.error

    events = EventJournal(out.events_path.parent).read_events()
    discarded = [e for e in events if isinstance(e, WorkDiscardedEvent)]
    assert len(discarded) == 1
    assert discarded[0].discarded_run == "20261215-0900-gone"
    assert discarded[0].commit is None
    assert discarded[0].reason == "journal_missing"
    assert any("20261215-0900-gone" in w for w in out.state.warnings)
    edges = [e for e in events if isinstance(e, EdgeTakenEvent)]
    assert [e.count for e in edges] == [1]
