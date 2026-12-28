"""An operating system error around a node's session or command ends the node with `node_failed`."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from test_engine_and_cli import FakeHarness
from test_limit_retry import Clock, _limited
from test_node_tmpdir import _init_git_repo
from test_resume_prompt import _Run
from test_resume_prompt import _wf as _resume_wf
from test_task_transitions import FakeTasks

import dopflow.engine.agent
import dopflow.engine.nodes
from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.engine.context import PromptFileError, read_prompt
from dopflow.journal import EdgeTakenEvent, EventJournal, NodeFailedEvent
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider
from dopflow_git_worktree.workspace import GitWorktreeProvider

FULL = "No space left on device"


def _wf(kind: str, *, cmd: str = "true", edge: bool = True, **extra: Any) -> WorkflowSpec:
    module: dict[str, Any] = (
        {"type": "exec", "cmd": cmd} if kind == "exec" else {"type": "agent", "prompt": "do work"}
    )
    step: dict[str, Any] = {"use": "impl"}
    if edge:
        step["on_fail"] = {"call": "repair", "max": 1, "then": "after"}
    return WorkflowSpec.model_validate(
        {
            "name": "setup",
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}}},
            "modules": {
                "impl": {**module, **extra},
                "repair": {"type": "exec", "cmd": "repair"},
                "after": {"type": "exec", "cmd": "after"},
            },
            "flows": {"build": [step]},
        }
    )


async def _ok_session(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
    return SessionResult(ok=True, session_id="s1", text="done")


def _engine(tmp_path: Path, wf: WorkflowSpec, **kwargs: Any) -> StepEngine:
    async def run_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    kwargs.setdefault("workspace", FakeWorkspaceProvider(tmp_path))
    kwargs.setdefault("exec_runner", run_exec)
    kwargs.setdefault("harness_factory", lambda name: FakeHarness(name, _ok_session))
    return StepEngine(wf, runs_dir=tmp_path / "runs", tasks=FakeTasks(), **kwargs)


def _events(engine: StepEngine, outcome: Any) -> list[Any]:
    return EventJournal(engine.runs_dir / outcome.run_id).read_events()


def _full_disk(*args: Any, **kwargs: Any) -> Any:
    raise OSError(errno.ENOSPC, FULL)


def _failed_and_took_the_edge(engine: StepEngine, error: str = FULL) -> None:
    events = _events(engine, asyncio.run(engine.run(only_task="TASK-1")))
    (failed,) = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert failed.node_id == "build/impl"
    assert error in failed.error
    assert [e.edge for e in events if isinstance(e, EdgeTakenEvent)] == ["on_fail"]
    assert [e for e in events if e.event == "run_completed"]


@pytest.mark.parametrize("target", ["write_declared", "_node_tmp_dir"])
def test_agent_node_setup_error_fails_the_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    monkeypatch.setattr(dopflow.engine.agent, target, _full_disk)
    engine = _engine(tmp_path, _wf("agent", outputs=["result"]))
    _failed_and_took_the_edge(engine)


def test_error_preparing_the_session_after_an_account_limit_fails_the_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_prompt = dopflow.engine.agent._write_prompt

    def full_after_the_limit(run_dir: Path, nid: str, attempt: int, text: str, limit_waits: int = 0) -> str:
        if limit_waits:
            _full_disk()
        return write_prompt(run_dir, nid, attempt, text, limit_waits)

    async def limited(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return _limited("s1", reset_in=60)

    monkeypatch.setattr(dopflow.engine.agent, "_write_prompt", full_after_the_limit)
    clock = Clock()
    router = _router("acct-a", clock=clock)
    engine = _engine(
        tmp_path,
        _wf("agent", requires="llm(task:standard)"),
        router=router,
        harness_factory=lambda name: FakeHarness(name, limited),
        sleep_fn=clock.sleep,
    )
    _failed_and_took_the_edge(engine)
    assert not any(state.active for state in router._state.values())


def _router(*accounts: str, clock: Clock | None = None) -> PolicyRouter:
    return PolicyRouter(
        PolicySpec.model_validate(
            {
                "accounts": {
                    name: {"harness": "claude", "models": {"task": "opus"}, "max_concurrent": 1}
                    for name in accounts
                },
                "routes": {"task:standard": list(accounts)},
            }
        ),
        **({"clock": clock} if clock else {}),
    )


def test_agent_node_setup_error_frees_the_account_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node_tmp_dir = dopflow.engine.agent._node_tmp_dir
    calls: list[None] = []

    def full_once(*args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        if len(calls) == 1:
            _full_disk()
        return node_tmp_dir(*args, **kwargs)

    monkeypatch.setattr(dopflow.engine.agent, "_node_tmp_dir", full_once)
    engine = _engine(tmp_path, _wf("agent", edge=False, requires="llm(task:standard)"), router=_router("acct-a"))

    async def two_runs() -> list[bool]:
        first = await engine.run(only_task="TASK-1")
        engine.tasks.task.status = "ready"
        second = await asyncio.wait_for(engine.run(only_task="TASK-1"), timeout=20)
        return [first.ok, second.ok]

    assert asyncio.run(two_runs()) == [False, True]


@pytest.mark.parametrize("target", ["_node_tmp_dir", "_exec_log_header", "_append_log"])
def test_exec_node_setup_error_fails_the_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    original = getattr(dopflow.engine.nodes, target)
    calls: list[None] = []

    def full_once(*args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        if len(calls) == 1:
            _full_disk()
        return original(*args, **kwargs)

    monkeypatch.setattr(dopflow.engine.nodes, target, full_once)
    engine = _engine(tmp_path, _wf("exec"))
    _failed_and_took_the_edge(engine)


def test_command_that_could_not_start_fails_the_node_when_its_log_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cannot_start(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "true":
            append_log = dopflow.engine.nodes._append_log

            def full_once(*args: Any, **kwargs: Any) -> Any:
                monkeypatch.setattr(dopflow.engine.nodes, "_append_log", append_log)
                _full_disk()

            monkeypatch.setattr(dopflow.engine.nodes, "_append_log", full_once)
            raise OSError(errno.E2BIG, "Argument list too long")
        return ExecResult(0)

    engine = _engine(tmp_path, _wf("exec"), exec_runner=cannot_start)
    _failed_and_took_the_edge(engine, "Argument list too long")


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Path]:
    yield _init_git_repo(tmp_path / "repo")


@pytest.mark.parametrize("kind", ["exec", "agent"])
def test_node_that_removes_its_lane_fails(tmp_path: Path, repo: Path, kind: str) -> None:
    async def remove_cwd(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        shutil.rmtree(cwd)
        return ExecResult(0)

    async def remove_lane(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        shutil.rmtree(req.cwd)
        return SessionResult(ok=True, session_id="s1", text="done")

    engine = _engine(
        tmp_path,
        _wf(kind, edge=False),
        workspace=GitWorktreeProvider(repo),
        exec_runner=remove_cwd,
        harness_factory=lambda name: FakeHarness(name, remove_lane),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert not outcome.ok
    events = _events(engine, outcome)
    (failed,) = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert "lane" in failed.error
    assert not [e for e in events if e.event == "node_completed"]
    assert [e for e in events if e.event == "run_completed"]
    assert engine.tasks.task.status == "blocked"


def test_on_fail_edge_of_a_node_that_removed_its_lane_runs(tmp_path: Path, repo: Path) -> None:
    engine = _engine(
        tmp_path,
        _wf("exec", cmd='rm -rf "$PWD"'),
        workspace=GitWorktreeProvider(repo),
        exec_runner=default_exec_runner,
        installed_harnesses=["claude"],
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert not outcome.ok
    events = _events(engine, outcome)
    # the called node fails too: it has no directory to start in
    assert [e.node_id for e in events if isinstance(e, NodeFailedEvent)] == ["build/impl", "build/impl__repair"]
    assert [e.edge for e in events if isinstance(e, EdgeTakenEvent)] == ["on_fail"]
    assert engine.tasks.task.status == "blocked"


RM = 'rm -rf "$PWD"'


def _run_in_a_lane(tmp_path: Path, repo: Path, modules: dict[str, Any], steps: list[dict[str, Any]]) -> None:
    """Run a flow of real commands in a git lane, and expect it to fail through the failure transition."""
    wf = WorkflowSpec.model_validate(
        {
            "name": "lane",
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}}},
            "modules": modules,
            "flows": {"build": steps},
        }
    )
    engine = _engine(
        tmp_path,
        wf,
        workspace=GitWorktreeProvider(repo),
        exec_runner=default_exec_runner,
        installed_harnesses=["claude"],
    )
    try:
        outcome = asyncio.run(engine.run(only_task="TASK-1"))
    finally:
        for lane in (repo / ".dopflow").rglob("lane-*"):
            lane.parent.chmod(0o755)
            lane.chmod(0o755)
    assert not outcome.ok
    assert [e for e in _events(engine, outcome) if e.event == "run_completed"]
    assert engine.tasks.task.status == "blocked"


def _exec(cmd: str) -> dict[str, Any]:
    return {"type": "exec", "cmd": cmd}


def _agent(prompt: str = "repair it") -> dict[str, Any]:
    return {"type": "agent", "prompt": prompt}


@pytest.mark.parametrize(
    ("modules", "steps"),
    [
        pytest.param(
            {"impl": _exec(RM), "review": _agent("look at {{diff.lines}} lines")},
            [{"use": "impl"}, {"use": "review"}],
            id="diff-in-a-later-prompt",
        ),
        pytest.param(
            {"rebase": _exec("before={{attempt.start_head}}; true"), "gate": _exec(RM)},
            [{"use": "rebase"}, {"use": "gate", "on_fail": {"goto": "rebase", "max": 1}}],
            id="start-head-in-the-edge-target",
        ),
        pytest.param(
            {"impl": _exec(RM), "fix": _agent()},
            [{"use": "impl", "on_fail": {"call": "fix", "max": 1}}],
            id="agent-edge-target",
        ),
        pytest.param(
            {"first": _exec("true"), "rm": _exec(RM), "look": _exec("echo {{snapshots.first}}")},
            [{"use": "first"}, {"use": "rm"}, {"use": "look"}],
            id="earlier-snapshot",
        ),
    ],
)
def test_a_removed_lane_ends_the_run_with_the_failure_transition(
    tmp_path: Path, repo: Path, modules: dict[str, Any], steps: list[dict[str, Any]]
) -> None:
    _run_in_a_lane(tmp_path, repo, modules, steps)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory of mode 000")
@pytest.mark.parametrize("cmd", ['chmod 000 "$PWD"', 'chmod 000 "$(dirname "$PWD")"'], ids=["lane", "parent"])
@pytest.mark.parametrize("target", [None, _exec("true"), _agent()], ids=["no-edge", "exec", "agent"])
def test_an_unreadable_lane_ends_the_run_with_the_failure_transition(
    tmp_path: Path, repo: Path, cmd: str, target: dict[str, Any] | None
) -> None:
    modules = {"impl": _exec(cmd)}
    step: dict[str, Any] = {"use": "impl"}
    if target is not None:
        modules["fix"] = target
        step["on_fail"] = {"call": "fix", "max": 1}
    _run_in_a_lane(tmp_path, repo, modules, [step])


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a directory of mode 000")
@pytest.mark.parametrize("cmd", ['chmod 000 "$PWD"', 'chmod 000 "$(dirname "$PWD")"'], ids=["lane", "parent"])
def test_an_unreadable_lane_is_no_prompt_source(tmp_path: Path, repo: Path, cmd: str) -> None:
    fix = {**_agent(), "prompt_source": "lane"}
    _run_in_a_lane(tmp_path, repo, {"impl": _exec(cmd), "fix": fix}, [{"use": "impl", "on_fail": {"call": "fix", "max": 1}}])
    (journal,) = (tmp_path / "runs").iterdir()
    events = EventJournal(journal).read_events()
    assert next(e.node_id for e in events if isinstance(e, NodeFailedEvent)) == "build/impl"
    assert [e.edge for e in events if isinstance(e, EdgeTakenEvent)] == ["on_fail"]


def test_prompt_that_cannot_be_written_fails_the_node_and_frees_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dopflow.engine.agent, "_write_prompt", _full_disk)
    router = _router("acct-a")
    engine = _engine(tmp_path, _wf("agent", requires="llm(task:standard)"), router=router)
    _failed_and_took_the_edge(engine)
    assert not any(state.active for state in router._state.values())


def test_exec_log_result_that_cannot_be_written_keeps_the_commands_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dopflow.engine.nodes, "_exec_log_result", _full_disk)
    engine = _engine(tmp_path, _wf("exec"))
    assert asyncio.run(engine.run(only_task="TASK-1")).ok


BROKEN_PROMPTS = {
    "directory": "chmod 000 prompts; exit 1",
    "file": "chmod 000 prompts/fix.md; exit 1",
    "encoding": "printf '\\351' > prompts/fix.md; exit 1",
    "loop": "rm prompts/fix.md; ln -s fix.md prompts/fix.md; exit 1",
}


def _restore_permissions(repo: Path, folder: str) -> None:
    for lane in (repo / ".dopflow").rglob("lane-*"):
        for path in (lane / folder, lane / folder / "fix.md"):
            if path.exists():  # False for a link that loops
                path.chmod(0o755)


def _run_with_broken_prompt(
    tmp_path: Path,
    repo: Path,
    broken: str,
    *,
    fallback: bool,
    prompt: str = "prompts/fix.md",
    runs: bool = True,
    folder: str = "prompts",
    copy: str | None = None,
) -> tuple[Any, list[Any], list[str]]:
    """Run `impl`, which breaks the lane's prompt file and fails, then the `prompt_source: lane` agent."""
    (repo / folder).mkdir()
    (repo / folder / "fix.md").write_text("FIX\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "prompt"], cwd=repo, check=True)
    workflow_dir = repo if fallback else tmp_path / "no-prompts"
    workflow_dir.mkdir(exist_ok=True)
    if copy is not None:
        workflow_dir = tmp_path / "flow"
        (workflow_dir / folder).mkdir(parents=True)
        (workflow_dir / folder / "fix.md").write_text(copy, encoding="utf-8")
    fix: dict[str, Any] = {"type": "agent", "prompt": prompt, "prompt_source": "lane"}
    wf = WorkflowSpec.model_validate(
        {
            "name": "lane",
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}, "exhausted": {"to": "blocked"}}},
            "modules": {"impl": _exec(BROKEN_PROMPTS[broken].replace("prompts", f"'{folder}'")), "fix": fix},
            "flows": {"build": [{"use": "impl", "on_fail": {"call": "fix", "max": 1}}]},
        }
    )
    if not runs:
        wf.flows["build"][0].on_fail = None
    sent: list[str] = []

    async def session(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        sent.append(req.prompt)
        return SessionResult(ok=True, session_id="s1", text="done")

    engine = _engine(
        tmp_path,
        wf,
        workspace=GitWorktreeProvider(repo),
        workflow_dir=workflow_dir,
        exec_runner=default_exec_runner,
        installed_harnesses=["claude"],
        harness_factory=lambda name: FakeHarness(name, session),
    )
    try:
        outcome = asyncio.run(engine.run(only_task="TASK-1"))
    finally:
        _restore_permissions(repo, folder)
    events = _events(engine, outcome)
    assert [e for e in events if e.event == "run_completed"]
    assert engine.tasks.task.status == "blocked"
    return outcome, events, sent


NOT_FOR_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root reads files of mode 000")


@NOT_FOR_ROOT
@pytest.mark.parametrize("prompt", ["prompts/fix.md", "prompts/{{run.none}}fix.md", "{{task.id}}/../prompts/fix.md"])
@pytest.mark.parametrize("broken", ["directory", "file", "encoding"])
def test_a_broken_lane_prompt_falls_back_to_the_workflow_directory(
    tmp_path: Path, repo: Path, broken: str, prompt: str
) -> None:
    if prompt.startswith("{{task.id}}"):
        (repo / "TASK-1").mkdir()
        (repo / "TASK-1" / ".keep").write_text("", encoding="utf-8")
    _, _, sent = _run_with_broken_prompt(tmp_path, repo, broken, fallback=True, prompt=prompt)
    assert sent == ["FIX\n"]


@NOT_FOR_ROOT
@pytest.mark.parametrize("prompt", ["prompts/fix.md", "prompts/{{missing}}fix.md"])
@pytest.mark.parametrize("broken", ["directory", "file", "encoding"])
def test_a_broken_lane_prompt_without_a_copy_fails_the_node(
    tmp_path: Path, repo: Path, broken: str, prompt: str
) -> None:
    _, events, sent = _run_with_broken_prompt(
        tmp_path, repo, broken, fallback=False, prompt=prompt.replace("{{missing}}", "{{run.none}}")
    )
    assert sent == []
    assert [e.node_id for e in events if e.event == "node_started"] == ["build/impl", "build/impl__fix"]
    failed = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert [e.node_id for e in failed] == ["build/impl", "build/impl__fix"]
    assert "prompts" in failed[1].error and "fix.md" in failed[1].error
    assert ("UTF-8" if broken == "encoding" else "Permission denied") in failed[1].error
    assert "0xe9" not in failed[1].error
    assert [e.edge for e in events if isinstance(e, EdgeTakenEvent)] == ["on_fail"]


@NOT_FOR_ROOT
@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize("broken", ["directory", "file", "encoding"])
def test_the_snapshot_scan_skips_a_broken_lane_prompt(
    tmp_path: Path, repo: Path, broken: str, fallback: bool
) -> None:
    _, events, sent = _run_with_broken_prompt(tmp_path, repo, broken, fallback=fallback, runs=False)
    assert sent == []
    assert [e.node_id for e in events if isinstance(e, NodeFailedEvent)] == ["build/impl"]


@NOT_FOR_ROOT
@pytest.mark.parametrize(
    "prompt",
    ["my prompts/fix.md", "my prompts/{{run.none}}fix.md", "my prompts/{{run.none}}/fix.md", "{{run.none}}my prompts/fix.md"],
)
@pytest.mark.parametrize("broken", ["directory", "file", "encoding"])
def test_a_broken_lane_prompt_in_a_folder_with_a_space_fails_the_node(
    tmp_path: Path, repo: Path, broken: str, prompt: str
) -> None:
    _, events, sent = _run_with_broken_prompt(
        tmp_path, repo, broken, fallback=False, prompt=prompt, folder="my prompts"
    )
    assert sent == []
    failed = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert [e.node_id for e in failed] == ["build/impl", "build/impl__fix"]
    assert "my prompts" in failed[1].error


@NOT_FOR_ROOT
@pytest.mark.parametrize("broken", ["directory", "file", "encoding"])
def test_the_snapshot_scan_reads_the_workflow_copy_of_a_broken_lane_prompt(
    tmp_path: Path, repo: Path, broken: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the calls, not the events: git takes no snapshot of a lane that holds an unreadable file
    labels: list[str] = []
    snapshot = GitWorktreeProvider.snapshot

    def record(self: GitWorktreeProvider, ws: Any, label: str) -> str | None:
        labels.append(label)
        return snapshot(self, ws, label)

    monkeypatch.setattr(GitWorktreeProvider, "snapshot", record)
    _run_with_broken_prompt(tmp_path, repo, broken, fallback=True, runs=False, copy="FIX {{snapshots.impl}}")
    assert [label for label in labels if label.endswith("build/impl-1")]


@NOT_FOR_ROOT
@pytest.mark.parametrize("template", ["p/f.md", "p/{{run.none}}f.md"])
@pytest.mark.parametrize("first", ["encoding", "directory"])
def test_a_broken_lane_prompt_falls_back_past_a_broken_copy_to_a_base(
    tmp_path: Path, template: str, first: str
) -> None:
    lane, flow, base = tmp_path / "lane", tmp_path / "flow", tmp_path / "base"
    for folder in (lane, flow, base):
        (folder / "p").mkdir(parents=True)
    (lane / "p" / "f.md").write_bytes(b"\xe9")
    (base / "p" / "f.md").write_text("BASE", encoding="utf-8")
    (flow / "p" / "f.md").write_bytes(b"\xe9")
    if first == "directory":
        (flow / "p").chmod(0)
    mod = _wf("agent", prompt=template, prompt_source="lane").modules["impl"]
    try:
        found = read_prompt(mod, (flow, base), lane, "p/f.md", template=template)
    finally:
        (flow / "p").chmod(0o755)
    assert found == (base / "p" / "f.md", "BASE")


@NOT_FOR_ROOT
@pytest.mark.parametrize("template", ["p/f.md", "p/{{run.none}}f.md"])
@pytest.mark.parametrize("broken", ["folder", "loop"])
def test_a_lane_prompt_nobody_can_examine_gives_way_past_a_broken_copy_to_a_base(
    tmp_path: Path, template: str, broken: str
) -> None:
    lane, flow, base = tmp_path / "lane", tmp_path / "flow", tmp_path / "base"
    for folder in (lane, flow, base):
        (folder / "p").mkdir(parents=True)
    (base / "p" / "f.md").write_text("BASE", encoding="utf-8")
    (flow / "p" / "f.md").write_bytes(b"\xe9")
    if broken == "loop":
        (lane / "p" / "f.md").symlink_to("f.md")
    else:
        (lane / "p").chmod(0)
    try:
        found = read_prompt(_lane_module(template), (flow, base), lane, "p/f.md", template=template)
    finally:
        (lane / "p").chmod(0o755)
    assert found == (base / "p" / "f.md", "BASE")


def _lane_module(prompt: str) -> Any:
    return _wf("agent", prompt=prompt, prompt_source="lane").modules["impl"]


@pytest.mark.parametrize(
    ("template", "value"),
    [
        pytest.param("{{a}}-{{a}}-{{a}}", "-" * 3000 + " x", id="repeated-separator"),
        pytest.param("{{a}}/{{b}}/{{c}}.md", "a/" * 2000 + " x/b/c.md", id="slashes"),
    ],
)
def test_a_long_rendered_value_is_judged_without_backtracking(tmp_path: Path, template: str, value: str) -> None:
    lane, flow = tmp_path / "lane", tmp_path / "flow"
    lane.mkdir()
    flow.mkdir()
    started = time.monotonic()
    assert read_prompt(_lane_module(template), (flow,), lane, value, template=template) is None
    assert time.monotonic() - started < 2


@NOT_FOR_ROOT
def test_a_rendered_value_with_whitespace_is_text_beside_a_lane_folder_without_access(tmp_path: Path) -> None:
    lane, flow = tmp_path / "lane", tmp_path / "flow"
    (lane / "secrets").mkdir(parents=True)
    flow.mkdir()
    (lane / "secrets").chmod(0)
    try:
        found = read_prompt(
            _lane_module("{{task.title}}"), (flow,), lane, "secrets/key rotation", template="{{task.title}}"
        )
    finally:
        (lane / "secrets").chmod(0o755)
    assert found is None


@pytest.mark.parametrize("broken", ["encoding", "mode"])
@pytest.mark.parametrize("template", ["p/f.md", "p/{{run.none}}f.md"])
def test_a_broken_workflow_prompt_the_lane_does_not_hold_is_not_replaced_by_a_base(
    tmp_path: Path, template: str, broken: str
) -> None:
    if broken == "mode" and os.geteuid() == 0:
        pytest.skip("root reads files of mode 000")
    lane, flow, base = tmp_path / "lane", tmp_path / "flow", tmp_path / "base"
    for folder in (lane, flow / "p", base / "p"):
        folder.mkdir(parents=True)
    (base / "p" / "f.md").write_text("BASE", encoding="utf-8")
    override = flow / "p" / "f.md"
    override.write_bytes(b"\xe9")
    if broken == "mode":
        override.chmod(0)
    try:
        with pytest.raises(PromptFileError) as raised:
            read_prompt(_lane_module(template), (flow, base), lane, "p/f.md", template=template)
    finally:
        override.chmod(0o644)
    assert str(override) in str(raised.value)


@pytest.mark.parametrize(
    ("template", "sent_text"),
    [
        ("{{task.id}}", "TASK-1"),
        ("docs/{{task.id}} is the topic", "docs/TASK-1 is the topic"),
        ("docs/{{task.id}}", "docs/TASK-1"),
        ("fix", "fix"),
        ("fix the {{task.id}}", "fix the TASK-1"),
    ],
)
def test_an_inline_prompt_of_a_lane_module_is_sent_as_text(tmp_path: Path, template: str, sent_text: str) -> None:
    sent: list[str] = []

    async def session(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        sent.append(req.prompt)
        return SessionResult(ok=True, session_id="s1", text="done")

    engine = _engine(
        tmp_path,
        _wf("agent", edge=False, prompt=template, prompt_source="lane"),
        harness_factory=lambda name: FakeHarness(name, session),
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    assert sent == [sent_text]


@pytest.mark.parametrize("prompt", ["prompts/fix.md", "{{run.none}}prompts/fix.md", "prompts/{{run.none}}fix.md"])
@pytest.mark.parametrize("fallback", [True, False])
def test_a_lane_prompt_that_links_to_itself(tmp_path: Path, repo: Path, prompt: str, fallback: bool) -> None:
    _, events, sent = _run_with_broken_prompt(tmp_path, repo, "loop", fallback=fallback, prompt=prompt)
    failed = [e for e in events if isinstance(e, NodeFailedEvent)]
    if fallback:
        assert sent == ["FIX\n"]
    else:
        assert sent == []
        assert "fix.md" in failed[1].error and "symbolic links" in failed[1].error


def test_a_broken_resume_prompt_fails_the_node(tmp_path: Path) -> None:
    flow = tmp_path / "flow"
    flow.mkdir()
    (flow / "again.md").write_bytes(b"\xe9")
    run = _Run(tmp_path, _resume_wf(resume_prompt="again.md"), ["a finding", ""], workflow_dir=flow)
    outcome = asyncio.run(run.engine().run(only_task="TASK-41"))
    assert not outcome.ok
    events = _events(run.engine(), outcome)
    (failed,) = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert failed.node_id == "build/impl"
    assert "again.md" in failed.error and "UTF-8" in failed.error
    assert [e for e in events if e.event == "run_completed"]
