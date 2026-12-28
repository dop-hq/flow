"""The record of an attempt names the route its own `node_started` journaled; a start that continues
an interrupted attempt keeps the route of that attempt."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from test_engine_and_cli import _basic_policy, _basic_workflow
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.engine.landing import _comment_attempt
from dopflow.engine.plan import build_plan
from dopflow.harnesses import harness_log_decoder
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunStartedEvent,
    SessionBoundEvent,
)
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, load_workflow
from dopflow.status_view import _last_session_line, _load_run_state_with_live, render_status
from dopflow.testing import FakeRunnerAdapter, FakeTaskProvider, FakeWorkspaceProvider

KEY = "T-1::build/impl"
AGY: dict[str, Any] = {"account": "agy-claude", "harness": "agy", "model": "claude-opus-5-5-high"}
CLAUDE: dict[str, Any] = {"account": "claude-sub", "harness": "claude", "model": "opus", "effort": "high"}


def _started(attempt: int, route: dict[str, Any], **extra: Any) -> NodeStartedEvent:
    return NodeStartedEvent(
        node_id="build/impl",
        flow="build",
        step_id="impl",
        module="impl",
        node_type="agent",
        task_id="T-1",
        attempt=attempt,
        log_path=f"logs/impl-{attempt}.jsonl",
        **route,
        **extra,
    )


def _journal(tmp_path: Path, *events: Any) -> EventJournal:
    journal = EventJournal(tmp_path / "runs" / "r1")
    journal.append(RunStartedEvent(run_id="r1", workflow="demo", entry="build"))
    for event in events:
        journal.append(event)
    return journal


def _second_attempt(tmp_path: Path) -> EventJournal:
    return _journal(
        tmp_path,
        _started(1, AGY),
        SessionBoundEvent(node_id="build/impl", task_id="T-1", session_id="conv-1"),
        NodeCompletedEvent(node_id="build/impl", task_id="T-1"),
        _started(2, CLAUDE),
    )


def _workflow(tmp_path: Path) -> Path:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        "version: 1\nname: demo\nmodules:\n  impl: {type: exec, cmd: 'true'}\nflows:\n  build:\n    - use: impl\n",
        encoding="utf-8",
    )
    return wf


def _route(journal: EventJournal) -> tuple[Any, ...]:
    rec = journal.reconstruct().nodes[KEY]
    return rec.account, rec.harness, rec.model, rec.effort


def test_a_new_attempt_has_its_own_route(tmp_path: Path) -> None:
    journal = _second_attempt(tmp_path)
    assert _route(journal) == ("claude-sub", "claude", "opus", "high")
    state = journal.reconstruct()
    assert state.nodes[KEY].session_id is None
    sticky = state.sticky_route_for("build/impl", "T-1")
    assert sticky is not None and sticky.account == "claude-sub"


@pytest.mark.parametrize("scheduler", [False, True], ids=["latest-run", "live"])
def test_status_json_names_the_route_of_the_current_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scheduler: bool
) -> None:
    journal = _journal(tmp_path)
    journal.append(RunStartedEvent(run_id="r1", workflow="demo", entry="build", only_task="T-1", resumed=True))
    journal.append(_started(1, AGY))
    journal.append(NodeCompletedEvent(node_id="build/impl", task_id="T-1"))
    journal.append(_started(2, CLAUDE))
    runs_dir = tmp_path / "runs"
    if scheduler:
        sched = {"workflow": "demo", "units": {"T-1": {"status": "running", "run_id": "r1"}}}
        monkeypatch.setattr("dopflow.scheduler.read_state", lambda _: sched)
        monkeypatch.setattr("dopflow.scheduler.scheduler_alive", lambda _: True)
    res = CliRunner().invoke(app, ["status", "--json", "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["live"] is scheduler
    [unit] = out["units"]
    assert {k: unit[k] for k in ("account", "harness", "model", "effort")} == CLAUDE


@pytest.mark.parametrize("scheduler", [False, True], ids=["latest-run", "live"])
@pytest.mark.parametrize("end", [NodeCompletedEvent, NodeFailedEvent], ids=["completed", "failed"])
def test_status_names_the_route_of_an_ended_attempt_after_a_loop_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: type[NodeCompletedEvent | NodeFailedEvent], scheduler: bool
) -> None:
    review = NodeStartedEvent(
        node_id="build/review", flow="build", step_id="review", node_type="agent", task_id="T-1", **AGY
    )
    reported: dict[str, Any] = {"model": "claude-opus-5-5"}
    if end is NodeFailedEvent:
        reported["error"] = "boom"
    journal = _journal(tmp_path)
    for event in (
        RunStartedEvent(run_id="r1", workflow="demo", entry="build", only_task="T-1", resumed=True),
        _started(1, AGY),
        NodeCompletedEvent(node_id="build/impl", task_id="T-1"),
        review,
        NodeCompletedEvent(node_id="build/review", task_id="T-1"),
        _started(2, CLAUDE),
        end(node_id="build/impl", task_id="T-1", **reported),
    ):
        journal.append(event)
    runs_dir = tmp_path / "runs"
    if scheduler:
        sched = {"workflow": "demo", "units": {"T-1": {"status": "running", "run_id": "r1"}}}
        monkeypatch.setattr("dopflow.scheduler.read_state", lambda _: sched)
        monkeypatch.setattr("dopflow.scheduler.scheduler_alive", lambda _: True)

    res = CliRunner().invoke(app, ["status", "--json", "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output
    [unit] = json.loads(res.output)["units"]
    assert {k: unit[k] for k in ("current_node", "account", "harness", "model", "effort")} == {
        **CLAUDE,
        "current_node": "build/impl",
        "model": "claude-opus-5-5",
    }

    console = Console(width=200, record=True, file=io.StringIO())
    console.print(render_status(runs_dir, {"units": {"T-1": {"status": "running", "run_id": "r1"}}}))
    assert "claude:claude-opus-5-5/high (claude-sub)" in console.export_text()


def test_status_json_names_the_route_of_a_failed_second_attempt_of_an_engine_run(tmp_path: Path) -> None:
    calls = 0

    async def agy(req: SessionRequest, on_event: Any) -> SessionResult:
        nonlocal calls
        calls += 1
        ok = calls == 1
        return SessionResult(ok=ok, text="x", error=None if ok else "boom", end_kind="ok" if ok else "error")

    async def claude(req: SessionRequest, on_event: Any) -> SessionResult:
        return SessionResult(ok=True, text='{"review.findings": [{"severity":"high","body":"b"}]}')

    async def run_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    harnesses = {"agy": FakeRunnerAdapter("agy", agy), "claude": FakeRunnerAdapter("claude", claude)}
    engine = StepEngine(
        _basic_workflow(),
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(_basic_policy()),
        tasks=FakeTaskProvider([{"id": "TASK-1", "title": "t", "status": "ready", "tier": "standard"}]),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=harnesses.__getitem__,
        exec_runner=run_exec,
    )
    asyncio.run(engine.run(only_task="TASK-1"))
    res = CliRunner().invoke(app, ["status", "--json", "--runs-dir", str(tmp_path / "runs")])
    assert res.exit_code == 0, res.output
    [unit] = json.loads(res.output)["units"]
    assert (unit["current_node"], unit["account"], unit["harness"]) == ("task-flow/impl", "agy-gemini", "agy")


def test_status_names_the_runner_of_the_current_attempt(tmp_path: Path) -> None:
    journal = _second_attempt(tmp_path)
    runs_dir = tmp_path / "runs"
    table = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "200"})
    assert table.exit_code == 0, table.output
    assert "claude:opus/high (requested) · claude-sub" in table.output
    assert "agy:claude-opus-5-5-high (requested) · agy-claude" not in table.output

    console = Console(width=200, record=True, file=io.StringIO())
    console.print(render_status(runs_dir, {"units": {"T-1": {"status": "running", "run_id": "r1"}}}))
    [lane] = [line for line in console.export_text().splitlines() if "run " in line and "lane" in line.lower()]
    assert "claude:opus/high (claude-sub)" in lane and "agy" not in lane

    assert _comment_attempt(journal, "T-1")["attempt"]["runner"] == "claude:opus"


@pytest.mark.parametrize(
    "continued",
    [{}, AGY, CLAUDE, {**CLAUDE, "switch_mode": "continue"}, {**CLAUDE, "switch_mode": "park"}],
    ids=["no-route", "same", "other", "continue", "park"],
)
def test_a_continued_attempt_keeps_its_route(tmp_path: Path, continued: dict[str, Any]) -> None:
    journal = _journal(
        tmp_path,
        _started(1, AGY),
        NodeWaitingEvent(node_id="build/impl", task_id="T-1", reason="quota"),
        _started(1, continued),
    )
    assert _route(journal) == ("agy-claude", "agy", "claude-opus-5-5-high", None)


def test_a_continued_second_attempt_keeps_the_route_of_that_attempt(tmp_path: Path) -> None:
    journal = _second_attempt(tmp_path)
    journal.append(_started(2, {}))
    assert _route(journal) == ("claude-sub", "claude", "opus", "high")


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_takeover_and_restart_name_the_new_route(tmp_path: Path, mode: str) -> None:
    journal = _journal(tmp_path, _started(1, AGY), _started(1, CLAUDE, switch_mode=mode))
    assert _route(journal) == ("claude-sub", "claude", "opus", "high")


def test_live_tokens_and_the_last_line_are_read_as_the_harness_of_the_attempt(tmp_path: Path) -> None:
    journal = _second_attempt(tmp_path)
    log = journal.run_dir / "logs" / "impl-2.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "assistant",
        "message": {
            "id": "m1",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "reading the journal"}],
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        },
    }
    log.write_text(json.dumps(line) + "\n", encoding="utf-8")

    state = _load_run_state_with_live(journal.run_dir)
    assert state.total_tokens == 1200
    tail = _last_session_line(journal.run_dir, state.nodes[KEY], harness_log_decoder)
    assert tail == "reading the journal"


def test_the_resume_preview_names_the_harness_and_log_of_the_current_attempt(tmp_path: Path) -> None:
    _second_attempt(tmp_path)
    wf = _workflow(tmp_path)
    plan = build_plan(load_workflow(wf), runs_dir=tmp_path / "runs", harness_override="agy")
    [item] = [i for i in plan.resume_plan if i.node_id == "build/impl"]
    assert (item.old_harness, item.new_harness, item.action) == ("claude", "agy", "takeover")
    assert item.old_log_path == "logs/impl-2.jsonl"


@pytest.mark.parametrize(("blocked", "action"), [("claude-sub", "park"), ("agy-claude", "continue")])
def test_the_resume_preview_asks_for_the_account_of_the_current_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str, action: str
) -> None:
    _second_attempt(tmp_path)
    router = PolicyRouter(
        PolicySpec.model_validate(
            {"version": 1, "accounts": {"agy-claude": {"harness": "agy"}, "claude-sub": {"harness": "claude"}}}
        )
    )
    asked: list[str] = []

    def block_of(name: str, *, probe: bool = True) -> tuple[bool, int | None, str | None]:
        asked.append(name)
        return name == blocked, None, "quota" if name == blocked else None

    monkeypatch.setattr(router, "block_of", block_of)
    wf = _workflow(tmp_path)
    plan = build_plan(load_workflow(wf), router=router, runs_dir=tmp_path / "runs")
    [item] = [i for i in plan.resume_plan if i.node_id == "build/impl"]
    assert asked == ["claude-sub"]
    assert (item.old_harness, item.action) == ("claude", action)
