"""`tasks.comments`: a board comment per attempt of a configured node, and one note summarizing
the run, posted only through a provider that declares `can_comment`."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_task_transitions import FakeTasks
from typer.testing import CliRunner

import dopflow.cli
import dopflow.plugins
from dopflow.cli import app
from dopflow.engine import ExecResult, RunOutcome, StepEngine
from dopflow.journal import AttemptCommentEvent, EventJournal, NodeStartedEvent, RunSummaryNoteEvent
from dopflow.protocols import SessionRequest, SessionResult, Workspace
from dopflow.report import _agent_ranges, _agent_text
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

TEMPLATE = "{{output.implement.summary}}"


def _wf(comments: list[dict[str, Any]] | None = None, step: dict[str, Any] | None = None) -> WorkflowSpec:
    tasks: dict[str, Any] = {"provider": "yaml"}
    if comments is not None:
        tasks["comments"] = comments
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "tasks": tasks,
            "modules": {
                "implement": {
                    "type": "agent",
                    "prompt": "implement",
                    "outputs": [{"name": "implement.summary", "optional": True}],
                },
                "gate": {"type": "exec", "cmd": "gate"},
                "review": {"type": "agent", "prompt": "review", "outputs": ["review.findings", "review.criteria"]},
                "commit": {"type": "exec", "cmd": "commit"},
            },
            "flows": {
                "build": [
                    step or {"use": "implement"},
                    {"use": "gate", "on_fail": {"goto": (step or {}).get("id", "implement"), "max": 1}},
                    {"use": "review"},
                    {"use": "commit"},
                ]
            },
        }
    )


class HeadWorkspace(FakeWorkspaceProvider):
    """A directory workspace whose HEAD moves when the commit node runs."""

    sha: str | None = None

    def head(self, ws: Workspace) -> str | None:
        return self.sha


class Harness:
    name = "claude"
    supports_subagents = False

    def __init__(self, summaries: list[str | None]) -> None:
        self.summaries = list(summaries)
        self.calls = 0

    async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
        self.calls += 1
        out = Path(req.env["DOP_OUTPUT_DIR"])
        if req.prompt == "implement":
            summary = self.summaries.pop(0)
            if summary is not None:
                (out / "implement.summary.json").write_text(json.dumps(summary), encoding="utf-8")
            # a runner that reports no dollar cost: the node's cost is unknown
            return SessionResult(ok=True, session_id=f"impl-{self.calls}", cost_usd=None)
        findings = [{"severity": "low", "body": "nit"}, {"severity": "high", "body": "bug"}]
        (out / "review.findings.json").write_text(json.dumps(findings), encoding="utf-8")
        (out / "review.criteria.json").write_text(
            json.dumps([{"kind": "ac", "index": 1, "met": True}]), encoding="utf-8"
        )
        return SessionResult(ok=True, session_id=f"rev-{self.calls}", cost_usd=0.25)

    def read_usage(self, bucket: str | None = None) -> None:
        return None


def _engine(
    tmp_path: Path,
    wf: WorkflowSpec,
    tasks: FakeTasks,
    harness: Harness,
    crash_at: list[str],
    router: PolicyRouter | None = None,
) -> StepEngine:
    workspace = HeadWorkspace(tmp_path)
    gate_runs = 0

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        nonlocal gate_runs
        if cmd in crash_at:
            raise KeyboardInterrupt
        if cmd == "gate":
            gate_runs += 1
            return ExecResult(1 if gate_runs == 1 else 0, stderr="red")
        if cmd == "commit":
            workspace.sha = "c0ffee" * 6 + "abcd"
        return ExecResult(0)

    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=workspace,
        exec_runner=runner,
        harness_factory=lambda name: harness,
        router=router,
    )


def _run(
    tmp_path: Path, wf: WorkflowSpec, tasks: FakeTasks, summaries: list[str | None], crash_at: list[str] | None = None
) -> RunOutcome:
    engine = _engine(tmp_path, wf, tasks, Harness(summaries), crash_at or [])
    return asyncio.run(engine.run(only_task="TASK-1"))


def _comments(tasks: FakeTasks) -> list[str]:
    return [w[1] for w in tasks.writes if w[0] == "comment"]


def _attempt_comments(tasks: FakeTasks) -> list[str]:
    return [c for c in _comments(tasks) if "step comment" in c]


def _summary_notes(tasks: FakeTasks) -> list[str]:
    return [c for c in _comments(tasks) if "step comment" not in c]


def test_each_attempt_of_the_configured_node_posts_one_marked_comment(tmp_path: Path) -> None:
    tasks = FakeTasks()
    out = _run(tmp_path, _wf([{"node": "implement", "template": TEMPLATE}]), tasks, ["first try", "fixed the gate"])
    assert out.ok, out.error
    posted = _attempt_comments(tasks)
    assert posted == [
        (
            f"dopflow run {out.run_id} · implement attempt 1 · claude/default · step comment:\n\n> first try"
            f"\n\nFull output: `dop audit {out.run_id}/TASK-1/implement#1`"
        ),
        (
            f"dopflow run {out.run_id} · implement attempt 2 · claude/default · step comment:"
            f"\n\n> fixed the gate\n\nFull output: `dop audit {out.run_id}/TASK-1/implement#2`"
        ),
    ]
    events = EventJournal(out.events_path.parent).read_events()
    assert [(e.node_id, e.attempt, e.ok) for e in events if isinstance(e, AttemptCommentEvent)] == [
        ("build/implement", 1, True),
        ("build/implement", 2, True),
    ]


def test_without_the_setting_or_the_capability_nothing_is_posted(tmp_path: Path) -> None:
    unset = FakeTasks()
    out = _run(tmp_path / "a", _wf(), unset, ["s", "s"])
    assert out.ok, out.error
    assert _comments(unset) == []
    events = EventJournal(out.events_path.parent).read_events()
    assert not any(isinstance(e, AttemptCommentEvent | RunSummaryNoteEvent) for e in events)

    mute = FakeTasks()
    mute.capabilities = {"can_check_criteria"}
    out = _run(tmp_path / "b", _wf([{"node": "implement", "template": TEMPLATE}]), mute, ["s", "s"])
    assert out.ok, out.error
    assert _comments(mute) == []


def test_an_empty_rendering_posts_nothing(tmp_path: Path) -> None:
    tasks = FakeTasks()
    out = _run(tmp_path, _wf([{"node": "implement", "template": TEMPLATE}]), tasks, [None, "  "])
    assert out.ok, out.error
    assert _attempt_comments(tasks) == []
    events = EventJournal(out.events_path.parent).read_events()
    assert not any(isinstance(e, AttemptCommentEvent) for e in events)


def test_a_resumed_run_posts_journaled_comments_and_the_summary_once(tmp_path: Path) -> None:
    wf = _wf([{"node": "implement", "template": TEMPLATE}])
    tasks = FakeTasks()
    harness = Harness(["first try", "fixed the gate"])
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(_engine(tmp_path, wf, tasks, harness, ["commit"]).run(only_task="TASK-1"))
    assert len(_attempt_comments(tasks)) == 2
    assert _summary_notes(tasks) == []
    out = asyncio.run(_engine(tmp_path, wf, tasks, harness, []).run(only_task="TASK-1"))
    assert out.resumed and out.ok, out.error
    assert len(_attempt_comments(tasks)) == 2
    assert len(_summary_notes(tasks)) == 1


def test_a_journaled_attempt_whose_comment_a_stop_skipped_posts_it_on_resume(tmp_path: Path) -> None:
    wf = _wf([{"node": "implement", "template": TEMPLATE}])
    tasks = FakeTasks()

    def stop(task_id: str, body: str) -> None:
        raise KeyboardInterrupt

    tasks.add_comment = stop  # type: ignore[method-assign]
    harness = Harness(["first try", "fixed the gate"])
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(_engine(tmp_path, wf, tasks, harness, []).run(only_task="TASK-1"))
    del tasks.add_comment
    out = asyncio.run(_engine(tmp_path, wf, tasks, harness, []).run(only_task="TASK-1"))
    assert out.resumed and out.ok, out.error
    assert [c.splitlines()[0] for c in _attempt_comments(tasks)] == [
        f"dopflow run {out.run_id} · implement attempt 1 · claude/default · step comment:",
        f"dopflow run {out.run_id} · implement attempt 2 · claude/default · step comment:",
    ]


def test_a_failing_comment_write_keeps_the_run_ok(tmp_path: Path) -> None:
    tasks = FakeTasks()

    def boom(task_id: str, body: str) -> None:
        raise RuntimeError("board down")

    tasks.add_comment = boom  # type: ignore[method-assign]
    out = _run(tmp_path, _wf([{"node": "implement", "template": TEMPLATE}]), tasks, ["a", "b"])
    assert out.ok, out.error
    events = EventJournal(out.events_path.parent).read_events()
    assert [e.error for e in events if isinstance(e, AttemptCommentEvent)] == ["board down", "board down"]
    assert [e.ok for e in events if isinstance(e, RunSummaryNoteEvent)] == [False]


def test_the_run_ends_with_one_note_summarizing_it(tmp_path: Path) -> None:
    tasks = FakeTasks()
    out = _run(tmp_path, _wf([{"node": "implement", "template": TEMPLATE}]), tasks, ["a", "b"])
    assert out.ok, out.error
    [note] = _summary_notes(tasks)
    lines = note.splitlines()
    assert lines[0].startswith(f"dopflow run {out.run_id} completed · ") and lines[0].endswith("s")
    assert "cost $0.2500 (+1 nodes of unknown cost); unknown cost: build/implement" in note
    assert "review rounds: 1" in note
    assert f"- review.findings #1 (build/review attempt 1, run {out.run_id}): 2 findings (high=1 medium=0 low=1)" in note
    assert "criteria checked: ac #1" in note
    assert (
        f"agents:\n- build/implement attempts 1-2 (run {out.run_id}): claude/default\n"
        f"- build/review attempt 1 (run {out.run_id}): claude/default\n"
    ) in note
    assert "commit: c0ffeec0ffee" in note
    events = EventJournal(out.events_path.parent).read_events()
    assert [e.ok for e in events if isinstance(e, RunSummaryNoteEvent)] == [True]


def test_the_notes_name_harness_model_effort_and_account_of_each_agent_node(tmp_path: Path) -> None:
    policy = PolicySpec.model_validate(
        {
            "accounts": {"claude-sub": {"harness": "claude", "models": {"task": "claude-sonnet-5-5-medium"}}},
            "routes": {"task": ["claude-sub"]},
        }
    )
    wf = _wf([{"node": "implement", "template": TEMPLATE}])
    for mod in ("implement", "review"):
        wf.modules[mod].requires = "llm(task)"
    tasks = FakeTasks()
    engine = _engine(tmp_path, wf, tasks, Harness(["a", "b"]), [], router=PolicyRouter(policy))
    out = asyncio.run(engine.run(only_task="TASK-1"))
    assert out.ok, out.error
    started = [e for e in EventJournal(out.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]
    impl = next(e for e in started if e.node_id == "build/implement")
    assert (impl.harness, impl.model, impl.effort, impl.account) == ("claude", "claude-sonnet-5-5", "medium", "claude-sub")
    route = "claude/claude-sonnet-5-5-medium via claude-sub"
    assert [c.splitlines()[0] for c in _attempt_comments(tasks)] == [
        f"dopflow run {out.run_id} · implement attempt 1 · {route} · step comment:",
        f"dopflow run {out.run_id} · implement attempt 2 · {route} · step comment:",
    ]
    [note] = _summary_notes(tasks)
    assert (
        f"agents:\n- build/implement attempts 1-2 (run {out.run_id}): {route}\n"
        f"- build/review attempt 1 (run {out.run_id}): {route}\n"
    ) in note
    # the exec nodes ran no agent
    assert "build/gate" not in note.split("review rounds")[0]


def test_the_summary_lists_an_agent_node_once_per_range_of_attempts_with_the_same_route() -> None:
    sonnet = ("claude", "claude-sonnet-5-5", "medium", "claude-sub")
    gemini = ("agy", "gemini-4", None, None)
    ranges = _agent_ranges({"build/implement": {1: sonnet, 2: sonnet, 3: gemini, 4: sonnet}})
    assert [_agent_text(a) for a in ranges] == [
        "build/implement attempts 1-2: claude/claude-sonnet-5-5-medium via claude-sub",
        "build/implement attempt 3: agy/gemini-4",
        "build/implement attempt 4: claude/claude-sonnet-5-5-medium via claude-sub",
    ]


def test_the_comment_node_must_exist() -> None:
    with pytest.raises(ValidationError, match="tasks.comments node 'nope'"):
        _wf([{"node": "nope", "template": TEMPLATE}])


def test_plan_shows_the_capability_and_the_configured_nodes(tmp_path: Path) -> None:
    (tmp_path / "tasks.yaml").write_text("tasks:\n  - {id: TASK-1, title: T}\n", encoding="utf-8")
    base = "version: 1\nname: t\nentry: b\nmodules: {m: {type: exec, cmd: 'true'}}\nflows: {b: [{use: m}]}\n"
    wf = tmp_path / "wf.yaml"
    for tasks_block, expected in (
        ("tasks: {provider: yaml}\n", "attempt comments of: none configured"),
        ("tasks: {provider: yaml, comments: [{node: m, template: '{{output.m.x}}'}]}\n", "attempt comments of: m"),
    ):
        wf.write_text(tasks_block + base, encoding="utf-8")
        result = CliRunner().invoke(app, ["plan", str(wf), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")])
        assert result.exit_code == 0, result.output
        assert "Board comments: provider can comment: no (yaml)" in result.output, result.output
        assert expected in result.output
        assert "comments and run summary note not posted" in result.output


def test_plan_shows_comments_posted_through_a_provider_that_can_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        dopflow.plugins,
        "build_task_provider",
        lambda wf, **kw: FakeTaskProvider([{"id": "TASK-1", "title": "T", "status": "ready"}], name="fake-board"),
    )
    base = "version: 1\nname: t\nentry: b\nmodules: {m: {type: exec, cmd: 'true'}}\nflows: {b: [{use: m}]}\n"
    wf = tmp_path / "wf.yaml"
    wf.write_text("tasks: {provider: yaml, comments: [{node: m, template: x}]}\n" + base, encoding="utf-8")
    result = CliRunner().invoke(app, ["plan", str(wf), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")])
    assert result.exit_code == 0, result.output
    assert (
        "Board comments: provider can comment: yes (fake-board); attempt comments of: m; "
        "comments and run summary note posted"
    ) in result.output, result.output


def test_an_entry_naming_the_module_of_a_renamed_step_posts(tmp_path: Path) -> None:
    for node in ("implement", "impl"):
        tasks = FakeTasks()
        wf = _wf([{"node": node, "template": TEMPLATE}], step={"id": "impl", "use": "implement"})
        out = _run(tmp_path / node, wf, tasks, ["first try", "fixed the gate"])
        assert out.ok, out.error
        assert [c.splitlines()[0] for c in _attempt_comments(tasks)] == [
            f"dopflow run {out.run_id} · impl attempt 1 · claude/default · step comment:",
            f"dopflow run {out.run_id} · impl attempt 2 · claude/default · step comment:",
        ]


def test_findings_result_counts_severities_and_names_the_audit_call() -> None:
    from dopflow.report import findings_result

    outs = {"review.findings": [{"severity": "high"}, {"severity": "medium"}, {"severity": "medium"}], "x": 1}
    assert findings_result(outs) == "findings: 1 high, 2 medium"
    assert findings_result({"review.findings": []}) == "findings: none"
    assert findings_result({"implement.summary": "s"}) == ""


def test_a_review_comment_states_the_finding_counts_and_not_the_full_output(tmp_path: Path) -> None:
    tasks = FakeTasks()
    wf = _wf([{"node": "review", "template": "{{attempt.result}}"}])
    out = _run(tmp_path, wf, tasks, ["s", "s"])
    assert out.ok, out.error
    assert _attempt_comments(tasks) == [
        (
            f"dopflow run {out.run_id} · review attempt 1 · claude/default · step comment:"
            f"\n\n> findings: 1 high, 1 low\n\nFull output: `dop audit {out.run_id}/TASK-1/review#1`"
        )
    ]
