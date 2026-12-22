"""Every agent node attempt writes its rendered prompt to `artifacts/prompt-<flow>_<node>-<attempt>.md`
before the session starts, and `dop report` lists the prompt file per attempt."""

import asyncio
import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent, SessionBoundEvent
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult, Task
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

runner = CliRunner()


class _FakeTasks:
    name = "fake"

    def __init__(self, task: Task) -> None:
        self._task = task

    def list_ready(self, **kwargs: Any) -> list[Task]:
        return [self._task]

    def get_task(self, task_id: str) -> Task:
        return self._task

    def set_status(self, task_id: str, status: str, **kwargs: Any) -> None:
        pass

    def add_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def remove_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def add_comment(self, task_id: str, body: str) -> None:
        pass


class _RecordingHarness:
    """Fake harness that checks the prompt file on disk before running and records `req.prompt`."""

    supports_subagents = False

    def __init__(self, name: str, respond: Any) -> None:
        self.name = name
        self._respond = respond
        self.calls: list[dict[str, Any]] = []

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        assert req.artifacts_dir is not None
        existing = {p.name: p.read_text(encoding="utf-8") for p in req.artifacts_dir.glob("prompt-*.md")}
        self.calls.append({"req": req, "prompt": req.prompt, "files_at_start": existing})
        return self._respond(req, len(self.calls))

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _task() -> Task:
    return Task(id="TASK-41", title="Clarified title", description="Do the thing\nwith unicode: —", tier="standard")


def _review_workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "prompt-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {
                    "type": "agent",
                    "access": "worktree-write",
                    "prompt": "Task {{task.id}}: {{task.title}}\n{{task.description}}\nFindings: {{review.findings}}\n",
                },
                "check": {"type": "exec", "cmd": "true"},
                "review": {
                    "type": "agent",
                    "access": "read-only",
                    "prompt": "Review {{task.id}}",
                    "outputs": ["review.findings"],
                },
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "check"},
                    {"use": "review", "on_findings": {"goto": "impl", "max": 2}},
                ]
            },
        }
    )


async def _ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
    return ExecResult(0)


def test_agent_writes_rendered_prompt_before_session_starts_and_matches_harness(tmp_path: Path) -> None:
    wf = _review_workflow()
    harness = _RecordingHarness(
        "claude",
        lambda req, n: SessionResult(
            ok=True,
            session_id=f"s-{n}",
            text='```json\n{"review.findings": []}\n```' if req.name.startswith("review") else "ok",
        ),
    )
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_FakeTasks(_task()),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harness,
        exec_runner=_ok_exec,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error

    run_dir = outcome.events_path.parent
    impl_file = run_dir / "artifacts" / "prompt-build_impl-1.md"
    review_file = run_dir / "artifacts" / "prompt-build_review-1.md"
    assert impl_file.is_file()
    assert review_file.is_file()
    assert not (run_dir / "artifacts" / "prompt-build_check-1.md").exists()

    # Written before each session started, and byte-for-byte equal to the prompt handed to the harness.
    assert harness.calls[0]["files_at_start"]["prompt-build_impl-1.md"] == harness.calls[0]["prompt"]
    assert harness.calls[1]["files_at_start"]["prompt-build_review-1.md"] == harness.calls[1]["prompt"]
    assert impl_file.read_text(encoding="utf-8") == harness.calls[0]["prompt"]
    assert review_file.read_text(encoding="utf-8") == harness.calls[1]["prompt"]
    assert "Task TASK-41: Clarified title\nDo the thing\nwith unicode: —" in impl_file.read_text(encoding="utf-8")


def test_retry_writes_prompt_for_each_attempt(tmp_path: Path) -> None:
    wf = _review_workflow()
    review_calls = 0

    def respond(req: SessionRequest, n: int) -> SessionResult:
        nonlocal review_calls
        if req.name.startswith("review"):
            review_calls += 1
            findings = [{"file": "a.py", "line": 7, "severity": "high", "body": "fix bug"}] if review_calls == 1 else []
            return SessionResult(ok=True, session_id=f"s-{n}", text=f"```json\n{json.dumps({'review.findings': findings})}\n```")
        return SessionResult(ok=True, session_id=f"s-{n}", text="done")

    harness = _RecordingHarness("claude", respond)
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_FakeTasks(_task()),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harness,
        exec_runner=_ok_exec,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error

    run_dir = outcome.events_path.parent
    expected = [
        ("prompt-build_impl-1.md", harness.calls[0]),
        ("prompt-build_review-1.md", harness.calls[1]),
        ("prompt-build_impl-2.md", harness.calls[2]),
        ("prompt-build_review-2.md", harness.calls[3]),
    ]
    for filename, call in expected:
        path = run_dir / "artifacts" / filename
        assert path.is_file()
        assert call["files_at_start"][filename] == call["prompt"]
        assert path.read_text(encoding="utf-8") == call["prompt"]

    # Second impl attempt saw the finding from round 1; first did not.
    assert "fix bug" not in (run_dir / "artifacts" / "prompt-build_impl-1.md").read_text(encoding="utf-8")
    assert "fix bug" in (run_dir / "artifacts" / "prompt-build_impl-2.md").read_text(encoding="utf-8")


def test_resume_writes_prompt_before_session_starts(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "resume-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "agent", "access": "worktree-write", "prompt": "Implement {{task.id}}"},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "p-claude": {"harness": "claude", "models": {"task": "opus"}},
                "p-agy": {"harness": "agy", "models": {"task": "gemini"}},
            },
            "routes": {"task:standard": ["p-claude", "p-agy"]},
        }
    )
    runs_dir = tmp_path / "runs"
    run_id = "20260101T000000Z-resumep1"
    run_dir = runs_dir / run_id
    j = EventJournal(run_dir)
    j.append(RunStartedEvent(run_id=run_id, workflow="resume-wf", entry="build", only_task="TASK-41"))
    j.append(
        NodeStartedEvent(
            node_id="build/impl",
            flow="build",
            step_id="impl",
            module="impl",
            node_type="agent",
            task_id="TASK-41",
            attempt=1,
            account="p-claude",
            harness="claude",
            model="opus",
            log_path=str(run_dir / "logs" / "build_impl-1.jsonl"),
        )
    )
    j.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-41", session_id="s-old"))

    harness = _RecordingHarness("agy", lambda req, n: SessionResult(ok=True, session_id="s-new", text="ok"))
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(policy),
        tasks=_FakeTasks(_task()),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harness,
        harness_override="agy",
        on_harness_switch="takeover",
    )
    outcome = asyncio.run(engine.run(only_task="TASK-41", run_id=run_id))
    assert outcome.ok, outcome.error

    prompt_file = run_dir / "artifacts" / "prompt-build_impl-1.md"
    assert prompt_file.is_file()
    assert harness.calls[0]["files_at_start"]["prompt-build_impl-1.md"] == harness.calls[0]["prompt"]
    assert prompt_file.read_text(encoding="utf-8") == harness.calls[0]["prompt"]
    assert "[dopflow handover:" in prompt_file.read_text(encoding="utf-8")


def test_sticky_resume_writes_prompt_before_session_starts(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "sticky-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "agent", "access": "worktree-write", "prompt": "Implement {{task.id}}"},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    policy = PolicySpec.model_validate(
        {
            "accounts": {"p-claude": {"harness": "claude", "models": {"task": "opus"}}},
            "routes": {"task:standard": ["p-claude"]},
        }
    )
    runs_dir = tmp_path / "runs"
    run_id = "20260101T000000Z-stickyp1"
    run_dir = runs_dir / run_id
    j = EventJournal(run_dir)
    j.append(RunStartedEvent(run_id=run_id, workflow="sticky-wf", entry="build", only_task="TASK-41"))
    j.append(
        NodeStartedEvent(
            node_id="build/impl",
            flow="build",
            step_id="impl",
            module="impl",
            node_type="agent",
            task_id="TASK-41",
            attempt=1,
            account="p-claude",
            harness="claude",
            model="opus",
            log_path=str(run_dir / "logs" / "build_impl-1.jsonl"),
        )
    )
    j.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-41", session_id="s-old"))

    harness = _RecordingHarness("claude", lambda req, n: SessionResult(ok=True, session_id="s-old", text="ok"))
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(policy),
        tasks=_FakeTasks(_task()),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harness,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-41", run_id=run_id))
    assert outcome.ok, outcome.error

    prompt_file = run_dir / "artifacts" / "prompt-build_impl-1.md"
    assert prompt_file.is_file()
    assert harness.calls[0]["files_at_start"]["prompt-build_impl-1.md"] == harness.calls[0]["prompt"]
    assert prompt_file.read_text(encoding="utf-8") == "Implement TASK-41"


def test_report_json_lists_prompt_file_per_attempt(tmp_path: Path) -> None:
    wf = _review_workflow()
    review_calls = 0

    def respond(req: SessionRequest, n: int) -> SessionResult:
        nonlocal review_calls
        if req.name.startswith("review"):
            review_calls += 1
            findings = [{"file": "a.py", "line": 1, "severity": "high", "body": "fix"}] if review_calls == 1 else []
            return SessionResult(ok=True, session_id=f"s-{n}", text=f"```json\n{json.dumps({'review.findings': findings})}\n```")
        return SessionResult(ok=True, session_id=f"s-{n}", text="done")

    runs_dir = tmp_path / "runs"
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        tasks=_FakeTasks(_task()),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: _RecordingHarness(name, respond),
        exec_runner=_ok_exec,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error

    res = runner.invoke(app, ["report", outcome.run_id, "--runs-dir", str(runs_dir), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    attempts = data["tasks"][0]["duration_ms"]["attempts"]
    assert [(a["node"], a["attempt"], a["prompt_path"]) for a in attempts] == [
        ("build/impl", 1, "artifacts/prompt-build_impl-1.md"),
        ("build/check", 1, None),
        ("build/review", 1, "artifacts/prompt-build_review-1.md"),
        ("build/impl", 2, "artifacts/prompt-build_impl-2.md"),
        ("build/check", 2, None),
        ("build/review", 2, "artifacts/prompt-build_review-2.md"),
    ]
    run_dir = outcome.events_path.parent
    for a in attempts:
        if a["prompt_path"] is not None:
            assert (run_dir / a["prompt_path"]).is_file()

    text = runner.invoke(app, ["report", outcome.run_id, "--runs-dir", str(runs_dir)])
    assert text.exit_code == 0, text.output
    assert "artifacts/prompt-build_impl-1.md" in text.output
    assert "artifacts/prompt-build_review-2.md" in text.output


def test_resumed_node_keeps_both_prompt_files_and_reports_both(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "resume-both-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "agent", "access": "worktree-write", "prompt": "Task {{task.id}}: {{task.title}}"},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "p-claude": {"harness": "claude", "models": {"task": "opus"}},
                "p-agy": {"harness": "agy", "models": {"task": "gemini"}},
            },
            "routes": {"task:standard": ["p-claude", "p-agy"]},
        }
    )
    runs_dir = tmp_path / "runs"

    class _InterruptError(RuntimeError):
        pass

    # First run writes attempt 1 prompt, then is interrupted mid-session (before terminal event).
    first_harness = _RecordingHarness("claude", lambda req, n: (_ for _ in ()).throw(_InterruptError("crash")))
    first_engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(policy),
        tasks=_FakeTasks(Task(id="TASK-41", title="Before edit", tier="standard")),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: first_harness,
    )
    try:
        asyncio.run(first_engine.run(only_task="TASK-41"))
    except _InterruptError:
        pass

    run_dirs = list(runs_dir.iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    run_id = run_dir.name
    first_prompt_file = run_dir / "artifacts" / "prompt-build_impl-1.md"
    assert first_prompt_file.read_text(encoding="utf-8") == "Task TASK-41: Before edit"

    # Resume after a board edit and harness takeover: must keep the first prompt file intact.
    second_harness = _RecordingHarness("agy", lambda req, n: SessionResult(ok=True, session_id="s-2", text="done"))
    second_engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(policy),
        tasks=_FakeTasks(Task(id="TASK-41", title="After edit", tier="standard")),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: second_harness,
        harness_override="agy",
        on_harness_switch="takeover",
    )
    outcome = asyncio.run(second_engine.run(only_task="TASK-41", run_id=run_id))
    assert outcome.ok, outcome.error

    second_prompt_file = run_dir / "artifacts" / "prompt-build_impl-1.r1.md"
    assert first_prompt_file.read_text(encoding="utf-8") == "Task TASK-41: Before edit"
    assert second_prompt_file.is_file()
    assert second_prompt_file.read_text(encoding="utf-8") == second_harness.calls[0]["prompt"]
    assert second_harness.calls[0]["files_at_start"]["prompt-build_impl-1.r1.md"] == second_harness.calls[0]["prompt"]
    assert "Task TASK-41: After edit" in second_prompt_file.read_text(encoding="utf-8")
    assert "[dopflow handover:" in second_prompt_file.read_text(encoding="utf-8")

    res = runner.invoke(app, ["report", run_id, "--runs-dir", str(runs_dir), "--json"])
    assert res.exit_code == 0, res.output
    attempts = json.loads(res.output)["tasks"][0]["duration_ms"]["attempts"]
    assert [(a["node"], a["attempt"], a["prompt_path"]) for a in attempts] == [
        ("build/impl", 1, "artifacts/prompt-build_impl-1.md"),
        ("build/impl", 1, "artifacts/prompt-build_impl-1.r1.md"),
    ]


def test_resume_failed_fresh_retry_keeps_both_prompt_files(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "resume-failed-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "agent", "access": "worktree-write", "prompt": "Implement {{task.id}}"},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    policy = PolicySpec.model_validate(
        {
            "accounts": {"p-claude": {"harness": "claude", "models": {"task": "opus"}}},
            "routes": {"task:standard": ["p-claude"]},
        }
    )
    runs_dir = tmp_path / "runs"
    run_id = "20260101T000000Z-rfail001"
    run_dir = runs_dir / run_id
    j = EventJournal(run_dir)
    j.append(RunStartedEvent(run_id=run_id, workflow="resume-failed-wf", entry="build", only_task="TASK-41"))
    j.append(
        NodeStartedEvent(
            node_id="build/impl",
            flow="build",
            step_id="impl",
            module="impl",
            node_type="agent",
            task_id="TASK-41",
            attempt=1,
            account="p-claude",
            harness="claude",
            model="opus",
            log_path=str(run_dir / "logs" / "build_impl-1.jsonl"),
        )
    )
    j.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-41", session_id="s-missing"))

    def respond(req: SessionRequest, n: int) -> SessionResult:
        if n == 1:
            return SessionResult(ok=False, resume_failed=True, error="session not found")
        return SessionResult(ok=True, session_id="s-fresh", text="ok")

    harness = _RecordingHarness("claude", respond)
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=PolicyRouter(policy),
        tasks=_FakeTasks(_task()),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harness,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-41", run_id=run_id))
    assert outcome.ok, outcome.error

    first_file = run_dir / "artifacts" / "prompt-build_impl-1.md"
    retry_file = run_dir / "artifacts" / "prompt-build_impl-1.r1.md"
    assert first_file.read_text(encoding="utf-8") == harness.calls[0]["prompt"] == "Implement TASK-41"
    assert retry_file.read_text(encoding="utf-8") == harness.calls[1]["prompt"]
    assert "[dopflow handover: previous session id not found]" in retry_file.read_text(encoding="utf-8")

    res = runner.invoke(app, ["report", run_id, "--runs-dir", str(runs_dir), "--json"])
    assert res.exit_code == 0, res.output
    attempts = json.loads(res.output)["tasks"][0]["duration_ms"]["attempts"]
    assert [a["prompt_path"] for a in attempts] == [
        None,
        "artifacts/prompt-build_impl-1.md",
        "artifacts/prompt-build_impl-1.r1.md",
    ]
