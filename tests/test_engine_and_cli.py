import asyncio
import json
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, ResumePlanItem, StepEngine
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.journal import EventJournal
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, RouteSpec, WorkflowSpec
from dopflow.testing import FakeRunnerAdapter as FakeHarness
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider


def _basic_workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "demo-build",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "prep": {"type": "exec", "cmd": "echo prep {{task.id}}"},
                "impl": {
                    "type": "agent",
                    "requires": "llm(task:{{task.tier}})",
                    "access": "worktree-write",
                    "prompt": "Implement {{task.id}}: {{task.title}}",
                },
                "rev": {
                    "type": "agent",
                    "requires": "llm(review)",
                    "access": "read-only",
                    "prompt": "Review {{task.id}}",
                    "outputs": ["review.findings"],
                },
                "commit": {"type": "exec", "cmd": "echo commit {{task.id}}"},
            },
            "flows": {
                "task-flow": [
                    {"use": "impl"},
                    {"use": "rev", "on_findings": {"goto": "impl", "session": "resume", "max": 2}},
                    {"use": "commit"},
                ],
                "build": [
                    {"use": "prep"},
                    {"id": "task", "type": "subflow", "run": "task-flow"},
                ],
            },
        }
    )


def _basic_policy() -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "version": 1,
            "accounts": {
                "agy-gemini": {
                    "harness": "agy",
                    "quota_bucket": "gemini",
                    "max_concurrent": 2,
                    "models": {"task": "gemini-4-neon-medium", "review": "gemini-4-neon-high"},
                },
                "claude-sub": {
                    "harness": "claude",
                    "max_concurrent": 1,
                    "models": {"session": "opus"},
                },
            },
            "routes": {
                "task:standard": ["agy-gemini", "claude-sub"],
                "review": ["claude-sub", "agy-gemini"],
            },
        }
    )


def test_e2e_run_with_findings_loop_and_cli_plan_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf_file = tmp_path / "workflow.yaml"
    pol_file = tmp_path / "policy.yaml"
    tasks_file = tmp_path / "tasks.yaml"
    runs_dir = tmp_path / "runs"

    tasks_file.write_text(
        "tasks:\n  - id: TASK-1\n    title: Quick open\n    status: ready\n    tier: standard\n",
        encoding="utf-8",
    )
    wf = _basic_workflow()
    pol = _basic_policy()
    wf_file.write_text(json.dumps(wf.model_dump(mode="json")), encoding="utf-8")
    pol_file.write_text(json.dumps(pol.model_dump(mode="json")), encoding="utf-8")

    # 1. `dop plan` is strictly read-only (does not create runs_dir or claim TASK-1)
    runner = CliRunner()
    plan_res = runner.invoke(
        app,
        [
            "plan",
            str(wf_file),
            "--policy",
            str(pol_file),
            "--only",
            "TASK-1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(runs_dir),
        ],
    )
    assert plan_res.exit_code == 0, plan_res.output
    assert "TASK-1" in plan_res.output
    assert "agy-gemini" in plan_res.output
    assert not runs_dir.exists()
    assert yaml.safe_load(tasks_file.read_text(encoding="utf-8"))["tasks"][0]["status"] == "ready"

    # 2. Register fake `agy` and `claude` harnesses and run `dop run --only TASK-1`
    rev_calls = 0
    impl_resumes: list[str | None] = []

    async def agy_handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        impl_resumes.append(req.resume_session_id)
        if on_event:
            on_event({"type": "session", "session_id": "agy-sess-1"})
        return SessionResult(ok=True, session_id="agy-sess-1", text="implemented", tokens=300)

    async def claude_handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        nonlocal rev_calls
        rev_calls += 1
        if on_event:
            on_event({"type": "session", "session_id": f"cl-sess-{rev_calls}"})
        if rev_calls == 1:
            return SessionResult(
                ok=True,
                session_id="cl-sess-1",
                text='```json\n{"review.findings": [{"severity": "high", "body": "fix edge"}]}\n```',
                tokens=200,
                cost_usd=0.05,
            )
        return SessionResult(
            ok=True,
            session_id="cl-sess-2",
            text='```json\n{"review.findings": []}\n```',
            tokens=150,
            cost_usd=0.04,
        )

    register_harness("agy", lambda: FakeHarness("agy", agy_handler))
    register_harness("claude", lambda: FakeHarness("claude", claude_handler))
    try:
        run_res = runner.invoke(
            app,
            [
                "run",
                str(wf_file),
                "--policy",
                str(pol_file),
                "--only",
                "TASK-1",
                "--tasks",
                str(tasks_file),
                "--repo",
                str(tmp_path),
                "--runs-dir",
                str(runs_dir),
            ],
        )
        assert run_res.exit_code == 0, run_res.output
        assert impl_resumes == [None, "agy-sess-1"]  # second impl resumed its session!
        assert yaml.safe_load(tasks_file.read_text(encoding="utf-8"))["tasks"][0]["status"] == "in_review"

        status_res = runner.invoke(app, ["status", "--runs-dir", str(runs_dir)])
        assert status_res.exit_code == 0, status_res.output
        assert "completed" in status_res.output
        assert "TASK-1" in status_res.output
    finally:
        unregister_harness("agy")
        unregister_harness("claude")


def test_crash_resume_skips_completed_and_enforces_sticky_harness(tmp_path: Path) -> None:
    wf = _basic_workflow()
    pol = _basic_policy()
    runs_dir = tmp_path / "runs"
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n  - id: TASK-1\n    title: Crash test\n    status: ready\n    tier: standard\n",
        encoding="utf-8",
    )

    exec_calls: list[str] = []

    async def fake_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        exec_calls.append(cmd)
        return ExecResult(0, stdout="ok")

    crashed_once = False
    agy_calls: list[SessionRequest] = []
    claude_calls: list[SessionRequest] = []

    async def agy_handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        nonlocal crashed_once
        agy_calls.append(req)
        if not crashed_once:
            crashed_once = True
            if on_event:
                on_event({"type": "session", "session_id": "agy-sticky-77"})
            raise RuntimeError("simulated process crash")
        return SessionResult(ok=True, session_id="agy-sticky-77", text="finished after resume")

    async def claude_handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        claude_calls.append(req)
        return SessionResult(ok=True, session_id="cl-rev-1", text='{"review.findings": []}')

    harnesses = {
        "agy": FakeHarness("agy", agy_handler),
        "claude": FakeHarness("claude", claude_handler),
    }

    tasks = FakeTaskProvider(yaml.safe_load(tasks_file.read_text(encoding="utf-8"))["tasks"])
    # Run 1: crashes inside `impl` after binding session `agy-sticky-77`
    engine1 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(pol),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harnesses[name],
        exec_runner=fake_exec,
    )
    try:
        asyncio.run(engine1.run(only_task="TASK-1"))
    except RuntimeError as exc:
        assert "simulated process crash" in str(exc)

    assert exec_calls == ["echo prep TASK-1"]

    # Run 2: even if route preference changed to prefer claude-sub, sticky rule keeps `agy`!
    pol_switched = _basic_policy()
    pol_switched.routes["task:standard"] = RouteSpec(accounts=["claude-sub", "agy-gemini"])
    engine2 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(pol_switched),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harnesses[name],
        exec_runner=fake_exec,
    )
    outcome = asyncio.run(engine2.run(only_task="TASK-1"))
    assert outcome.ok is True
    assert outcome.resumed is True
    # `prep` was NOT re-executed; `commit` ran once after resume
    assert exec_calls == ["echo prep TASK-1", "echo commit TASK-1"]
    # `impl` resumed on `agy` with `resume_session_id == "agy-sticky-77"`
    assert len(agy_calls) == 2
    assert agy_calls[1].resume_session_id == "agy-sticky-77"
    assert agy_calls[1].model == "gemini-4-neon-medium"


def test_task_1771_resume_takeover_and_park_on_harness_switch(tmp_path: Path) -> None:
    wf = _basic_workflow()
    pol = _basic_policy()
    runs_dir = tmp_path / "runs"
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n  - id: TASK-1\n    title: Switch test\n    status: ready\n    tier: standard\n",
        encoding="utf-8",
    )

    async def fake_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0, stdout="ok")

    # Run 1: agy writes WIP into worktree, binds session, then crashes
    async def agy_crash(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        (req.cwd / "wip.txt").write_text("partial work from agy\n", encoding="utf-8")
        if req.log_path:
            req.log_path.parent.mkdir(parents=True, exist_ok=True)
            req.log_path.write_text(
                '{"event":"init","conversation_id":"agy-old-1"}\n', encoding="utf-8"
            )
        if on_event:
            on_event({"type": "session", "session_id": "agy-old-1"})
        raise RuntimeError("agy stopped")

    tasks = FakeTaskProvider(yaml.safe_load(tasks_file.read_text(encoding="utf-8"))["tasks"])
    engine1 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(pol),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, agy_crash),
        exec_runner=fake_exec,
    )
    try:
        asyncio.run(engine1.run(only_task="TASK-1"))
    except RuntimeError:
        pass

    # Run 2: explicit `--harness claude` takes over instead of aborting!
    claude_reqs: list[SessionRequest] = []
    seen_plan: list[ResumePlanItem] = []

    async def claude_takeover(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        claude_reqs.append(req)
        if req.access == "read-only":
            return SessionResult(ok=True, session_id="cl-rev", text='{"review.findings": []}')
        return SessionResult(ok=True, session_id="cl-new-1", text="took over cleanly")

    engine2 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(pol),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, claude_takeover),
        exec_runner=fake_exec,
        harness_override="claude",
        on_resume_plan=lambda items: seen_plan.extend(items),
    )
    outcome = asyncio.run(engine2.run(only_task="TASK-1"))
    assert outcome.ok is True
    assert outcome.resumed is True
    # Pre-start resume plan named old harness and takeover action
    assert len(seen_plan) == 1
    assert seen_plan[0].old_harness == "agy"
    assert seen_plan[0].new_harness == "claude"
    assert seen_plan[0].action == "takeover"
    # WIP was preserved, new session started (no agy session id passed), prompt points to old log
    assert (tmp_path / "wip.txt").read_text(encoding="utf-8") == "partial work from agy\n"
    assert claude_reqs[0].resume_session_id is None
    assert "agy" in claude_reqs[0].prompt
    assert "Previous session log:" in claude_reqs[0].prompt


def test_task_1771_park_waits_for_quota_and_resumes_own_session(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "park-demo",
            "entry": "build",
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do work"},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    pol = _basic_policy()
    runs_dir = tmp_path / "runs"

    # Seed an interrupted run on agy-gemini
    j = EventJournal(runs_dir / "20261209T070000Z-park0001")
    from dopflow.journal import NodeStartedEvent, RunStartedEvent, SessionBoundEvent

    j.append(
        RunStartedEvent(run_id=j.run_id, workflow="park-demo", entry="build", only_task="TASK-9")
    )
    j.append(
        NodeStartedEvent(
            node_id="build/impl",
            flow="build",
            step_id="impl",
            module="impl",
            node_type="agent",
            task_id="TASK-9",
            account="agy-gemini",
            harness="agy",
            model="gemini-4-neon-medium",
        )
    )
    j.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-9", session_id="agy-sess-park"))

    now = [1_700_000_000.0]
    router = PolicyRouter(pol, clock=lambda: now[0])
    # The account is temporarily blocked for 180s
    router.report_limit("agy-gemini", resets_at=int(now[0] + 60))

    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds + 1.0  # advance clock past cooldown

    resumed_ids: list[str | None] = []

    async def agy_ok(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        resumed_ids.append(req.resume_session_id)
        return SessionResult(ok=True, session_id="agy-sess-park", text="done")

    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=router,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, agy_ok),
        sleep_fn=fake_sleep,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-9"))
    assert outcome.ok is True
    assert slept and slept[0] > 0
    assert resumed_ids == ["agy-sess-park"]


def test_bounded_on_fail_max_strictly_enforced(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "retry-cap",
            "entry": "build",
            "modules": {
                "verify": {"type": "exec", "cmd": "run-tests"},
                "repair": {"type": "exec", "cmd": "repair-tests"},
            },
            "flows": {
                "build": [
                    {"use": "verify", "on_fail": {"call": "repair", "max": 1}},
                ]
            },
        }
    )
    calls: list[str] = []

    async def always_red_verify(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "run-tests":
            return ExecResult(1, stderr="red")
        return ExecResult(0, stdout="repaired")

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=always_red_verify,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok is False
    assert "max=1 exhausted" in (outcome.error or "")
    # verify (1st fail) -> repair (1st & only allowed call) -> verify (2nd fail -> stop)
    assert calls == ["run-tests", "repair-tests", "run-tests"]


# ---- missing declared outputs fail the node (ADR-0001 P3)


def _exec_flow(outputs: list[str], on_fail: bool = False) -> WorkflowSpec:
    step: dict[str, Any] = {"use": "chk"}
    if on_fail:
        step["on_fail"] = {"call": "fix", "max": 1}
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "outs",
            "entry": "build",
            "modules": {
                "chk": {"type": "exec", "cmd": "chk", "outputs": outputs},
                "fix": {"type": "exec", "cmd": "fix"},
            },
            "flows": {"build": [step]},
        }
    )


def _run_exec(tmp_path: Path, wf: WorkflowSpec, stdout: str) -> tuple[Any, list[str]]:
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        return ExecResult(0, stdout=stdout)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    return asyncio.run(engine.run(only_task="TASK-1")), calls


def test_exec_node_missing_declared_output_fails(tmp_path: Path) -> None:
    outcome, _ = _run_exec(tmp_path, _exec_flow(["review.findings"]), "nothing here")
    assert outcome.ok is False
    assert "review.findings" in (outcome.error or "")
    journals = list((tmp_path / "runs").rglob("*.jsonl"))
    assert any(
        '"node_failed"' in p.read_text() and "review.findings" in p.read_text() for p in journals
    )


def test_missing_output_routes_through_on_fail(tmp_path: Path) -> None:
    _, calls = _run_exec(
        tmp_path, _exec_flow(["review.findings"], on_fail=True), '```json\n{"x": 1}\n```'
    )
    assert calls[:2] == ["chk", "fix"]


def test_empty_findings_list_is_clean_review(tmp_path: Path) -> None:
    outcome, _ = _run_exec(
        tmp_path, _exec_flow(["review.findings"]), '```json\n{"findings": []}\n```'
    )
    assert outcome.ok is True


def test_findings_not_a_list_or_bad_item_fails() -> None:
    import pytest

    from dopflow.engine import OutputError, extract_outputs

    for bad in (
        '{"findings": "none"}',
        '{"findings": [{"file": "a.py"}]}',
        '{"findings": {"body": "x"}}',
    ):
        with pytest.raises(OutputError, match="review.findings"):
            extract_outputs(f"```json\n{bad}\n```", ["review.findings"])
    with pytest.raises(OutputError):
        extract_outputs("", ["review.findings"])
    good = extract_outputs(
        '```json\n{"findings": [{"file": "a.py", "line": 3, "severity": "low", "body": "b"}]}\n```',
        ["review.findings"],
    )
    assert good["review.findings"][0]["body"] == "b"


def test_only_last_fenced_json_block_is_authoritative() -> None:
    import pytest

    from dopflow.engine import OutputError, extract_outputs

    text = '```json\n{"findings": [{"body": "quoted"}]}\n```\nthen\n```json\n{"findings": []}\n```'
    assert extract_outputs(text, ["review.findings"]) == {"review.findings": []}
    text = '```json\n{"findings": []}\n```\nthen\n```json\n{"other": 1}\n```'
    with pytest.raises(OutputError):
        extract_outputs(text, ["review.findings"])


# ---- agent-node output validation and nested fences


def _run_agent_node(tmp_path: Path, text: str) -> tuple[Any, Path]:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "agent-outs",
            "entry": "build",
            "modules": {
                "rev": {
                    "type": "agent",
                    "access": "read-only",
                    "prompt": "review {{task.id}}",
                    "outputs": ["review.findings"],
                }
            },
            "flows": {"build": [{"use": "rev"}]},
        }
    )

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="s1", text=text, tokens=123, cost_usd=0.5)

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, handler),
    )
    return asyncio.run(engine.run(only_task="TASK-1")), tmp_path / "runs"


def test_agent_node_missing_declared_output_fails(tmp_path: Path) -> None:
    outcome, runs = _run_agent_node(tmp_path, "looks fine to me")
    assert outcome.ok is False
    assert "review.findings" in (outcome.error or "")
    events = [
        json.loads(line)
        for p in runs.rglob("*.jsonl")
        for line in p.read_text().splitlines()
        if line.strip()
    ]
    failed = [e for e in events if e.get("event") == "node_failed"]
    assert failed
    assert "review.findings" in failed[0]["error"]
    assert failed[0]["tokens"] == 123
    assert failed[0]["cost_usd"] == 0.5


def test_agent_node_explicit_empty_findings_passes(tmp_path: Path) -> None:
    outcome, _ = _run_agent_node(tmp_path, '```json\n{"findings": []}\n```')
    assert outcome.ok is True


def test_extract_outputs_nested_fence_in_body() -> None:
    from dopflow.engine import extract_outputs

    text = (Path(__file__).parent / "fixtures" / "review-nested-fence.md").read_text()
    out = extract_outputs(text, ["review.findings"])
    assert len(out["review.findings"]) == 1
    crlf = extract_outputs(text.replace("\n", "\r\n"), ["review.findings"])
    assert len(crlf["review.findings"]) == 1
    empty = extract_outputs('```json\r\n{"findings": []}\r\n```\r\n', ["review.findings"])
    assert empty["review.findings"] == []


def _failure_wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "failure-ctx",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl [{{failure.node}}|{{failure.error}}]"},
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


def _run_failure(tmp_path: Path, gate_err: str) -> list[str]:
    cmds: list[str] = []
    state = {"gate": 0}

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        cmds.append(cmd)
        if cmd == "gate":
            state["gate"] += 1
            if state["gate"] == 1:
                return ExecResult(1, stderr=gate_err)
        return ExecResult(0)

    engine = StepEngine(
        _failure_wf(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    return cmds


def test_on_fail_target_sees_failure_and_first_attempt_does_not(tmp_path: Path) -> None:
    cmds = _run_failure(tmp_path, "boom")
    impls = [c for c in cmds if c.startswith("impl")]
    assert impls[0] == "impl [''|'']"
    assert "build/gate" in impls[1] and "boom" in impls[1]


def test_long_failure_error_is_tail_truncated_with_marker() -> None:
    from dopflow.engine import FAILURE_ERROR_MAX_CHARS, truncate_tail

    text = "A" * 10000 + "TAIL"
    out = truncate_tail(text)
    assert out.endswith("TAIL") and "truncated" in out
    assert len(out) < FAILURE_ERROR_MAX_CHARS + 200
    assert truncate_tail("short") == "short"


def test_failure_error_keeps_stdout_when_stderr_has_noise(tmp_path: Path) -> None:
    cmds: list[str] = []
    state = {"gate": 0}

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        cmds.append(cmd)
        if cmd == "gate":
            state["gate"] += 1
            if state["gate"] == 1:
                return ExecResult(1, stdout="FAILED test_x", stderr="uv warning")
        return ExecResult(0)

    engine = StepEngine(
        _failure_wf(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    retried = [c for c in cmds if c.startswith("impl")][1]
    assert "FAILED test_x" in retried and "uv warning" in retried


def test_failure_empty_after_on_findings_edge(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "failure-findings",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl [{{failure.node}}|{{failure.error}}]"},
                "gate": {"type": "exec", "cmd": "gate"},
                "rev": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "gate", "on_fail": {"goto": "impl", "max": 1}},
                    {"use": "rev", "on_findings": {"goto": "impl", "max": 1}},
                ]
            },
        }
    )
    cmds: list[str] = []
    state = {"gate": 0, "rev": 0}
    finding = {"severity": "low", "file": "a.py", "body": "x"}

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        cmds.append(cmd)
        if cmd == "gate":
            state["gate"] += 1
            if state["gate"] == 1:
                return ExecResult(1, stderr="boom")
        if cmd == "rev":
            state["rev"] += 1
            found = [finding] if state["rev"] == 1 else []
            return ExecResult(0, stdout="```json\n" + json.dumps({"review.findings": found}) + "\n```\n")
        return ExecResult(0)

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    impls = [c for c in cmds if c.startswith("impl")]
    assert len(impls) == 3
    assert "boom" in impls[1]
    assert impls[2] == "impl [''|'']"


def test_long_gate_error_reaches_retry_truncated(tmp_path: Path) -> None:
    from dopflow.engine import FAILURE_ERROR_MAX_CHARS

    cmds = _run_failure(tmp_path, "HEAD" + "x" * (FAILURE_ERROR_MAX_CHARS * 2) + "TAIL")
    retried = [c for c in cmds if c.startswith("impl")][1]
    assert "truncated" in retried and "TAIL" in retried and "HEAD" not in retried


def test_long_stderr_noise_does_not_hide_stdout_failure(tmp_path: Path) -> None:
    from dopflow.engine import FAILURE_ERROR_MAX_CHARS

    cmds: list[str] = []
    state = {"gate": 0}

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        cmds.append(cmd)
        if cmd == "gate":
            state["gate"] += 1
            if state["gate"] == 1:
                return ExecResult(
                    1, stdout="FAILED test_x", stderr="n" * (FAILURE_ERROR_MAX_CHARS * 2)
                )
        return ExecResult(0)

    engine = StepEngine(
        _failure_wf(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    assert "FAILED test_x" in [c for c in cmds if c.startswith("impl")][1]


def test_failure_is_offered_to_call_target_only_not_to_rerun_step(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "failure-call",
            "entry": "build",
            "modules": {
                "fix": {"type": "exec", "cmd": "fix [{{failure.error}}]"},
                "gate": {"type": "exec", "cmd": "gate [{{failure.error}}]"},
            },
            "flows": {"build": [{"use": "gate", "on_fail": {"call": "fix", "max": 1}}]},
        }
    )
    cmds: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        cmds.append(cmd)
        if cmd.startswith("gate") and len(cmds) == 1:
            return ExecResult(1, stderr="boom")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    assert cmds[1].startswith("fix [") and "boom" in cmds[1]
    assert cmds[2] == "gate ['']"


def _run_one_task(tmp_path: Path, reported_model: str | None) -> Path:
    wf = _basic_workflow()
    runs_dir = tmp_path / "runs"
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n  - id: TASK-1\n    title: Model test\n    status: ready\n    tier: standard\n",
        encoding="utf-8",
    )

    async def fake_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0, stdout="ok")

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        text = '{"review.findings": []}' if req.name != "impl" else "done"
        return SessionResult(ok=True, session_id=f"s-{req.name}", text=text, model=reported_model)

    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(_basic_policy()),
        tasks=FakeTaskProvider(yaml.safe_load(tasks_file.read_text(encoding="utf-8"))["tasks"]),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=fake_exec,
    )
    asyncio.run(engine.run(only_task="TASK-1"))
    return runs_dir


def test_journal_records_actual_model_and_keeps_requested(tmp_path: Path) -> None:
    runs_dir = _run_one_task(tmp_path, "real-model-9")
    journal = EventJournal(next(runs_dir.iterdir()))
    events = [e for e in journal.read_events() if getattr(e, "node_type", "") == "agent"]
    assert any(e.model == "gemini-4-neon-medium" for e in events)  # requested, unchanged
    completed = [e for e in journal.read_events() if e.event == "node_completed" and e.model]
    assert completed and all(e.model == "real-model-9" for e in completed)
    state = journal.reconstruct()
    rec = next(r for r in state.nodes.values() if r.harness)
    assert rec.actual_model == "real-model-9"
    assert rec.model != "real-model-9"
    out = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "200"})
    assert "real-model-9" in out.output


def test_unreported_model_is_absent_and_status_marks_requested(tmp_path: Path) -> None:
    runs_dir = _run_one_task(tmp_path, None)
    journal = EventJournal(next(runs_dir.iterdir()))
    raw = journal.events_path.read_text(encoding="utf-8")
    for line in raw.splitlines():
        d = json.loads(line)
        if d["event"] == "node_completed":
            assert "model" not in d
    out = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "200"})
    assert "(requested)" in out.output


def test_a_node_journals_the_reported_model_and_no_cost(tmp_path: Path) -> None:
    sessions = iter(range(100))

    async def no_cost(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        # a runner that reports tokens and its model but no dollar cost, one session id per session
        return SessionResult(
            ok=True,
            session_id=f"conv-{next(sessions)}",
            text='{"review.findings": []}',
            tokens=26030,
            cost_usd=None,
            model="gemini-4-neon-medium",
        )

    wf = _basic_workflow()
    runs_dir = tmp_path / "runs"
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n  - id: TASK-1\n    title: Agy test\n    status: ready\n    tier: standard\n", encoding="utf-8"
    )

    async def fake_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0, stdout="ok")

    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(_basic_policy()),
        tasks=FakeTaskProvider(yaml.safe_load(tasks_file.read_text(encoding="utf-8"))["tasks"]),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, no_cost),
        exec_runner=fake_exec,
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    run_dir = next(runs_dir.iterdir())
    completed = [
        json.loads(line)
        for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event"] == "node_completed" and json.loads(line).get("tokens")
    ]
    assert completed
    for ev in completed:
        assert ev["model"] == "gemini-4-neon-medium"
        assert "cost_usd" not in ev
    data = json.loads(CliRunner().invoke(app, ["report", "--runs-dir", str(runs_dir), "--json"]).output)
    assert data["cost_unknown_nodes"] == len({ev["node_id"] for ev in completed})
    assert data["cost_usd"] == 0.0 and data["tasks"][0]["cost_usd"]["nodes"] == {}


def test_resume_hands_journaled_session_totals_to_the_harness(tmp_path: Path) -> None:
    wf = _basic_workflow()
    pol = _basic_policy()
    runs_dir = tmp_path / "runs"
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n  - id: TASK-1\n    title: Totals\n    status: ready\n    tier: standard\n",
        encoding="utf-8",
    )

    async def fake_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0, stdout="ok")

    cumulative = iter([(1000, 400, 0.2045), (1080, 470, 0.2510)])
    impl_calls: list[SessionRequest] = []

    async def agy_handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        impl_calls.append(req)
        tokens, cached, cost = next(cumulative)
        # like the claude adapter: report this attempt's delta of the session-cumulative figures
        return SessionResult(
            ok=True,
            session_id="sess-A",
            text="implemented",
            tokens=tokens - req.prior_tokens,
            cached_tokens=cached - req.prior_cached_tokens,
            cost_usd=cost - req.prior_cost_usd,
        )

    rev_calls = 0

    async def claude_handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        nonlocal rev_calls
        rev_calls += 1
        if rev_calls == 1:
            raise RuntimeError("simulated process crash")  # after impl attempt 1 was journaled
        findings = '[{"severity": "high", "body": "x"}]' if rev_calls == 2 else "[]"
        return SessionResult(ok=True, session_id=f"cl-{rev_calls}", text=f'```json\n{{"review.findings": {findings}}}\n```')

    harnesses = {"agy": FakeHarness("agy", agy_handler), "claude": FakeHarness("claude", claude_handler)}

    tasks = FakeTaskProvider(yaml.safe_load(tasks_file.read_text(encoding="utf-8"))["tasks"])

    def make_engine() -> StepEngine:
        return StepEngine(
            wf,
            runs_dir=runs_dir,
            router=PolicyRouter(pol),
            tasks=tasks,
            workspace=FakeWorkspaceProvider(tmp_path),
            harness_factory=lambda name: harnesses[name],
            exec_runner=fake_exec,
        )

    try:
        asyncio.run(make_engine().run(only_task="TASK-1"))
    except RuntimeError as exc:
        assert "simulated process crash" in str(exc)
    outcome = asyncio.run(make_engine().run(only_task="TASK-1"))  # new engine, as after `dop resume`
    assert outcome.ok is True and outcome.resumed is True

    assert len(impl_calls) == 2
    assert impl_calls[0].resume_session_id is None
    assert (impl_calls[0].prior_tokens, impl_calls[0].prior_cost_usd) == (0, 0.0)
    assert impl_calls[1].resume_session_id == "sess-A"
    assert (impl_calls[1].prior_tokens, impl_calls[1].prior_cached_tokens) == (1000, 400)
    assert impl_calls[1].prior_cost_usd == 0.2045

    journals = [j for j in runs_dir.iterdir() if (j / "events.jsonl").exists()]
    events = [json.loads(ln) for ln in (journals[0] / "events.jsonl").read_text().splitlines() if ln]
    impl = [e for e in events if e["event"] == "node_completed" and e["node_id"].endswith("impl")]
    assert [e["tokens"] for e in impl] == [1000, 80]
    assert [e["cached_tokens"] for e in impl] == [400, 70]
    assert abs(impl[1]["cost_usd"] - 0.0465) < 1e-9
    state = EventJournal(journals[0]).reconstruct()
    assert abs(state.total_cost_usd - 0.2510) < 1e-9


def test_render_template_renders_lists_and_objects_as_json() -> None:
    import shlex

    from dopflow.engine import render_template

    ctx = {"history": {"review": {"findings": [{"attempt": 1, "value": ["it's"]}]}}, "n": 3}
    text = render_template("{{history.review.findings}} {{n}}", ctx)
    assert text == '[{"attempt": 1, "value": ["it\'s"]}] 3'
    quoted = render_template("echo {{history.review.findings}}", ctx, quote=shlex.quote)
    assert shlex.split(quoted) == ["echo", '[{"attempt": 1, "value": ["it\'s"]}]']


def test_exec_template_sees_history_of_review_attempts(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
                "show": {"type": "exec", "cmd": "echo {{history.review.findings}}"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "review", "on_findings": {"goto": "impl", "max": 1}},
                    {"use": "show"},
                ]
            },
        }
    )
    calls: list[str] = []
    finding = {"severity": "high", "file": "a.py", "body": "s"}
    reviews = [[finding], []]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "rev":
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": reviews.pop(0)}) + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    echo = [c for c in calls if c.startswith("echo")][-1]
    import shlex

    history = json.loads(shlex.split(echo)[1])
    assert [e["attempt"] for e in history] == [1, 2]
    assert [len(e["value"]) for e in history] == [1, 0]


def test_history_survives_dop_resume(tmp_path: Path) -> None:
    import shlex

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
                "show": {"type": "exec", "cmd": "echo {{history.review.findings}}"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "review", "on_findings": {"goto": "impl", "max": 1}},
                    {"use": "show"},
                ]
            },
        }
    )
    calls: list[str] = []
    finding = {"severity": "high", "file": "a.py", "body": "s"}
    reviews = [[finding], []]
    crash = [True]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "rev" and calls.count("rev") == 1 and crash[0]:
            crash[0] = False
            raise RuntimeError("simulated process crash")  # second review, after review 1 was journaled
        calls.append(cmd)
        if cmd == "rev":
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": reviews.pop(0)}) + "\n```")
        return ExecResult(0)

    def make_engine() -> StepEngine:
        return StepEngine(
            wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
        )

    try:
        asyncio.run(make_engine().run(only_task="TASK-1"))
    except RuntimeError as exc:
        assert "simulated process crash" in str(exc)
    outcome = asyncio.run(make_engine().run(only_task="TASK-1"))
    assert outcome.ok and outcome.resumed, outcome.error
    echo = [c for c in calls if c.startswith("echo")][-1]
    history = json.loads(shlex.split(echo)[1])
    assert [e["attempt"] for e in history] == [1, 2]
    assert [len(e["value"]) for e in history] == [1, 0]


def test_resume_takes_a_journaled_edge_once(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "review", "on_findings": {"goto": "impl", "max": 1}},
                ]
            },
        }
    )
    finding = {"severity": "high", "file": "a.py", "body": "s"}
    reviews = [[finding], []]
    calls: list[str] = []
    crash = [True]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "impl" and calls.count("impl") == 1 and crash[0]:
            crash[0] = False
            raise RuntimeError("simulated process crash")  # second impl, after the edge
        calls.append(cmd)
        if cmd == "rev":
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": reviews.pop(0)}) + "\n```")
        return ExecResult(0)

    def make_engine() -> StepEngine:
        return StepEngine(
            wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
        )

    try:
        asyncio.run(make_engine().run(only_task="TASK-1"))
    except RuntimeError as exc:
        assert "simulated process crash" in str(exc)
    run_dir = next((tmp_path / "runs").iterdir())
    journal = EventJournal(run_dir)
    raw_lines = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines() if line.strip()]
    assert [e["event"] for e in raw_lines].count("edge_taken") == 1
    assert "transition_taken" not in [e["event"] for e in raw_lines]

    outcome = asyncio.run(make_engine().run(only_task="TASK-1"))
    assert outcome.ok and outcome.resumed, outcome.error
    assert calls == ["impl", "rev", "impl", "rev"]
    taken = [e for e in journal.read_events() if e.event == "edge_taken"]
    assert [(e.edge, e.count) for e in taken] == [("on_findings", 1)]


def test_resume_replays_legacy_transition_taken_fixture_journal(tmp_path: Path) -> None:
    from dopflow.journal import EdgeTakenEvent, build_replay_log, reconstruct_state

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "review", "on_findings": {"goto": "impl", "max": 2}},
                ]
            },
        }
    )
    run_dir = tmp_path / "runs" / "20260101-0000-leg1"
    run_dir.mkdir(parents=True)
    finding = {"severity": "high", "file": "a.py", "body": "s"}
    fixture_events = [
        {"ts": "2026-01-01T00:00:01Z", "event": "run_started", "run_id": "20260101-0000-leg1", "workflow": "t", "entry": "build", "only_task": "TASK-1"},
        {"ts": "2026-01-01T00:00:02Z", "event": "node_started", "node_id": "build/impl", "flow": "build", "step_id": "impl", "module": "impl", "node_type": "exec", "task_id": "TASK-1", "attempt": 1},
        {"ts": "2026-01-01T00:00:03Z", "event": "node_completed", "node_id": "build/impl", "task_id": "TASK-1", "duration_ms": 10},
        {"ts": "2026-01-01T00:00:04Z", "event": "node_started", "node_id": "build/review", "flow": "build", "step_id": "review", "module": "review", "node_type": "exec", "task_id": "TASK-1", "attempt": 1},
        {"ts": "2026-01-01T00:00:05Z", "event": "node_completed", "node_id": "build/review", "task_id": "TASK-1", "duration_ms": 10, "outputs": {"review.findings": [finding]}},
        {"ts": "2026-01-01T00:00:06Z", "event": "transition_taken", "node_id": "build/review", "task_id": "TASK-1", "flow": "build", "step_id": "review", "edge": "on_findings", "target": "impl", "count": 1},
    ]
    (run_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in fixture_events) + "\n")

    journal = EventJournal(run_dir)
    events = journal.read_events()
    taken = [e for e in events if isinstance(e, EdgeTakenEvent)]
    assert len(taken) == 1 and taken[0].event == "edge_taken" and taken[0].count == 1
    assert reconstruct_state(events).edge_counts == {"TASK-1::build/review:on_findings": 1}
    assert build_replay_log(events).edge_counts == {"TASK-1::build/review:on_findings": 1}

    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "rev":
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": []}) + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok and outcome.resumed, outcome.error
    assert calls == ["impl", "rev"]
    assert [e for e in journal.read_events() if isinstance(e, EdgeTakenEvent)] == taken


def test_resumed_run_duration_sums_its_segments(tmp_path: Path) -> None:
    from datetime import datetime, timedelta

    from dopflow.journal import RunCompletedEvent

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {"a": {"type": "exec", "cmd": "a"}, "b": {"type": "exec", "cmd": "b"}},
            "flows": {"build": [{"use": "a"}, {"use": "b"}]},
        }
    )
    crash = [True]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "b" and crash[0]:
            crash[0] = False
            raise RuntimeError("simulated process crash")
        return ExecResult(0)

    def make_engine() -> StepEngine:
        return StepEngine(
            wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
        )

    with pytest.raises(RuntimeError):
        asyncio.run(make_engine().run(only_task="TASK-1"))
    # the interrupted first segment: started an hour ago, its last event 10 minutes later
    (events_path,) = (tmp_path / "runs").glob("*/events.jsonl")
    lines = [json.loads(line) for line in events_path.read_text().splitlines()]
    base = datetime.now(UTC) - timedelta(hours=1)
    for i, ev in enumerate(lines):
        ev["ts"] = (base + timedelta(minutes=10) * (i == len(lines) - 1)).isoformat().replace("+00:00", "Z")
    events_path.write_text("".join(json.dumps(ev) + "\n" for ev in lines))

    outcome = asyncio.run(make_engine().run(only_task="TASK-1"))

    assert outcome.ok and outcome.resumed
    completed = [ev for ev in EventJournal(events_path.parent).read_events() if isinstance(ev, RunCompletedEvent)]
    assert 600_000 <= completed[-1].duration_ms < 660_000
