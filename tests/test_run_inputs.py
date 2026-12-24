"""What a run started from: `run_started` journals the task as read, the workflow and policy the engine parsed,
the commit of the running dopflow,
the dopflow version and the base commit; `node_started` journals the enforcement a node ran under."""

from __future__ import annotations

import asyncio
import hashlib
import io
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow import __version__
from dopflow import engine as engine_module
from dopflow.cli import app
from dopflow.engine import StepEngine, code_checkout
from dopflow.engine.run_files import _keep_source
from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    PolicyChangedEvent,
    RunStartedEvent,
    WorkflowChangedEvent,
)
from dopflow.protocols import RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.scheduler import render_status
from dopflow.schema import WorkflowSpec, load_policy, load_workflow
from dopflow.testing import FakeStatusRule, FakeTaskProvider, FakeWorkspaceProvider
from dopflow_backlog_md.provider import BacklogMdProvider

TASK = {
    "id": "T-1",
    "title": "Journal the inputs",
    "description": "Say what the run was given.",
    "status": "ready",
    "criteria": ["run_started carries the task"],
    "dod": ["tests pass"],
    "meta": {"notes": ["clarified: notes count too"]},
}


def _workflow_doc(cmd: str = "true") -> dict[str, Any]:
    return {
        "name": "inputs-demo",
        "tasks": {"provider": "yaml"},
        "modules": {"check": {"type": "exec", "cmd": cmd}},
        "flows": {"build": [{"use": "check"}]},
    }


def _write_tasks(path: Path, **override: Any) -> None:
    path.write_text(yaml.safe_dump({"tasks": [{**TASK, **override}]}), encoding="utf-8")


def _starts(run_dir: Path) -> list[RunStartedEvent]:
    return [ev for ev in EventJournal(run_dir).read_events() if isinstance(ev, RunStartedEvent)]


def _fake_tasks(path: Path) -> FakeTaskProvider:
    items = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("tasks", []) if path.exists() else []
    return FakeTaskProvider(items)


def _engine(tmp_path: Path, wf_file: Path, *, policy_file: Path | None = None, **kw: Any) -> StepEngine:
    wf = WorkflowSpec.model_validate(yaml.safe_load(wf_file.read_text(encoding="utf-8")))
    ws_root = tmp_path / "ws"
    ws_root.mkdir(exist_ok=True)
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_fake_tasks(tmp_path / "tasks.yaml"),
        workspace=FakeWorkspaceProvider(ws_root, shared=True),
        workflow_path=wf_file,
        policy_path=policy_file,
        **kw,
    )


# ------------------------------------------------------------------ AC #1: task, version, base commit


def test_run_started_and_every_resume_journal_the_task_as_read(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    _write_tasks(tmp_path / "tasks.yaml")
    run_id = "20261210T000000Z-aaaaaaaa"
    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=run_id))
    assert outcome.ok, outcome.error

    (first,) = _starts(outcome.events_path.parent)
    assert first.task is not None
    assert first.task.model_dump() == {
        "id": "T-1",
        "title": "Journal the inputs",
        "description": "Say what the run was given.",
        "criteria": ["run_started carries the task"],
        "definition_of_done": ["tests pass"],
        "notes": ["clarified: notes count too", f"dopflow run {run_id} started"],
        "meta": {"notes": ["clarified: notes count too", f"dopflow run {run_id} started"], "owner": "lane-T-1"},
    }
    assert first.dopflow_version == __version__
    assert first.base_commit is None  # the directory provider has no commit; a ref name is never journaled
    assert '"base_commit"' not in outcome.events_path.read_text(encoding="utf-8").splitlines()[0]

    # an interrupted run resumes: the resume journals the task as it reads it now
    journal = EventJournal(tmp_path / "runs" / "20261210T000001Z-bbbbbbbb")
    journal.append(RunStartedEvent(run_id=journal.run_id, workflow="inputs-demo", entry="build", only_task="T-1"))
    _write_tasks(tmp_path / "tasks.yaml", status="in_progress", dod=[], meta={"notes": ["a later clarification"]})
    resumed = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=journal.run_id))
    assert resumed.ok and resumed.resumed, resumed.error
    started = _starts(journal.run_dir)
    assert len(started) == 2 and started[1].resumed
    assert started[1].task is not None and started[1].task.notes == ["a later clarification"]
    assert started[1].task.definition_of_done == []
    assert started[1].dopflow_version == __version__


def test_run_started_journals_the_commit_the_lane_was_cut_from(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    _write_tasks(tmp_path / "tasks.yaml")
    engine = _engine(tmp_path, wf_file, land=False)
    engine.base_ref = "main"
    engine.workspace = FakeWorkspaceProvider(tmp_path / "ws", shared=False, commits=True)
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    (started,) = _starts(outcome.events_path.parent)
    assert started.base_commit == "fake-sha-main" and started.base_name == "main"


def test_run_started_journals_the_meta_of_a_backlog_md_task_with_its_references(tmp_path: Path) -> None:
    tasks_dir = tmp_path / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "task-1 - T.md").write_text(
        "---\nid: TASK-1\ntitle: T\nstatus: Ready\nreferences:\n  - REQ-7\n  - docs/spec.md\n---\n",
        encoding="utf-8",
    )
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    engine = _engine(tmp_path, wf_file)
    engine.tasks = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=lambda args, cwd: "")
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    (started,) = _starts(outcome.events_path.parent)
    assert started.task is not None
    assert started.task.meta["references"] == ["REQ-7", "docs/spec.md"]
    assert started.task.meta["status_raw"] == "In Progress"  # as read after the start transition
    assert started.task.meta["milestone"] is None  # a null inside meta is journaled


# ------------------------------------------------------------------ AC #2: workflow and policy files


def _dop_run(tmp_path: Path, wf_file: Path, pol_file: Path, runs: Path) -> RunStartedEvent:
    res = CliRunner().invoke(
        app,
        [
            "run", str(wf_file), "--only", "T-1", "--tasks", str(tmp_path / "tasks.yaml"),
            "--repo", str(tmp_path), "--runs-dir", str(runs), "--policy", str(pol_file), "--no-land",
        ],
    )
    assert res.exit_code == 0, res.output
    (run_dir,) = runs.iterdir()
    (started,) = _starts(run_dir)
    for src in (started.workflow_file, started.policy_file):
        assert src is not None
        copy = run_dir / src.copy_path
        assert src.copy_path.startswith("artifacts/")
        assert hashlib.sha256(copy.read_bytes()).hexdigest() == src.sha256
        assert copy.read_bytes() == Path(src.path).read_bytes()
    return started


def test_dop_run_copies_and_hashes_the_workflow_and_policy_files(tmp_path: Path) -> None:
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump({"accounts": {"main": {"harness": "claude"}}}), "utf-8")
    variants = []
    for n, cmd in enumerate(("true", "echo variant-b")):
        wf_file = tmp_path / f"wf-{n}" / "workflow.yaml"
        wf_file.parent.mkdir()
        wf_file.write_text(yaml.safe_dump(_workflow_doc(cmd)), encoding="utf-8")
        _write_tasks(tmp_path / "tasks.yaml")
        variants.append(_dop_run(tmp_path, wf_file, pol_file, tmp_path / f"runs-{n}"))

    a, b = variants
    assert a.workflow == b.workflow == "inputs-demo"
    assert a.workflow_file is not None and b.workflow_file is not None
    assert a.workflow_file.path == str((tmp_path / "wf-0" / "workflow.yaml").resolve())
    assert a.workflow_file.sha256 != b.workflow_file.sha256
    assert a.workflow_file.copy_path != b.workflow_file.copy_path
    assert a.policy_file is not None and a.policy_file.path == str(pol_file.resolve())
    assert a.policy_file == b.policy_file


def test_a_resume_from_an_edited_workflow_keeps_both_versions(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    _write_tasks(tmp_path / "tasks.yaml")
    journal = EventJournal(tmp_path / "runs" / "20261210T000002Z-cccccccc")
    original = wf_file.read_bytes()
    first = _keep_source(journal.run_dir, "workflow", wf_file)
    journal.append(
        RunStartedEvent(
            run_id=journal.run_id, workflow="inputs-demo", entry="build", only_task="T-1", workflow_file=first
        )
    )
    wf_file.write_text(yaml.safe_dump(_workflow_doc("echo edited")), encoding="utf-8")
    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1", run_id=journal.run_id))
    assert outcome.ok and outcome.resumed, outcome.error

    before, after = (ev.workflow_file for ev in _starts(journal.run_dir))
    assert before is not None and after is not None and before.sha256 != after.sha256
    assert (journal.run_dir / before.copy_path).read_bytes() == original
    assert (journal.run_dir / after.copy_path).read_bytes() == wf_file.read_bytes()
    assert _starts(journal.run_dir)[1].policy_file is None


# ------------------------------------------------------------------ the workflow the engine parsed


def _git_repo(path: Path) -> list[str]:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(path)]
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return git


def test_run_started_journals_the_parsed_workflow_and_warns_when_the_file_changed(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc("true")), encoding="utf-8")
    parsed = wf_file.read_bytes()
    _write_tasks(tmp_path / "tasks.yaml")
    engine = StepEngine(
        load_workflow(wf_file),
        runs_dir=tmp_path / "runs",
        tasks=_fake_tasks(tmp_path / "tasks.yaml"),
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=True),
        workflow_path=wf_file,
    )
    # the file changes while the scheduler runs; the next run still runs what the engine parsed
    wf_file.write_text(yaml.safe_dump(_workflow_doc("false")), encoding="utf-8")
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error  # `true` ran, not the edited `false`

    run_dir = outcome.events_path.parent
    (started,) = _starts(run_dir)
    src = started.workflow_file
    assert src is not None and src.path == str(wf_file.resolve())
    assert src.sha256 == hashlib.sha256(parsed).hexdigest()
    assert (run_dir / src.copy_path).read_bytes() == parsed

    events = EventJournal(run_dir).read_events()
    (changed,) = [ev for ev in events if isinstance(ev, WorkflowChangedEvent)]
    assert changed.parsed_sha256 == src.sha256
    assert changed.file_sha256 == hashlib.sha256(wf_file.read_bytes()).hexdigest()
    assert events.index(changed) == events.index(started) + 1

    res = CliRunner().invoke(app, ["status", "--runs-dir", str(tmp_path / "runs")])
    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "Warning:" in out and "restart the scheduler" in out and src.sha256[:12] in out

    # while a scheduler runs, its lane block shows the warning
    from rich.console import Console

    state = {
        "pid": 0,
        "workflow": "inputs-demo",
        "units": {"T-1": {"status": "running", "run_id": started.run_id, "lane": "lane-T-1"}},
    }
    console = Console(width=400, record=True, file=io.StringIO())
    console.print(render_status(tmp_path / "runs", state))
    text = console.export_text()
    assert "warning: workflow file" in text and "restart the scheduler" in text


def test_an_unchanged_workflow_file_journals_no_warning(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    _write_tasks(tmp_path / "tasks.yaml")
    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1"))
    assert outcome.ok, outcome.error
    events = EventJournal(outcome.events_path.parent).read_events()
    assert not any(isinstance(ev, WorkflowChangedEvent) for ev in events)
    assert "Warning:" not in CliRunner().invoke(app, ["status", "--runs-dir", str(tmp_path / "runs")]).output


def _policy_doc(wait_min: int) -> dict[str, Any]:
    return {
        "accounts": {"acct": {"harness": "claude", "models": {"session": "opus"}}},
        "routes": {"task": ["acct"]},
        "policy": {"wait_for_reset_up_to_min": wait_min},
    }


def test_run_started_journals_the_parsed_policy_and_warns_when_the_file_changed(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump(_policy_doc(20)), encoding="utf-8")
    parsed = pol_file.read_bytes()
    _write_tasks(tmp_path / "tasks.yaml")
    engine = _engine(tmp_path, wf_file, policy_file=pol_file, router=PolicyRouter(load_policy(pol_file)))
    # the policy changes while the scheduler runs; the next run still runs what the scheduler parsed
    pol_file.write_text(yaml.safe_dump(_policy_doc(5)), encoding="utf-8")
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error

    run_dir = outcome.events_path.parent
    (started,) = _starts(run_dir)
    src = started.policy_file
    assert src is not None and src.path == str(pol_file.resolve())
    assert src.sha256 == hashlib.sha256(parsed).hexdigest()
    assert (run_dir / src.copy_path).read_bytes() == parsed

    events = EventJournal(run_dir).read_events()
    (changed,) = [ev for ev in events if isinstance(ev, PolicyChangedEvent)]
    assert changed.path == src.path
    assert changed.parsed_sha256 == src.sha256
    assert changed.file_sha256 == hashlib.sha256(pol_file.read_bytes()).hexdigest()
    assert not any(isinstance(ev, WorkflowChangedEvent) for ev in events)

    for command in (["status"], ["report", "--repo", str(tmp_path)]):
        res = CliRunner().invoke(app, [*command, "--runs-dir", str(tmp_path / "runs")])
        assert res.exit_code == 0, res.output
        out = " ".join(res.output.split())
        assert "arning:" in out and "policy file" in out, out
        assert "restart the scheduler to run the policy file as it is now" in out, out
        assert src.sha256[:12] in out and changed.file_sha256[:12] in out

    # while a scheduler runs, its lane block shows the warning
    from rich.console import Console

    state = {
        "pid": 0,
        "workflow": "inputs-demo",
        "units": {"T-1": {"status": "running", "run_id": started.run_id, "lane": "lane-T-1"}},
    }
    console = Console(width=400, record=True, file=io.StringIO())
    console.print(render_status(tmp_path / "runs", state))
    assert "warning: policy file" in console.export_text()


def test_an_unchanged_policy_file_journals_no_warning(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump(_policy_doc(20)), encoding="utf-8")
    _write_tasks(tmp_path / "tasks.yaml")
    engine = _engine(tmp_path, wf_file, policy_file=pol_file, router=PolicyRouter(load_policy(pol_file)))
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    events = EventJournal(outcome.events_path.parent).read_events()
    assert not any(isinstance(ev, PolicyChangedEvent) for ev in events)


def _wave_workflow_doc(cmd: str = "true") -> dict[str, Any]:
    return {
        "name": "wave-inputs-demo",
        "scheduler": {"land": "land"},
        "tasks": {"provider": "yaml"},
        "modules": {"check": {"type": "exec", "cmd": cmd}},
        "flows": {
            "build": [{"id": "lanes", "type": "pool", "concurrency": 1, "items": "wave.units", "run": "unit"}],
            "unit": [{"use": "check"}],
            "land": [{"use": "check"}],
        },
    }


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_run_journals_the_parsed_policy_and_warns_when_the_file_changed(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_wave_workflow_doc()), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump(_policy_doc(20)), encoding="utf-8")
    parsed = pol_file.read_bytes()
    _write_tasks(tmp_path / "tasks.yaml")
    engine = StepEngine(
        load_workflow(wf_file),
        runs_dir=tmp_path / "runs",
        tasks=_fake_tasks(tmp_path / "tasks.yaml"),
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=True),
        workflow_path=wf_file,
        policy_path=pol_file,
        router=PolicyRouter(load_policy(pol_file)),
    )
    pol_file.write_text(yaml.safe_dump(_policy_doc(5)), encoding="utf-8")
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok, outcome.error

    run_dir = outcome.events_path.parent
    (started,) = _starts(run_dir)
    src = started.policy_file
    assert src is not None and src.path == str(pol_file.resolve())
    assert src.sha256 == hashlib.sha256(parsed).hexdigest()
    assert (run_dir / src.copy_path).read_bytes() == parsed

    events = EventJournal(run_dir).read_events()
    (changed,) = [ev for ev in events if isinstance(ev, PolicyChangedEvent)]
    assert changed.path == src.path
    assert changed.parsed_sha256 == src.sha256
    assert changed.file_sha256 == hashlib.sha256(pol_file.read_bytes()).hexdigest()
    assert events.index(changed) == events.index(started) + 1
    assert not any(isinstance(ev, WorkflowChangedEvent) for ev in events)


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_run_journals_the_parsed_workflow_and_warns_when_the_file_changed(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_wave_workflow_doc("true")), encoding="utf-8")
    parsed = wf_file.read_bytes()
    _write_tasks(tmp_path / "tasks.yaml")
    engine = StepEngine(
        load_workflow(wf_file),
        runs_dir=tmp_path / "runs",
        tasks=_fake_tasks(tmp_path / "tasks.yaml"),
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=True),
        workflow_path=wf_file,
        installed_harnesses=["fake"],
    )
    wf_file.write_text(yaml.safe_dump(_wave_workflow_doc("false")), encoding="utf-8")
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok, outcome.error

    run_dir = outcome.events_path.parent
    (started,) = _starts(run_dir)
    src = started.workflow_file
    assert src is not None and src.path == str(wf_file.resolve())
    assert src.sha256 == hashlib.sha256(parsed).hexdigest()
    assert (run_dir / src.copy_path).read_bytes() == parsed

    events = EventJournal(run_dir).read_events()
    (changed,) = [ev for ev in events if isinstance(ev, WorkflowChangedEvent)]
    assert changed.path == src.path
    assert changed.parsed_sha256 == src.sha256
    assert changed.file_sha256 == hashlib.sha256(wf_file.read_bytes()).hexdigest()
    assert events.index(changed) == events.index(started) + 1


def test_run_started_journals_the_commit_of_the_running_dopflow(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    _write_tasks(tmp_path / "tasks.yaml")
    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1"))
    assert outcome.ok, outcome.error
    (started,) = _starts(outcome.events_path.parent)
    commit, dirty = code_checkout(Path(engine_module.__file__))
    assert (started.dopflow_commit, started.dopflow_dirty) == (commit, dirty)
    assert started.dopflow_commit is not None  # the tests run from a checkout


def test_code_checkout_names_the_commit_and_whether_the_checkout_is_dirty(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_repo(repo)
    module = repo / "mod.py"
    module.write_text("x = 1\n", encoding="utf-8")
    subprocess.run([*git, "add", "mod.py"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    assert code_checkout(module) == (head, False)
    module.write_text("x = 2\n", encoding="utf-8")
    assert code_checkout(module) == (head, True)
    module.write_text("x = 1\n", encoding="utf-8")
    (repo / "new.py").write_text("", encoding="utf-8")
    assert code_checkout(module) == (head, True)
    # a module git does not track, as in a virtualenv inside another repository, names no commit
    assert code_checkout(repo / "new.py") == (None, None)
    assert code_checkout(tmp_path / "elsewhere.py") == (None, None)


# ------------------------------------------------------------------ AC #3: enforcement per node


class FakeSandbox:
    name = "fakebox"

    def enforces(self, access: str) -> bool:
        return access in {"read-only", "worktree-write"}

    def wrap(self, argv: list[str], *, access: str, cwd: Path) -> list[str]:
        return list(argv)


class _Harness:
    name = "fake"
    supports_subagents = False
    applies_sandbox = True
    withholds_credentials = True

    async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
        return SessionResult(ok=True, session_id="s-1", text="done")

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def test_node_started_journals_the_enforcement_each_node_ran_under(tmp_path: Path) -> None:
    (tmp_path / "implement.md").write_text("Implement ${task.id}.", encoding="utf-8")
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {
                "name": "enforce-inputs",
                "tasks": {"provider": "yaml"},
                "modules": {
                    "check": {"type": "exec", "cmd": "true", "access": "read-only"},
                    "implement": {"type": "agent", "prompt": "implement.md"},
                    "push": {"type": "exec", "cmd": "true", "access": "lane-push"},
                },
                "flows": {"build": [{"use": "check"}, {"use": "implement"}, {"use": "push"}]},
            }
        ),
        encoding="utf-8",
    )
    _write_tasks(tmp_path / "tasks.yaml")
    engine = _engine(
        tmp_path,
        wf_file,
        harness_factory=lambda name: _Harness(),
        sandbox=FakeSandbox(),
        withheld=["GH_TOKEN"],
        workflow_dir=tmp_path,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error

    seen = {
        ev.step_id: (ev.access, ev.sandbox, ev.credentials_withheld)
        for ev in EventJournal(outcome.events_path.parent).read_events()
        if isinstance(ev, NodeStartedEvent)
    }
    assert seen == {
        "check": ("read-only", "fakebox", True),
        "implement": ("worktree-write", "fakebox", True),
        "push": ("lane-push", "none", False),
    }


def test_node_started_journals_no_enforcement_without_a_sandbox_or_isolation(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow_doc()), encoding="utf-8")
    _write_tasks(tmp_path / "tasks.yaml")
    outcome = asyncio.run(_engine(tmp_path, wf_file).run(only_task="T-1"))
    assert outcome.ok, outcome.error
    (node,) = [ev for ev in EventJournal(outcome.events_path.parent).read_events() if isinstance(ev, NodeStartedEvent)]
    assert (node.access, node.sandbox, node.credentials_withheld) == ("worktree-write", "none", False)
