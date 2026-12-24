"""Declared outputs delivered as files under DOP_OUTPUT_DIR."""

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.outputs import write_declared
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]
GOOD = [{"file": "a.py", "line": 1, "severity": "low", "body": "x"}]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _run(repo: Path, tmp_path: Path, act: Any) -> tuple[list[SessionRequest], list[dict[str, Any]]]:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "review": {
                    "type": "agent",
                    "access": "read-only",
                    "prompt": "review",
                    "outputs": ["review.findings"],
                }
            },
            "flows": {"build": [{"use": "review"}]},
        }
    )
    calls: list[SessionRequest] = []

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            calls.append(req)
            return SessionResult(ok=True, session_id="s", text=act(req))

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda name: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    events = [json.loads(line) for line in outcome.events_path.read_text().splitlines()]
    return calls, events


def _terminal(events: list[dict[str, Any]]) -> dict[str, Any]:
    return next(e for e in events if e["event"] in ("node_completed", "node_failed"))


def _write(req: SessionRequest, name: str, value: Any) -> None:
    (Path(req.env["DOP_OUTPUT_DIR"]) / name).write_text(json.dumps(value), encoding="utf-8")


def test_a_file_delivers_the_output_and_the_journal_names_the_channel(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "review.findings.json", GOOD)
        return "no fence here"

    calls, events = _run(repo, tmp_path, act)
    done = _terminal(events)
    assert done["event"] == "node_completed"
    assert done["outputs"]["review.findings"][0]["body"] == "x"
    assert done["output_channel"] == "files"
    out_dir = Path(calls[0].env["DOP_OUTPUT_DIR"])
    assert (out_dir / "declared.json").is_file()
    assert out_dir.is_relative_to(tmp_path / "runs")


def test_an_invalid_file_fails_the_node(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "review.findings.json", {"not": "a list"})
        return "```json\n" + json.dumps({"review.findings": GOOD}) + "\n```"

    _, events = _run(repo, tmp_path, act)
    failed = _terminal(events)
    assert failed["event"] == "node_failed"
    assert "review.findings" in failed["error"]
    assert failed["output_channel"] == "files"


def test_output_dir_is_outside_the_worktree(repo: Path, tmp_path: Path) -> None:
    seen: dict[str, Path] = {}

    def act(req: SessionRequest) -> str:
        _write(req, "review.findings.json", GOOD)
        seen["cwd"] = req.cwd
        return ""

    calls, _ = _run(repo, tmp_path, act)
    out_dir = Path(calls[0].env["DOP_OUTPUT_DIR"])
    assert not out_dir.is_relative_to(seen["cwd"])
    assert list(seen["cwd"].iterdir()) == []


def test_fenced_block_is_the_fallback_without_files(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        return "```json\n" + json.dumps({"review.findings": GOOD}) + "\n```"

    _, events = _run(repo, tmp_path, act)
    done = _terminal(events)
    assert done["event"] == "node_completed"
    assert done["output_channel"] == "fenced"


def test_any_file_makes_the_fenced_block_ignored(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "other.json", 1)  # not a declared key: no file counts, fenced block used
        _write(req, "review.findings.json", [])
        return "```json\n" + json.dumps({"review.findings": GOOD}) + "\n```"

    _, events = _run(repo, tmp_path, act)
    done = _terminal(events)
    assert done["outputs"]["review.findings"] == []
    assert done["output_channel"] == "files"


def _dop(out_dir: Path | None, *args: str, stdin: str | None = None) -> Any:
    # None unsets the variable even when this test itself runs inside a dopflow session
    env = {"DOP_OUTPUT_DIR": str(out_dir) if out_dir else None}
    return CliRunner(env=env).invoke(app, ["output", *args], input=stdin)


def test_dop_output_writes_a_valid_value(tmp_path: Path) -> None:
    write_declared(tmp_path, ["review.findings"])
    res = _dop(tmp_path, "review.findings", json.dumps(GOOD))
    assert res.exit_code == 0
    assert json.loads((tmp_path / "review.findings.json").read_text()) == [
        {"id": None, "file": "a.py", "line": 1, "severity": "low", "body": "x", "actionable": True}
    ]
    res = _dop(tmp_path, "review.findings", "-", stdin="[]")
    assert res.exit_code == 0
    assert json.loads((tmp_path / "review.findings.json").read_text()) == []


def test_dop_output_rejects_a_wrong_type_naming_the_schema(tmp_path: Path) -> None:
    write_declared(tmp_path, ["review.findings"])
    res = _dop(tmp_path, "review.findings", '{"a": 1}')
    assert res.exit_code != 0
    assert "expected schema" in res.output and '"array"' in res.output
    assert not (tmp_path / "review.findings.json").exists()


def test_dop_output_text_delivers_plain_text_as_a_string(tmp_path: Path) -> None:
    write_declared(tmp_path, ["plan.brief", "commit.message"])
    text = 'fix: a "quoted" line\n\n- `$HOME` \\ and ü\n'
    for key in ("plan.brief", "commit.message"):
        res = _dop(tmp_path, key, "--text", "-", stdin=text)
        assert res.exit_code == 0, res.output
        assert json.loads((tmp_path / f"{key}.json").read_text()) == text.rstrip("\n")
    assert _dop(tmp_path, "plan.brief", "--text", "[1]").exit_code == 0
    assert json.loads((tmp_path / "plan.brief.json").read_text()) == "[1]"


def test_dop_output_text_keeps_the_checks_of_the_key(tmp_path: Path) -> None:
    write_declared(tmp_path, ["review.findings", "commit.message"])
    for key, text in (("review.findings", "[]"), ("commit.message", "\n")):
        res = _dop(tmp_path, key, "--text", "-", stdin=text)
        assert res.exit_code != 0
        assert not (tmp_path / f"{key}.json").exists()


def test_dop_output_points_plain_text_to_the_text_option(tmp_path: Path) -> None:
    write_declared(tmp_path, ["plan.brief", "review.findings"])
    assert "--text" in _dop(tmp_path, "plan.brief", "-", stdin="- one\n- two\n").output
    assert "--text" not in _dop(tmp_path, "review.findings", "no list").output


def test_dop_output_rejects_an_undeclared_key_naming_declared_keys(tmp_path: Path) -> None:
    write_declared(tmp_path, ["review.findings", "review.summary"])
    res = _dop(tmp_path, "nope", "1")
    assert res.exit_code != 0
    assert "review.findings" in res.output and "review.summary" in res.output


def test_dop_output_outside_a_session_fails_clearly() -> None:
    res = _dop(None, "review.findings", "[]")
    assert res.exit_code != 0
    assert "DOP_OUTPUT_DIR" in res.output


def test_review_prompt_uses_dop_output() -> None:
    assert '"$DOP_BIN" output review.findings' in (REPO / "prompts" / "review.md").read_text(encoding="utf-8")




@pytest.mark.parametrize("session_id", ["s", None])
def test_a_resumed_execution_keeps_the_files_only_of_a_session_it_continues(
    repo: Path, tmp_path: Path, session_id: str | None
) -> None:
    from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent, SessionBoundEvent

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "review": {"type": "agent", "access": "read-only", "prompt": "review", "outputs": ["review.findings"]}
            },
            "flows": {"build": [{"use": "review"}]},
        }
    )
    runs = tmp_path / "runs"
    j = EventJournal(runs / "20261209T070000Z-res00001")
    j.append(RunStartedEvent(run_id=j.run_id, workflow="t", entry="build", only_task="TASK-1"))
    j.append(
        NodeStartedEvent(
            node_id="build/review", flow="build", step_id="review", module="review",
            node_type="agent", task_id="TASK-1", attempt=1, harness="claude", model="m",
        )
    )
    if session_id is not None:
        j.append(SessionBoundEvent(node_id="build/review", task_id="TASK-1", session_id=session_id))
    out_dir = j.run_dir / "outputs" / "build_review-TASK-1-1"
    out_dir.mkdir(parents=True)
    (out_dir / "review.findings.json").write_text(json.dumps(GOOD), encoding="utf-8")

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            return SessionResult(ok=True, session_id="s", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        wf, runs_dir=runs, workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False), harness_factory=lambda name: Harness()
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1", run_id=j.run_id))
    assert (out_dir / "declared.json").is_file()
    if session_id is None:  # nothing to continue: the fresh session delivers its own
        assert outcome.ok is False
    else:
        assert outcome.ok is True, outcome.error
        assert outcome.state.outputs["review.findings"][0]["body"] == "x"


def test_output_dir_stays_under_the_run_outputs_for_any_task_id(tmp_path: Path) -> None:
    from dopflow.engine.run_files import _output_dir

    root = (tmp_path / "run" / "outputs").resolve()
    for task_id in ("../../escape", "/abs/path", "TASK-1"):
        path = _output_dir(tmp_path / "run", "build/review", task_id, 1).resolve()
        assert path.parent == root, task_id
    assert _output_dir(tmp_path / "run", "build/review", "TASK-1", 1).name == "build_review-TASK-1-1"


MESSAGE = "Fix it\n\nBody with 'single' and \"double\" quotes,\nnewlines and $(echo no) `ticks`."


def _commit_run(repo: Path, tmp_path: Path, act: Any) -> tuple[bool, list[dict[str, Any]]]:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "msg": {"type": "agent", "access": "read-only", "prompt": "msg", "outputs": ["commit.message"]},
                "commit": {
                    "type": "exec",
                    "cmd": "git add -A && git commit -q -m {{commit.message}} --trailer Task:{{task.id}}",
                },
            },
            "flows": {"build": [{"use": "msg"}, {"use": "commit"}]},
        }
    )

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            (req.cwd / "new.txt").write_text("x\n", encoding="utf-8")
            return SessionResult(ok=True, session_id="s", text=act(req))

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(repo, shared=True), harness_factory=lambda n: Harness()
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    return outcome.ok, [json.loads(x) for x in outcome.events_path.read_text().splitlines()]


def test_commit_message_reaches_git_shell_quoted_with_the_task_id(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "commit.message.json", MESSAGE)
        return "done"

    ok, _ = _commit_run(repo, tmp_path, act)
    assert ok
    body = _git(repo, "log", "-1", "--format=%B", "HEAD")
    assert body.startswith(MESSAGE + "\n\nTask: TASK-1")


@pytest.mark.parametrize("value", [None, "", "   ", 5, ["a"]])
def test_a_missing_or_invalid_commit_message_fails_and_commits_nothing(
    repo: Path, tmp_path: Path, value: Any
) -> None:
    def act(req: SessionRequest) -> str:
        if value is not None:
            _write(req, "commit.message.json", value)
        return "done"

    ok, events = _commit_run(repo, tmp_path, act)
    assert not ok
    assert any(e["event"] == "node_failed" and "commit.message" in e["error"] for e in events)
    assert _git(repo, "log", "-1", "--format=%s", "HEAD").strip() == "base"


def test_dopflow_yaml_commits_with_the_agent_message_and_keeps_the_plain_commit() -> None:
    from dopflow.schema import load_workflow

    wf = load_workflow(REPO / "dopflow.yaml")
    assert [s.use for s in wf.flows["build"]][-2:] == ["commit-message", "commit-with-message"]
    writer = wf.modules["commit-message"]
    assert writer.type == "agent" and writer.access == "read-only"
    assert writer.outputs == ["commit.message"]
    assert "{{commit.message}}" in (wf.modules["commit-with-message"].cmd or "")
    assert wf.modules["commit"].type == "exec"
    prompt = (REPO / "prompts" / "commit-message.md").read_text(encoding="utf-8")
    assert "{{history.review.findings}}" in prompt
