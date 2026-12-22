"""Agent modules declare optional `<module>.summary` outputs, prompts ask for them, and the
commit-message prompt reads `{{history.implement.summary}}`."""

import asyncio
import json
from pathlib import Path
from typing import Any

from dopflow.engine import StepEngine
from dopflow.journal import EventJournal
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec, load_workflow
from dopflow.testing import FakeWorkspaceProvider

REPO = Path(__file__).resolve().parent.parent


def _load_dopflow_yaml() -> WorkflowSpec:
    return load_workflow(REPO / "dopflow.yaml")


def test_dopflow_yaml_declares_optional_summary_outputs() -> None:
    wf = _load_dopflow_yaml()
    assert "implement.summary" in wf.modules["implement"].outputs
    assert "implement.summary" in wf.modules["implement"].optional_outputs
    assert "review.summary" in wf.modules["review"].outputs
    assert "review.summary" in wf.modules["review"].optional_outputs


def test_prompts_ask_for_summary_outputs() -> None:
    implement_prompt = (REPO / "prompts/implement.md").read_text(encoding="utf-8")
    review_prompt = (REPO / "prompts/review.md").read_text(encoding="utf-8")
    assert "implement.summary" in implement_prompt
    assert "review.summary" in review_prompt


def test_commit_message_prompt_reads_history_implement_summary() -> None:
    commit_prompt = (REPO / "prompts/commit-message.md").read_text(encoding="utf-8")
    assert "{{history.implement.summary}}" in commit_prompt


def _run_implement(tmp_path: Path, summary: str | None) -> tuple[list[dict[str, Any]], EventJournal, list[SessionRequest]]:
    work = tmp_path / "work"
    work.mkdir()
    wf = WorkflowSpec.model_validate(
        {
            "name": "summary-test",
            "modules": {
                "implement": {
                    "type": "agent",
                    "prompt": "implement {{task.id}}",
                    "outputs": [{"name": "implement.summary", "optional": True}],
                },
                "commit-message": {
                    "type": "agent",
                    "prompt": "Summaries:\n{{history.implement.summary}}\n",
                    "outputs": ["commit.message"],
                },
            },
            "flows": {"build": [{"use": "implement"}, {"use": "commit-message"}]},
        }
    )
    calls: list[SessionRequest] = []

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            calls.append(req)
            out_dir = Path(req.env["DOP_OUTPUT_DIR"])
            if len(calls) == 1:
                if summary is not None:
                    (out_dir / "implement.summary.json").write_text(json.dumps(summary), encoding="utf-8")
            else:
                (out_dir / "commit.message.json").write_text(json.dumps("Add summary output\n\nBody."), encoding="utf-8")
            return SessionResult(ok=True, session_id=f"s-{len(calls)}", text="")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(work),
        harness_factory=lambda name: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    events = [json.loads(line) for line in outcome.events_path.read_text(encoding="utf-8").splitlines()]
    return events, EventJournal(outcome.events_path.parent), calls


def test_attempt_delivering_summary_records_it_in_history_and_passes_to_commit_message(tmp_path: Path) -> None:
    events, journal, calls = _run_implement(tmp_path, "Added optional summary outputs so intent reaches commit messages.")
    completed = [e for e in events if e["event"] == "node_completed" and e["node_id"] == "build/implement"]
    assert len(completed) == 1
    assert journal.history("TASK-1")["implement"]["summary"] == [
        {
            "attempt": 1,
            "node": "build/implement",
            "value": "Added optional summary outputs so intent reaches commit messages.",
        }
    ]
    commit_call = calls[1]
    assert "Added optional summary outputs so intent reaches commit messages." in commit_call.prompt


def test_attempt_without_summary_still_ends_ok(tmp_path: Path) -> None:
    events, journal, _ = _run_implement(tmp_path, None)
    completed = [e for e in events if e["event"] == "node_completed" and e["node_id"] == "build/implement"]
    assert len(completed) == 1
    assert journal.history("TASK-1")["implement"]["summary"] == [
        {"attempt": 1, "node": "build/implement", "absent": True}
    ]
    assert any(e["event"] == "run_completed" for e in events)
