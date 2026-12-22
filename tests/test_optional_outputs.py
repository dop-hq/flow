"""Optional outputs (ADR-0003): a missing one leaves the node ok and reads as absent in the History; a
present but invalid one fails the node; nothing that decides control flow may read one."""

import asyncio
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.diagram import to_mermaid
from dopflow.engine import StepEngine, extract_outputs
from dopflow.journal import EventJournal
from dopflow.outputs import OutputError, read_outputs, write_declared
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

GOOD = [{"file": "a.py", "line": 1, "severity": "low", "body": "x"}]
IMPLEMENT = {
    "type": "agent",
    "prompt": "implement",
    "outputs": ["implement.findings", {"name": "implement.summary", "optional": True}],
}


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


def _workflow(**module: Any) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {"implement": {**IMPLEMENT, **module}},
            "flows": {"build": [{"use": "implement"}]},
        }
    )


def _run(repo: Path, tmp_path: Path, act: Any) -> tuple[list[SessionRequest], list[dict[str, Any]], EventJournal]:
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
        _workflow(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda name: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    events = [json.loads(line) for line in outcome.events_path.read_text().splitlines()]
    return calls, events, EventJournal(outcome.events_path.parent)


def _terminal(events: list[dict[str, Any]]) -> dict[str, Any]:
    return next(e for e in events if e["event"] in ("node_completed", "node_failed"))


def _write(req: SessionRequest, key: str, value: Any) -> None:
    (Path(req.env["DOP_OUTPUT_DIR"]) / f"{key}.json").write_text(json.dumps(value), encoding="utf-8")


def _fence(outputs: dict[str, Any]) -> str:
    return "```json\n" + json.dumps(outputs) + "\n```"


# ------------------------------------------------------------------ declaring (AC #1)


def test_a_module_declares_an_output_optional_and_plain_names_stay_required() -> None:
    mod = _workflow().modules["implement"]
    assert mod.outputs == ["implement.findings", "implement.summary"]
    assert mod.optional_outputs == ["implement.summary"]


def test_an_output_entry_takes_only_a_name_and_optional() -> None:
    with pytest.raises(ValidationError, match="color"):
        _workflow(outputs=[{"name": "implement.summary", "optional": True, "color": "red"}])


def test_declared_json_marks_optional_outputs(tmp_path: Path) -> None:
    write_declared(tmp_path, ["implement.findings", "implement.summary"], optional=["implement.summary"])
    declared = json.loads((tmp_path / "declared.json").read_text())["outputs"]
    assert declared["implement.findings"]["optional"] is False
    assert declared["implement.summary"]["optional"] is True


# ------------------------------------------------------------------ missing leaves the node ok (AC #1, #2)


def test_a_missing_optional_file_leaves_the_node_ok_and_reads_as_absent(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "implement.findings", [])
        return ""

    _, events, journal = _run(repo, tmp_path, act)
    done = _terminal(events)
    assert done["event"] == "node_completed", done
    assert done["outputs"] == {"implement.findings": []}
    assert done["absent"] == ["implement.summary"]
    assert journal.history("TASK-1")["implement"]["summary"] == [
        {"attempt": 1, "node": "build/implement", "absent": True}
    ]


def test_a_missing_optional_key_in_the_fence_leaves_the_node_ok(repo: Path, tmp_path: Path) -> None:
    _, events, journal = _run(repo, tmp_path, lambda req: _fence({"implement.findings": []}))
    done = _terminal(events)
    assert done["event"] == "node_completed", done
    assert done["output_channel"] == "fenced"
    assert journal.history("TASK-1")["implement"]["summary"][0]["absent"] is True


def test_an_explicit_empty_optional_value_is_not_absent(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "implement.findings", [])
        _write(req, "implement.summary", "")
        return ""

    _, events, journal = _run(repo, tmp_path, act)
    done = _terminal(events)
    assert done["event"] == "node_completed"
    assert "absent" not in done
    assert journal.history("TASK-1")["implement"]["summary"] == [
        {"attempt": 1, "node": "build/implement", "value": ""}
    ]


def test_a_missing_required_output_still_fails_the_node(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "implement.summary", "did it")
        return ""

    _, events, _ = _run(repo, tmp_path, act)
    failed = _terminal(events)
    assert failed["event"] == "node_failed"
    assert "declared output missing: implement.findings" in failed["error"]


# ------------------------------------------------------------------ present but invalid fails (AC #3)


def test_a_present_but_invalid_optional_output_fails_the_node(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        _write(req, "implement.findings", [])
        (Path(req.env["DOP_OUTPUT_DIR"]) / "implement.summary.json").write_text("not json", encoding="utf-8")
        return ""

    _, events, _ = _run(repo, tmp_path, act)
    failed = _terminal(events)
    assert failed["event"] == "node_failed"
    assert "invalid output implement.summary" in failed["error"]


def test_a_present_but_invalid_optional_output_fails_like_a_required_one(tmp_path: Path) -> None:
    keys = ["implement.findings", "commit.message"]
    (tmp_path / "implement.findings.json").write_text("[]", encoding="utf-8")
    (tmp_path / "commit.message.json").write_text(json.dumps("  "), encoding="utf-8")
    with pytest.raises(OutputError, match="invalid output commit.message"):
        read_outputs(tmp_path, keys, optional=["commit.message"])
    with pytest.raises(OutputError, match="invalid output commit.message"):
        extract_outputs(_fence({"implement.findings": [], "commit.message": ""}), keys, optional=["commit.message"])


def test_a_fence_without_any_json_fails_only_while_a_required_output_is_declared() -> None:
    assert extract_outputs("no fence", ["implement.summary"], optional=["implement.summary"]) == {}
    with pytest.raises(OutputError, match="implement.findings"):
        extract_outputs("no fence", ["implement.findings", "implement.summary"], optional=["implement.summary"])


# ------------------------------------------------------------------ optional outputs never steer (AC #4)


def _steering(step: dict[str, Any], review_outputs: list[Any] | None = None) -> dict[str, Any]:
    return {
        "name": "t",
        "modules": {
            "implement": IMPLEMENT,
            "gate": {"type": "exec", "cmd": "true"},
            "review": {"type": "agent", "prompt": "review", "outputs": review_outputs or ["review.findings"]},
        },
        "flows": {"build": [{"use": "implement"}, {"use": "gate", **step}, {"use": "review"}]},
    }


@pytest.mark.parametrize(
    "step",
    [
        {"when": "history.implement.summary"},
        {"when": "not history.implement.summary and run.fresh"},
        {"on_fail": {"goto": "implement", "max": 1, "when": "history.implement.summary"}},
    ],
)
def test_a_condition_reading_an_optional_output_is_rejected(step: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match=r"optional output 'implement\.summary'"):
        WorkflowSpec.model_validate(_steering(step))


def test_a_findings_loop_on_an_optional_findings_output_is_rejected() -> None:
    data = _steering({}, review_outputs=[{"name": "review.findings", "optional": True}])
    data["flows"]["build"][2]["on_findings"] = {"goto": "implement", "max": 2, "stop_on_stagnation": True}
    with pytest.raises(ValidationError, match=r"optional output 'review\.findings'"):
        WorkflowSpec.model_validate(data)


@pytest.mark.parametrize(
    ("declared", "read"),
    [
        ("review.has_fix_leaves", "review.has_fix_tasks"),
        ("review.has_fix_tasks", "review.has_fix_leaves"),
    ],
)
def test_a_condition_reading_a_deprecated_alias_of_an_optional_output_is_rejected(declared: str, read: str) -> None:
    data = _steering({"when": f"not {read}"}, review_outputs=["review.findings", {"name": declared, "optional": True}])
    with pytest.raises(ValidationError, match=rf"optional output '{re.escape(declared)}'.*as '{re.escape(read)}'"):
        WorkflowSpec.model_validate(data)


def test_a_condition_reading_a_required_output_or_a_literal_stays_valid() -> None:
    WorkflowSpec.model_validate(_steering({"when": "history.implement.findings"}))
    WorkflowSpec.model_validate(_steering({"when": "task.title == 'implement.summary'"}))


def test_dop_validate_names_the_optional_output_a_condition_reads(tmp_path: Path) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(yaml.safe_dump(_steering({"when": "history.implement.summary"})), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    assert "implement.summary" in res.output


# ------------------------------------------------------------------ plan and diagram (AC #5)


def test_dop_plan_marks_optional_outputs(tmp_path: Path) -> None:
    wf = tmp_path / "workflow.yaml"
    data = _steering({})
    wf.write_text(yaml.safe_dump(data), encoding="utf-8")
    res = CliRunner().invoke(
        app, ["plan", str(wf), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")], env={"COLUMNS": "300"}
    )
    assert res.exit_code == 0, res.output
    assert "implement.summary (optional)" in res.output
    assert "implement.findings (optional)" not in res.output
    assert "review.findings" in res.output


def test_dop_diagram_marks_optional_outputs() -> None:
    mermaid = to_mermaid(WorkflowSpec.model_validate(_steering({})))
    assert "optional: implement.summary" in mermaid
    assert "optional: implement.findings" not in mermaid
