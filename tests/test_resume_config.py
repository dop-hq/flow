"""Resume configuration management: module fingerprints on `node_started`, configuration diffing on
resume, `resume.on_change: warn | stop`, acceptance with actor, validation and `dop audit`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import test_wave as wave_tests
import yaml
from test_wave_resume import _interrupt
from typer.testing import CliRunner

from dopflow import __version__
from dopflow.cli import app
from dopflow.engine import (
    ExecResult,
    ResumeConfigChanged,
    ResumePlanItem,
    StepEngine,
    build_plan,
)
from dopflow.engine.resume_config import diff_run_config, module_fingerprint
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    ResumeChangesAcceptedEvent,
    ResumeConfigChangedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SourceFile,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import WorkflowSpec, load_policy, load_workflow
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _git_repo(path: Path, *, name: str = "Ada", email: str = "ada@example.com") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    _git(path, "config", "user.name", name)
    _git(path, "config", "user.email", email)
    return path


def _write_tasks(path: Path, *tasks: dict[str, Any]) -> Path:
    rows = [
        {"id": "T-1", "title": "Task 1", "status": "ready", **t}
        for t in (tasks or ({"id": "T-1"},))
    ]
    path.write_text(yaml.safe_dump({"tasks": rows}), encoding="utf-8")
    return path


def _fake_tasks(*tasks: dict[str, Any]) -> FakeTaskProvider:
    rows = [
        {"id": "T-1", "title": "Task 1", "status": "ready", **t}
        for t in (tasks or ({"id": "T-1"},))
    ]
    return FakeTaskProvider(rows)


def _write_yaml(path: Path, doc: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _policy_doc(wait_min: int = 20) -> dict[str, Any]:
    return {
        "accounts": {"acct": {"harness": "claude", "models": {"session": "sonnet"}}},
        "routes": {"task": ["acct"]},
        "policy": {"wait_for_reset_up_to_min": wait_min},
    }


def _workflow_doc(
    *,
    cmd: str = "echo ok",
    prompt: str = "prompts/impl.md",
    extra_steps: list[dict[str, Any]] | None = None,
    resume: dict[str, Any] | None = None,
    journal: dict[str, Any] | None = None,
    prompt_source: str = "workflow",
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": "cfg-demo",
        "tasks": {"provider": "yaml"},
        "modules": {
            "prep": {"type": "exec", "cmd": cmd},
            "impl": {
                "type": "agent",
                "requires": "llm(task)",
                "prompt": prompt,
                "prompt_source": prompt_source,
            },
        },
        "flows": {
            "build": [
                {"use": "prep"},
                {"use": "impl"},
                *(extra_steps or []),
            ]
        },
    }
    if resume is not None:
        doc["resume"] = resume
    if journal is not None:
        doc["journal"] = journal
    return doc


class _FakeHarness:
    name = "claude"
    capabilities: frozenset[str] = frozenset()

    def __init__(self, *, fail_on: int | None = None, interrupt: bool = False) -> None:
        self.calls: list[SessionRequest] = []
        self.fail_on = fail_on
        self.interrupt = interrupt

    async def run(self, request: SessionRequest, on_event: EventCallback | None = None) -> SessionResult:
        self.calls.append(request)
        if on_event is not None:
            on_event({"type": "session", "session_id": f"s-{len(self.calls)}"})
        if self.interrupt:
            raise RuntimeError("simulated crash")
        if self.fail_on == len(self.calls):
            return SessionResult(ok=False, session_id="s-fail", end_kind="error", error="boom")
        return SessionResult(ok=True, session_id=f"s-{len(self.calls)}", text="done")


async def _ok_exec(cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
    return ExecResult(0, stdout="ok\n")


def _engine(
    tmp_path: Path,
    wf_file: Path,
    *,
    policy_file: Path | None = None,
    harness: _FakeHarness | None = None,
    workflow_dir: Path | None = None,
    ws_dir: Path | None = None,
    on_resume_plan: Any = None,
    accept_changes: bool = False,
) -> StepEngine:
    wf = load_workflow(wf_file)
    router = PolicyRouter(load_policy(policy_file)) if policy_file is not None else None
    ws_root = ws_dir or (tmp_path / "ws")
    ws_root.mkdir(parents=True, exist_ok=True)
    h = harness or _FakeHarness()
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=router,
        tasks=_fake_tasks(),
        workspace=FakeWorkspaceProvider(ws_root, shared=True),
        workflow_dir=workflow_dir or wf_file.parent,
        workflow_path=wf_file,
        policy_path=policy_file,
        installed_harnesses=["claude"],
        harness_factory=lambda _name: h,
        exec_runner=_ok_exec,
        on_resume_plan=on_resume_plan,
        accept_changes=accept_changes,
        land=False,
    )


def _interrupt_after_prep(
    tmp_path: Path,
    wf_file: Path,
    *,
    policy_file: Path | None = None,
    workflow_dir: Path | None = None,
    ws_dir: Path | None = None,
) -> str:
    """Run until `prep` completes and `impl` crashes mid-session, leaving an interrupted run."""
    _write_tasks(tmp_path / "tasks.yaml")
    crashing = _FakeHarness(interrupt=True)
    eng = _engine(
        tmp_path, wf_file, policy_file=policy_file, harness=crashing, workflow_dir=workflow_dir, ws_dir=ws_dir
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(eng.run(only_task="T-1"))
    (run_dir,) = (tmp_path / "runs").iterdir()
    return run_dir.name


# ------------------------------------------------------------------ AC #1: node_started fingerprint


def test_node_started_journals_fingerprint_for_module_definition_and_prompt_content(tmp_path: Path) -> None:
    prompt_file = tmp_path / "prompts" / "impl.md"
    prompt_file.parent.mkdir(parents=True)
    prompt_file.write_text("Implement {{task.id}} v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc())
    _write_tasks(tmp_path / "tasks.yaml")

    def run_once(run_id: str) -> dict[str, str | None]:
        _write_tasks(tmp_path / "tasks.yaml")
        outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=run_id))
        assert outcome.ok, outcome.error
        return {
            ev.node_id: ev.fingerprint
            for ev in EventJournal(outcome.events_path.parent).read_events()
            if isinstance(ev, NodeStartedEvent)
        }

    first = run_once("20261214-1000-0001")
    second = run_once("20261214-1000-0002")
    assert first["build/prep"] is not None and len(first["build/prep"]) == 64
    assert first["build/impl"] is not None and len(first["build/impl"]) == 64
    assert first == second  # deterministic across runs

    # editing the prompt file changes only the agent node's fingerprint
    prompt_file.write_text("Implement {{task.id}} v2.", encoding="utf-8")
    after_prompt = run_once("20261214-1000-0003")
    assert after_prompt["build/prep"] == first["build/prep"]
    assert after_prompt["build/impl"] != first["build/impl"]

    # editing the exec module's cmd changes only the exec node's fingerprint
    _write_yaml(tmp_path / "workflow.yaml", _workflow_doc(cmd="echo changed"))
    after_cmd = run_once("20261214-1000-0004")
    assert after_cmd["build/prep"] != first["build/prep"]
    assert after_cmd["build/impl"] == after_prompt["build/impl"]


def test_node_started_fingerprint_reflects_lane_prompt_when_prompt_source_is_lane(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    (ws_dir / "prompts").mkdir(parents=True)
    (ws_dir / "prompts" / "impl.md").write_text("Lane prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc(prompt_source="lane"))

    def fp(run_id: str) -> str | None:
        _write_tasks(tmp_path / "tasks.yaml")
        outcome = asyncio.run(_engine(tmp_path, wf_file, ws_dir=ws_dir).run(only_task="T-1", run_id=run_id))
        assert outcome.ok
        return next(
            ev.fingerprint
            for ev in EventJournal(outcome.events_path.parent).read_events()
            if isinstance(ev, NodeStartedEvent) and ev.node_id == "build/impl"
        )

    fp1 = fp("20261214-1001-0001")
    (ws_dir / "prompts" / "impl.md").write_text("Lane prompt v2.", encoding="utf-8")
    fp2 = fp("20261214-1001-0002")
    assert fp1 is not None and fp2 is not None and fp1 != fp2


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory of mode 000")
@pytest.mark.parametrize("key", ["prompt", "resume_prompt"])
def test_a_lane_made_readable_again_is_no_configuration_change(tmp_path: Path, key: str) -> None:
    wf_dir, lane = tmp_path / "wf", tmp_path / "lane"
    for directory in (wf_dir, lane):
        directory.mkdir()
        for name in ("prompt.md", "follow.md"):
            (directory / name).write_text(f"{name} v1", encoding="utf-8")
    mod = {"type": "agent", "requires": "llm(task)", "prompt": "prompt.md", "prompt_source": "lane"}
    if key == "resume_prompt":
        mod["resume_prompt"] = "follow.md"
    wf = WorkflowSpec.model_validate({"name": "w", "modules": {"impl": mod}, "flows": {"build": [{"use": "impl"}]}})

    lane.chmod(0)
    try:
        fp = module_fingerprint(wf.modules["impl"], wf_dir, cwd=lane)
    finally:
        lane.chmod(0o755)
    events = [
        RunStartedEvent(run_id="r", workflow="w", entry="build"),
        NodeStartedEvent(
            node_id="build/impl", flow="build", step_id="impl", module="impl", node_type="agent", fingerprint=fp
        ),
    ]
    assert diff_run_config(events, wf, workflow_dir=wf_dir, runs_dir=tmp_path, cwd=lane) == []


# ------------------------------------------------------------------ AC #2: detect changes, journal event, resume plan


def test_unchanged_resume_journals_no_config_change_event(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "impl.md").write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc())
    pol_file = _write_yaml(tmp_path / "policy.yaml", _policy_doc())
    run_id = _interrupt_after_prep(tmp_path, wf_file, policy_file=pol_file)

    seen_plan: list[ResumePlanItem] = []
    outcome = asyncio.run(
        _engine(tmp_path, wf_file, policy_file=pol_file, on_resume_plan=seen_plan.extend).run(
            only_task="T-1", run_id=run_id
        )
    )
    assert outcome.ok and outcome.resumed
    events = EventJournal(outcome.events_path.parent).read_events()
    assert not any(isinstance(ev, ResumeConfigChangedEvent) for ev in events)
    assert all(item.action not in {"warn", "stop", "accept"} for item in seen_plan)


def test_resume_detects_workflow_policy_prompt_and_removed_node_in_one_event_and_resume_plan(
    tmp_path: Path,
) -> None:
    (tmp_path / "prompts").mkdir()
    prompt_file = tmp_path / "prompts" / "impl.md"
    prompt_file.write_text("Prompt v1.", encoding="utf-8")
    doc1 = _workflow_doc(
        extra_steps=[],
    )
    doc1["modules"]["obsolete"] = {"type": "exec", "cmd": "echo old"}
    doc1["flows"]["build"].insert(0, {"use": "obsolete"})
    wf_file = _write_yaml(tmp_path / "workflow.yaml", doc1)
    pol_file = _write_yaml(tmp_path / "policy.yaml", _policy_doc(wait_min=20))
    old_wf_sha = hashlib.sha256(wf_file.read_bytes()).hexdigest()
    old_pol_sha = hashlib.sha256(pol_file.read_bytes()).hexdigest()
    run_id = _interrupt_after_prep(tmp_path, wf_file, policy_file=pol_file)

    # Change workflow (remove `obsolete`), policy, and prompt file before resuming
    doc2 = _workflow_doc(cmd="echo prep-v2")
    _write_yaml(tmp_path / "workflow.yaml", doc2)
    _write_yaml(tmp_path / "policy.yaml", _policy_doc(wait_min=5))
    prompt_file.write_text("Prompt v2.", encoding="utf-8")
    new_wf_sha = hashlib.sha256(wf_file.read_bytes()).hexdigest()
    new_pol_sha = hashlib.sha256(pol_file.read_bytes()).hexdigest()

    # Check `build_plan` (dop plan) shows the changes before resuming
    plan = build_plan(
        load_workflow(wf_file),
        router=PolicyRouter(load_policy(pol_file)),
        task=_fake_tasks().get_task("T-1"),
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=True),
        runs_dir=tmp_path / "runs",
        workflow_dir=tmp_path,
    )
    assert plan.resume_run_id == run_id
    plan_items = {item.node_id: item for item in plan.resume_plan}
    assert "workflow" in plan_items and plan_items["workflow"].action == "warn"
    assert "policy" in plan_items
    assert "node:T-1::build/obsolete" in plan_items and "removed" in plan_items["node:T-1::build/obsolete"].reason
    assert "node:T-1::build/prep" in plan_items
    assert "node:T-1::build/impl" in plan_items

    # Now resume (default `warn` goes on)
    seen_plan: list[ResumePlanItem] = []
    outcome = asyncio.run(
        _engine(tmp_path, wf_file, policy_file=pol_file, on_resume_plan=seen_plan.extend).run(
            only_task="T-1", run_id=run_id
        )
    )
    assert outcome.ok and outcome.resumed, outcome.error

    events = EventJournal(outcome.events_path.parent).read_events()
    (changed,) = [ev for ev in events if isinstance(ev, ResumeConfigChangedEvent)]
    by_item = {c.item: (c.old, c.new) for c in changed.changes}
    assert by_item["workflow"] == (old_wf_sha, new_wf_sha)
    assert by_item["policy"] == (old_pol_sha, new_pol_sha)
    assert by_item["node:T-1::build/obsolete"][0] is not None and by_item["node:T-1::build/obsolete"][1] is None
    assert by_item["node:T-1::build/prep"][0] != by_item["node:T-1::build/prep"][1]
    assert by_item["node:T-1::build/impl"][0] != by_item["node:T-1::build/impl"][1]
    assert {item.node_id for item in seen_plan} >= set(by_item)


def test_resume_detects_prompt_change_alone_without_workflow_change(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    prompt_file = tmp_path / "prompts" / "impl.md"
    prompt_file.write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc())
    run_id = _interrupt_after_prep(tmp_path, wf_file)

    prompt_file.write_text("Prompt v2.", encoding="utf-8")
    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=run_id))
    assert outcome.ok and outcome.resumed
    (changed,) = [
        ev for ev in EventJournal(outcome.events_path.parent).read_events() if isinstance(ev, ResumeConfigChangedEvent)
    ]
    assert [c.item for c in changed.changes] == ["node:T-1::build/impl"]
    assert changed.changes[0].old is not None and changed.changes[0].new is not None
    assert changed.changes[0].old != changed.changes[0].new


def test_resume_detects_dopflow_version_and_commit_changes(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "impl.md").write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc())
    run_id = _interrupt_after_prep(tmp_path, wf_file)

    # Rewrite first run_started to have an older dopflow version and commit
    events_path = tmp_path / "runs" / run_id / "events.jsonl"
    lines = events_path.read_text(encoding="utf-8").splitlines()
    old_commit = "0" * 40
    rewritten: list[str] = []
    updated = False
    for ln in lines:
        ev = json.loads(ln)
        if not updated and ev.get("event") == "run_started":
            ev["dopflow_version"] = "0.0.1-old"
            ev["dopflow_commit"] = old_commit
            updated = True
        rewritten.append(json.dumps(ev))
    assert updated
    events_path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")

    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=run_id))
    assert outcome.ok and outcome.resumed
    (changed,) = [
        ev for ev in EventJournal(outcome.events_path.parent).read_events() if isinstance(ev, ResumeConfigChangedEvent)
    ]
    by_item = {c.item: (c.old, c.new) for c in changed.changes}
    assert by_item["dopflow_version"] == ("0.0.1-old", __version__)
    assert "dopflow_commit" in by_item and by_item["dopflow_commit"][0] == old_commit
    assert by_item["dopflow_commit"][1] != old_commit


# ------------------------------------------------------------------ AC #3: warn vs stop and acceptance with actor


def test_stop_ends_before_first_node_and_names_changes_and_accept_command(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    prompt_file = tmp_path / "prompts" / "impl.md"
    prompt_file.write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc(resume={"on_change": "stop"}))
    run_id = _interrupt_after_prep(tmp_path, wf_file)
    events_before = EventJournal(tmp_path / "runs" / run_id).read_events()

    prompt_file.write_text("Prompt v2.", encoding="utf-8")
    harness = _FakeHarness()
    eng = _engine(tmp_path, wf_file, harness=harness)
    with pytest.raises(ResumeConfigChanged) as exc_info:
        asyncio.run(eng.run(only_task="T-1", run_id=run_id))

    msg = str(exc_info.value)
    assert "node:T-1::build/impl" in msg
    assert "--accept-changes" in msg
    assert harness.calls == []
    # Nothing appended to journal when stopped
    assert EventJournal(tmp_path / "runs" / run_id).read_events() == events_before

    # Accepting via accept_changes=True journals change + acceptance and goes on
    outcome = asyncio.run(_engine(tmp_path, wf_file, harness=harness, accept_changes=True).run(
        only_task="T-1", run_id=run_id
    ))
    assert outcome.ok and outcome.resumed, outcome.error
    assert len(harness.calls) == 1
    events = EventJournal(tmp_path / "runs" / run_id).read_events()
    (changed,) = [ev for ev in events if isinstance(ev, ResumeConfigChangedEvent)]
    (accepted,) = [ev for ev in events if isinstance(ev, ResumeChangesAcceptedEvent)]
    assert accepted.changes == changed.changes
    assert accepted.actor is None


def test_accepted_resume_journals_actor_when_workflow_records_actors(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo", name="Grace", email="grace@example.com")
    (repo / "prompts").mkdir()
    prompt_file = repo / "prompts" / "impl.md"
    prompt_file.write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(
        repo / "workflow.yaml",
        _workflow_doc(resume={"on_change": "stop"}, journal={"actor": True}),
    )
    run_id = _interrupt_after_prep(tmp_path, wf_file, workflow_dir=repo)

    prompt_file.write_text("Prompt v2.", encoding="utf-8")
    # CLI run without --accept-changes stops and prints the command
    res_stop = runner.invoke(
        app,
        [
            "run", str(wf_file), "--only", "T-1", "--run-id", run_id,
            "--tasks", str(tmp_path / "tasks.yaml"),
            "--repo", str(repo), "--runs-dir", str(tmp_path / "runs"), "--no-land",
        ],
    )
    assert res_stop.exit_code == 1
    assert "--accept-changes" in res_stop.output and "node:T-1::build/impl" in res_stop.output

    # Accept with actor recorded
    outcome = asyncio.run(
        _engine(tmp_path, wf_file, workflow_dir=repo, accept_changes=True).run(only_task="T-1", run_id=run_id)
    )
    assert outcome.ok and outcome.resumed, outcome.error
    (accepted,) = [
        ev for ev in EventJournal(tmp_path / "runs" / run_id).read_events() if isinstance(ev, ResumeChangesAcceptedEvent)
    ]
    assert accepted.actor is not None
    assert accepted.actor.model_dump() == {"name": "Grace", "email": "grace@example.com"}


def test_second_resume_after_acceptance_goes_on_unless_config_changes_again(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    prompt_file = tmp_path / "prompts" / "impl.md"
    prompt_file.write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc(resume={"on_change": "stop"}))
    run_id = _interrupt_after_prep(tmp_path, wf_file)

    # First change: accept, but crash again during impl
    prompt_file.write_text("Prompt v2.", encoding="utf-8")
    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(
            _engine(tmp_path, wf_file, harness=_FakeHarness(interrupt=True), accept_changes=True).run(
                only_task="T-1", run_id=run_id
            )
        )

    # Second change without --accept-changes must stop again
    prompt_file.write_text("Prompt v3.", encoding="utf-8")
    with pytest.raises(ResumeConfigChanged):
        asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=run_id))

    # Reverting back to the already-accepted v2 goes on without needing --accept-changes again
    prompt_file.write_text("Prompt v2.", encoding="utf-8")
    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=run_id))
    assert outcome.ok and outcome.resumed


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_resume_stops_on_change_and_continues_when_accepted(tmp_path: Path) -> None:
    tasks = wave_tests._tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    data = wave_tests._data(resume={"on_change": "stop"})
    wf_file = _write_yaml(tmp_path / "wave.yaml", data)

    class FailFinish(wave_tests.Execs):
        repaired = False

        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("finish") and not self.repaired:
                self.calls.append((cmd, cwd))
                return ExecResult(1, stderr="finish failed")
            return await super().__call__(cmd, cwd, env, **kw)

    execs = FailFinish()
    eng1 = wave_tests._engine(load_workflow(wf_file), tmp_path, tasks, wave_tests.FakeHarness(), execs)
    eng1.workflow_path = wf_file
    eng1.workflow_source = wf_file.read_bytes()
    out1 = asyncio.run(eng1.run_wave())
    assert not out1.ok

    # Edit workflow before resuming the failed wave
    data2 = wave_tests._data(resume={"on_change": "stop"})
    data2["modules"]["finish"]["cmd"] = "finish-v2 {{wave.id}}"
    _write_yaml(wf_file, data2)
    execs.repaired = True

    eng2 = wave_tests._engine(load_workflow(wf_file), tmp_path, tasks, wave_tests.FakeHarness(), execs)
    eng2.workflow_path = wf_file
    eng2.workflow_source = wf_file.read_bytes()
    with pytest.raises(ResumeConfigChanged, match="--accept-changes"):
        asyncio.run(eng2.run_wave(resume=True))

    eng3 = wave_tests._engine(load_workflow(wf_file), tmp_path, tasks, wave_tests.FakeHarness(), execs)
    eng3.workflow_path = wf_file
    eng3.workflow_source = wf_file.read_bytes()
    eng3.accept_changes = True
    out3 = asyncio.run(eng3.run_wave(resume=True))
    assert out3.ok and out3.run_id == out1.run_id
    events = EventJournal(out3.events_path.parent).read_events()
    assert any(isinstance(ev, ResumeConfigChangedEvent) for ev in events)
    assert any(isinstance(ev, ResumeChangesAcceptedEvent) for ev in events)


# ------------------------------------------------------------------ AC #4: dop validate and dop audit


@pytest.mark.parametrize("value", ["warn", "stop"])
def test_validate_accepts_valid_resume_on_change(tmp_path: Path, value: str) -> None:
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc(resume={"on_change": value}))
    res = runner.invoke(app, ["validate", str(wf_file)])
    assert res.exit_code == 0, res.output


@pytest.mark.parametrize("bad_resume", [{"on_change": "ignore"}, {"on_change": "fail"}, {"unknown": "warn"}])
def test_validate_rejects_invalid_resume_config(tmp_path: Path, bad_resume: dict[str, Any]) -> None:
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc(resume=bad_resume))
    res = runner.invoke(app, ["validate", str(wf_file)])
    assert res.exit_code == 1, res.output


def test_audit_lists_every_change_event_and_acceptance_of_a_run(tmp_path: Path) -> None:
    run_id = "20261214-1200-abcd"
    repo = _git_repo(tmp_path / "repo")
    (repo / "f.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "Add f", "--trailer", f"Dopflow: T-1 | {run_id}")

    runs_dir = tmp_path / "runs"
    j = EventJournal(runs_dir / run_id)
    old_wf = "a" * 64
    new_wf = "b" * 64
    j.append(
        RunStartedEvent(
            run_id=run_id,
            workflow="wf",
            entry="build",
            only_task="T-1",
            workflow_file=SourceFile(path="workflow.yaml", sha256=old_wf, copy_path="artifacts/wf-a.yaml"),
        )
    )
    j.append(
        RunStartedEvent(
            run_id=run_id,
            workflow="wf",
            entry="build",
            only_task="T-1",
            resumed=True,
            workflow_file=SourceFile(path="workflow.yaml", sha256=new_wf, copy_path="artifacts/wf-b.yaml"),
        )
    )
    from dopflow.actor import Actor
    from dopflow.journal import ConfigChange

    changes = [ConfigChange(item="workflow", old=old_wf, new=new_wf)]
    j.append(ResumeConfigChangedEvent(run_id=run_id, changes=changes))
    j.append(
        ResumeChangesAcceptedEvent(
            run_id=run_id,
            changes=changes,
            actor=Actor(name="Ada", email="ada@example.com"),
        )
    )
    j.append(
        NodeStartedEvent(
            node_id="build/commit", flow="build", step_id="commit", module="commit", node_type="exec", task_id="T-1"
        )
    )
    j.append(NodeCompletedEvent(node_id="build/commit", task_id="T-1", duration_ms=10))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=50))

    res_json = runner.invoke(app, ["audit", "HEAD", "--repo", str(repo), "--runs-dir", str(runs_dir), "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    event_types = [ev["event"] for ev in data["events"]]
    assert "resume_config_changed" in event_types
    assert "resume_changes_accepted" in event_types
    accepted_ev = next(ev for ev in data["events"] if ev["event"] == "resume_changes_accepted")
    assert accepted_ev["actor"] == {"name": "Ada", "email": "ada@example.com"}
    assert accepted_ev["changes"] == [{"item": "workflow", "old": old_wf, "new": new_wf}]

    res_text = runner.invoke(app, ["audit", "HEAD", "--repo", str(repo), "--runs-dir", str(runs_dir)])
    assert res_text.exit_code == 0, res_text.output
    assert "resume_config_changed" in res_text.output
    assert "resume_changes_accepted" in res_text.output
    assert old_wf[:12] in res_text.output and new_wf[:12] in res_text.output
    assert "Ada" in res_text.output


def test_resume_detects_policy_added_and_policy_removed(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "impl.md").write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc())
    pol_file = _write_yaml(tmp_path / "policy.yaml", _policy_doc())
    pol_sha = hashlib.sha256(pol_file.read_bytes()).hexdigest()

    # Started without policy, resumed with policy
    run1 = _interrupt_after_prep(tmp_path, wf_file, policy_file=None)
    out1 = asyncio.run(_engine(tmp_path, wf_file, policy_file=pol_file).run(only_task="T-1", run_id=run1))
    assert out1.ok
    (ch1,) = [
        ev for ev in EventJournal(out1.events_path.parent).read_events() if isinstance(ev, ResumeConfigChangedEvent)
    ]
    assert [(c.item, c.old, c.new) for c in ch1.changes] == [("policy", None, pol_sha)]

    # Started with policy, resumed without policy
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "prompts").mkdir()
    (sub / "prompts" / "impl.md").write_text("Prompt v1.", encoding="utf-8")
    wf2 = _write_yaml(sub / "workflow.yaml", _workflow_doc())
    pol2 = _write_yaml(sub / "policy.yaml", _policy_doc())
    pol2_sha = hashlib.sha256(pol2.read_bytes()).hexdigest()
    run2 = _interrupt_after_prep(sub, wf2, policy_file=pol2)
    out2 = asyncio.run(_engine(sub, wf2, policy_file=None).run(only_task="T-1", run_id=run2))
    assert out2.ok
    (ch2,) = [
        ev for ev in EventJournal(out2.events_path.parent).read_events() if isinstance(ev, ResumeConfigChangedEvent)
    ]
    assert [(c.item, c.old, c.new) for c in ch2.changes] == [("policy", pol2_sha, None)]


def test_cli_plan_and_accept_changes_end_to_end(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo", name="Linus", email="linus@example.com")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "Initial commit")
    wf_doc: dict[str, Any] = {
        "name": "cli-cfg",
        "tasks": {"provider": "yaml"},
        "resume": {"on_change": "stop"},
        "journal": {"actor": True},
        "modules": {
            "step1": {"type": "exec", "cmd": "echo one"},
            "step2": {"type": "exec", "cmd": "echo two"},
        },
        "flows": {"build": [{"use": "step1"}, {"use": "step2"}]},
    }
    wf_file = _write_yaml(repo / "workflow.yaml", wf_doc)
    tasks_file = _write_tasks(tmp_path / "tasks.yaml")
    runs_dir = tmp_path / "runs"

    # Seed an interrupted run where step1 completed and step2 has not run yet
    wf_sha1 = hashlib.sha256(wf_file.read_bytes()).hexdigest()
    run_id = "20261214-1400-1111"
    j = EventJournal(runs_dir / run_id)
    from dopflow.engine import module_fingerprint

    loaded1 = load_workflow(wf_file)
    j.append(
        RunStartedEvent(
            run_id=run_id,
            workflow="cli-cfg",
            entry="build",
            only_task="T-1",
            workflow_file=SourceFile(path=str(wf_file.resolve()), sha256=wf_sha1, copy_path="artifacts/wf.yaml"),
            dopflow_version=__version__,
        )
    )
    j.append(
        NodeStartedEvent(
            node_id="build/step1",
            flow="build",
            step_id="step1",
            module="step1",
            node_type="exec",
            task_id="T-1",
            attempt=1,
            fingerprint=module_fingerprint(loaded1.modules["step1"], repo),
        )
    )
    j.append(NodeCompletedEvent(node_id="build/step1", task_id="T-1", duration_ms=5))

    # Edit step1's cmd before resuming
    wf_doc["modules"]["step1"]["cmd"] = "echo one-edited"
    _write_yaml(wf_file, wf_doc)

    # `dop plan` shows the configuration changes in the resume plan
    plan_res = runner.invoke(
        app,
        [
            "plan", str(wf_file), "--only", "T-1", "--harness", "claude",
            "--tasks", str(tasks_file), "--repo", str(repo), "--runs-dir", str(runs_dir),
        ],
    )
    assert plan_res.exit_code == 0, plan_res.output
    assert "Resume Plan" in plan_res.output
    assert "workflow" in plan_res.output and "stop" in plan_res.output

    # `dop run --only T-1` without `--accept-changes` stops before running step2
    stop_res = runner.invoke(
        app,
        [
            "run", str(wf_file), "--only", "T-1", "--harness", "claude",
            "--tasks", str(tasks_file), "--repo", str(repo), "--runs-dir", str(runs_dir), "--no-land",
        ],
    )
    assert stop_res.exit_code == 1
    assert "--accept-changes" in stop_res.output
    assert "workflow" in stop_res.output

    # `dop run --only T-1 --accept-changes` journals acceptance with actor and completes
    ok_res = runner.invoke(
        app,
        [
            "run", str(wf_file), "--only", "T-1", "--harness", "claude", "--accept-changes",
            "--tasks", str(tasks_file), "--repo", str(repo), "--runs-dir", str(runs_dir), "--no-land",
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output
    events = j.read_events()
    assert any(isinstance(ev, ResumeConfigChangedEvent) for ev in events)
    (accepted,) = [ev for ev in events if isinstance(ev, ResumeChangesAcceptedEvent)]
    assert accepted.actor is not None and accepted.actor.name == "Linus"
    assert j.reconstruct().status == "completed"


@pytest.mark.usefixtures("pool_order")
def test_wave_resume_stops_before_first_node_when_interrupted_unit_prompt_changed_under_stop(
    tmp_path: Path,
) -> None:
    repo = _git_repo(tmp_path / "repo", name="Ada", email="ada@example.com")
    (repo / "prompts").mkdir()
    unit_prompt = repo / "prompts" / "unit.md"
    unit_prompt.write_text("Implement {{task.id}} v1.", encoding="utf-8")

    data = wave_tests._data(resume={"on_change": "stop"}, journal={"actor": True})
    data["modules"]["impl"]["prompt"] = "prompts/unit.md"
    data["flows"]["build"][1]["concurrency"] = 3
    wf_file = _write_yaml(repo / "wave.yaml", data)
    tasks_file = wave_tests._tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1"},
        {"id": "T-2"},
        {"id": "T-3", "dependencies": ["T-2"]},
    )

    class HangingT2(wave_tests.FakeHarness):
        async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
            if req.env["DOP_TASK_ID"] == "T-2":
                self.calls.append(req)
                if on_event is not None:
                    on_event({"type": "session", "session_id": "s-T-2"})
                await asyncio.sleep(3600)
            return await super().run(req, on_event=on_event)

    def make_engine(harness: wave_tests.FakeHarness, execs: wave_tests.Execs, *, accept: bool = False) -> StepEngine:
        eng = wave_tests._engine(load_workflow(wf_file), tmp_path, tasks_file, harness, execs)
        eng.workflow_dir = repo
        eng.workflow_path = wf_file
        eng.workflow_source = wf_file.read_bytes()
        eng.accept_changes = accept
        return eng

    _interrupt(make_engine(HangingT2(), wave_tests.Execs()), hung="T-2", ended=("T-1",))

    from dopflow.engine import interrupted_waves
    from dopflow.journal import UnitRunEndedEvent, UnitRunStartedEvent

    (wave_journal,) = interrupted_waves(tmp_path / "runs")
    wave_events_before = wave_journal.read_events()
    t2_run_id = next(
        ev.run_id for ev in wave_events_before if isinstance(ev, UnitRunStartedEvent) and ev.unit == "T-2"
    )
    assert t2_run_id is not None
    t2_journal = EventJournal(tmp_path / "runs" / t2_run_id)
    t2_events_before = t2_journal.read_events()

    # Edit only the unit prompt file; wave.yaml itself is untouched
    unit_prompt.write_text("Implement {{task.id}} v2.", encoding="utf-8")

    # Resuming without --accept-changes must stop before any step or sibling unit runs
    probe_harness, probe_execs = wave_tests.FakeHarness(), wave_tests.Execs()
    seen_plan: list[ResumePlanItem] = []
    eng_stop = make_engine(probe_harness, probe_execs, accept=False)
    eng_stop.on_resume_plan = seen_plan.extend
    with pytest.raises(ResumeConfigChanged) as exc_info:
        asyncio.run(eng_stop.run_wave(resume=True))

    msg = str(exc_info.value)
    assert "node:T-2::unit/impl" in msg
    assert f"dop resume {wf_file} --accept-changes" in msg
    assert "--only" not in msg
    assert probe_harness.calls == [] and probe_execs.calls == []
    assert wave_journal.read_events() == wave_events_before
    assert t2_journal.read_events() == t2_events_before
    assert not any(isinstance(ev, UnitRunEndedEvent) and ev.unit == "T-2" for ev in wave_journal.read_events())
    assert any(item.node_id == "node:T-2::unit/impl" and item.action == "stop" for item in seen_plan)

    # Resuming with --accept-changes continues T-2, runs T-3, and lands the wave
    go_harness, go_execs = wave_tests.FakeHarness(), wave_tests.Execs()
    out = asyncio.run(make_engine(go_harness, go_execs, accept=True).run_wave(resume=True))
    assert out.ok and out.landed and out.run_id == wave_journal.run_id, out.error
    assert sorted(go_harness.tasks()) == ["T-2", "T-3"]
    t2_events = t2_journal.read_events()
    assert any(isinstance(ev, ResumeConfigChangedEvent) for ev in t2_events)
    (accepted,) = [ev for ev in t2_events if isinstance(ev, ResumeChangesAcceptedEvent)]
    assert accepted.actor is not None and accepted.actor.name == "Ada"


def test_unchanged_resume_with_router_policy_and_no_policy_path_reports_no_change(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "impl.md").write_text("Prompt v1.", encoding="utf-8")
    wf_file = _write_yaml(tmp_path / "workflow.yaml", _workflow_doc(resume={"on_change": "stop"}))
    pol_file = _write_yaml(tmp_path / "policy.yaml", _policy_doc())
    _write_tasks(tmp_path / "tasks.yaml")

    def build_engine(harness: _FakeHarness) -> StepEngine:
        return StepEngine(
            load_workflow(wf_file),
            runs_dir=tmp_path / "runs",
            router=PolicyRouter(load_policy(pol_file)),
            tasks=_fake_tasks(),
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=True),
            workflow_dir=tmp_path,
            workflow_path=wf_file,
            policy_path=None,  # loaded into router, but not passed as policy_path
            installed_harnesses=["claude"],
            harness_factory=lambda _name: harness,
            exec_runner=_ok_exec,
            land=False,
        )

    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(build_engine(_FakeHarness(interrupt=True)).run(only_task="T-1"))
    (run_dir,) = (tmp_path / "runs").iterdir()

    outcome = asyncio.run(build_engine(_FakeHarness()).run(only_task="T-1", run_id=run_dir.name))
    assert outcome.ok and outcome.resumed, outcome.error
    assert not any(
        isinstance(ev, ResumeConfigChangedEvent) for ev in EventJournal(run_dir).read_events()
    )

