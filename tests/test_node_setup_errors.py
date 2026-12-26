"""An operating system error around a node's session or command ends the node with `node_failed`."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from test_engine_and_cli import FakeHarness
from test_limit_retry import Clock, _limited
from test_node_tmpdir import _init_git_repo
from test_task_transitions import FakeTasks

import dopflow.engine.agent
import dopflow.engine.nodes
from dopflow.engine import ExecResult, StepEngine, default_exec_runner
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
