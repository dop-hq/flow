"""A review is a role, not a node type: an exec module whose command prints `review.findings` drives
`on_findings` exactly like an agent reviewer, and both read the lane's base ref and the findings
of their previous attempt from the template context."""

import asyncio
import json
import shlex
from pathlib import Path
from typing import Any

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, LoopEndedEvent, NodeStartedEvent
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

FIRST = [{"file": "a.py", "line": 3, "severity": "high", "body": "bug"}]
REVIEWS: list[list[dict[str, Any]]] = [FIRST, []]


def _workflow(review: dict[str, Any]) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "role",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {"access": "read-only", "outputs": ["review.findings"], **review},
                "commit": {"type": "exec", "cmd": "commit"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "review", "on_findings": {"goto": "impl", "max": 2}},
                    {"use": "commit"},
                ]
            },
        }
    )


def _fenced(findings: list[dict[str, Any]]) -> str:
    return "```json\n" + json.dumps({"review.findings": findings}) + "\n```"


class _ReviewHarness:
    name = "claude"
    supports_subagents = False

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        self.prompts.append(req.prompt)
        return SessionResult(ok=True, session_id=f"s-{len(self.prompts)}", text=_fenced(REVIEWS[len(self.prompts) - 1]))

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _run(tmp_path: Path, wf: WorkflowSpec, harness: _ReviewHarness | None = None) -> tuple[Any, list[str]]:
    cmds: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        cmds.append(cmd)
        if cmd.startswith("rev "):
            return ExecResult(0, stdout=_fenced(REVIEWS[sum(c.startswith("rev ") for c in cmds) - 1]))
        return ExecResult(0)

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
        harness_factory=(lambda name: harness) if harness is not None else None,
        base_ref="main",
    )
    return asyncio.run(engine.run(only_task="TASK-1")), cmds


def _trace(outcome: Any) -> tuple[list[tuple[str, int]], list[tuple[str, str, int]]]:
    events = EventJournal(outcome.events_path.parent).read_events()
    started = [(e.step_id, e.attempt) for e in events if isinstance(e, NodeStartedEvent)]
    ends = [(e.reason, e.outcome, len(e.open_findings)) for e in events if isinstance(e, LoopEndedEvent)]
    return started, ends


def test_exec_reviewer_drives_on_findings_like_an_agent_reviewer(tmp_path: Path) -> None:
    exec_out, cmds = _run(
        tmp_path / "exec",
        _workflow({"type": "exec", "cmd": "rev {{base.ref}} {{attempt.previous_findings}}"}),
    )
    harness = _ReviewHarness()
    agent_out, _ = _run(
        tmp_path / "agent",
        _workflow(
            {"type": "agent", "prompt": "Diff against {{base.ref}}; resolved before: {{attempt.previous_findings}}"}
        ),
        harness,
    )
    assert exec_out.ok, exec_out.error
    assert agent_out.ok, agent_out.error
    # same steps, same attempts, same loop end
    assert _trace(exec_out) == _trace(agent_out)
    started, _ = _trace(exec_out)
    assert started == [("impl", 1), ("review", 1), ("impl", 2), ("review", 2), ("commit", 1)]

    # both read the lane's base ref and the findings of their previous attempt ([] on the first)
    # the engine gave the finding its id when it journaled it
    delivered = json.dumps([{"id": "F1", **FIRST[0], "actionable": True}])
    revs = [c for c in cmds if c.startswith("rev ")]
    assert revs == ["rev main '[]'", f"rev main {shlex.quote(delivered)}"]
    assert harness.prompts == [
        "Diff against main; resolved before: []",
        f"Diff against main; resolved before: {delivered}",
    ]
