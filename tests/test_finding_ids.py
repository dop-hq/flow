"""Findings carry an id, and the node an `on_findings` edge goes back to says fixed or rejected.

The engine gives each finding delivered without an id one, unique in the run, when it journals it;
a later round that delivers a finding under an earlier id names the same finding. A `<module>.verdicts`
output answers per id; it is optional, never steers, and an unknown id fails the node. `dop report`
counts per review node the distinct findings and what became of them.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.findings import settle_findings
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
)
from dopflow.outputs import OutputError
from dopflow.report import build_report, render_report
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

runner = CliRunner()


def _step(name: str, rounds: list[Any]) -> str:
    """An exec command that prints the JSON of its n-th round, counting rounds in a file."""
    cases = "".join(f"  {n}) printf '%s\\n' '{json.dumps(out)}' ;;\n" for n, out in enumerate(rounds, 1))
    return (
        f"n=$(cat {name}.count 2>/dev/null || echo 0); n=$((n+1)); echo $n > {name}.count\n"
        f"case $n in\n{cases}  *) printf '{{}}\\n' ;;\nesac\n"
    )


def _run(tmp_path: Path, implement: list[Any], review: list[Any]) -> tuple[bool, list[dict[str, Any]], Path]:
    wf = WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {
                "implement": {"type": "exec", "cmd": _step("implement", implement), "outputs": ["implement.verdicts"]},
                "review": {"type": "exec", "cmd": _step("review", review), "outputs": ["review.findings"]},
            },
            "flows": {
                "build": [
                    {"use": "implement"},
                    {
                        "use": "review",
                        "on_findings": {"goto": "implement", "min_severity": "low", "max": 3, "exhausted": "pass"},
                    },
                ]
            },
        }
    )
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path / "ws"))
    outcome = asyncio.run(engine.run(only_task="T-1"))
    events = [json.loads(line) for line in outcome.events_path.read_text().splitlines()]
    return outcome.ok, events, outcome.events_path.parent


def _finding(body: str, **extra: Any) -> dict[str, Any]:
    return {"file": "a.py", "line": 1, "severity": "medium", "body": body, **extra}


ROUND_1 = {"review.findings": [_finding("off by one"), _finding("typo", severity="low")]}
ROUND_2 = {"review.findings": [_finding("still off by one", id="F1", severity="high")]}
CLEAN = {"review.findings": []}
VERDICTS = {"implement.verdicts": [{"id": "F1", "verdict": "fixed"},
                                   {"id": "F2", "verdict": "rejected", "reason": "the name is right"}]}


def test_every_finding_gets_an_id_unique_in_its_run(tmp_path: Path) -> None:
    ok, events, _ = _run(tmp_path, [{}, VERDICTS, {}], [ROUND_1, ROUND_2, CLEAN])
    assert ok
    rounds = [e["outputs"]["review.findings"] for e in events
              if e["event"] == "node_completed" and "review.findings" in e.get("outputs", {})]
    assert [[f["id"] for f in r] for r in rounds] == [["F1", "F2"], ["F1"], []]


def test_a_missing_verdict_leaves_the_node_ok_and_the_report_counts_what_became_of_each_finding(
    tmp_path: Path,
) -> None:
    # implement's third round delivers no verdicts: the node stays ok
    ok, _, run_dir = _run(tmp_path, [{}, VERDICTS, {}], [ROUND_1, ROUND_2, CLEAN])
    assert ok
    res = runner.invoke(app, ["report", run_dir.name, "--runs-dir", str(run_dir.parent), "--json"])
    assert res.exit_code == 0, res.output
    [task] = json.loads(res.output)["tasks"]
    [review] = task["reviews"]
    assert review | {"node": "x"} == {
        "node": "x",
        "key": "review.findings",
        "rounds": 3,
        "findings": 2,  # F1 came again in round 2 and counts once, at its latest severity
        "by_severity": {"high": 1, "medium": 0, "low": 1},
        "fixed": 1,
        "came_back": 1,  # F1 was claimed fixed and delivered again
        "rejected": 1,
        "unanswered": 0,
        "left_open": 0,
        "cost_usd": None,  # an exec node that reports no cost has no measured cost, not $0
        "cost_usd_estimated": None,
        "cost_unknown": False,
    }
    assert task["verdicts"] == {
        "F1": {"id": "F1", "verdict": "fixed", "node": "build/implement"},
        "F2": {"id": "F2", "verdict": "rejected", "reason": "the name is right", "node": "build/implement"},
    }
    text = render_report(build_report(EventJournal(run_dir)))
    assert "review.findings: 2 distinct (high=1 medium=0 low=1) · fixed 1 (1 came back) · rejected 1" in text
    assert "unanswered 0 · left open 0" in text


def test_a_verdict_for_an_unknown_id_fails_the_node(tmp_path: Path) -> None:
    unknown = {"implement.verdicts": [{"id": "F9", "verdict": "fixed"}]}
    ok, events, _ = _run(tmp_path, [{}, unknown], [ROUND_1, CLEAN])
    assert not ok
    failed = next(e for e in events if e["event"] == "node_failed")
    assert "no finding of this run has the id F9" in failed["error"]


def test_a_rejected_verdict_needs_a_reason() -> None:
    wf = WorkflowSpec.model_validate(
        {"name": "t", "modules": {"i": {"type": "agent", "prompt": "x", "outputs": ["implement.verdicts"]}},
         "flows": {"build": [{"use": "i"}]}}
    )
    assert wf.modules["i"].optional_outputs == ["implement.verdicts"]  # always optional
    from dopflow.outputs import validate_value

    with pytest.raises(OutputError, match="needs a reason"):
        validate_value("implement.verdicts", [{"id": "F1", "verdict": "rejected"}])
    with pytest.raises(OutputError, match="invalid output implement.verdicts"):
        validate_value("implement.verdicts", [{"id": "F1", "verdict": "maybe"}])
    with pytest.raises(ValidationError):
        WorkflowSpec.model_validate(
            {"name": "t", "modules": {"i": {"type": "agent", "prompt": "x",
                                            "outputs": [{"name": "implement.verdicts", "enum": ["a"]}]}},
             "flows": {"build": [{"use": "i"}]}}
        )


def test_a_resumed_run_keeps_its_ids_and_counts_on_from_its_journal(tmp_path: Path) -> None:
    j = EventJournal(tmp_path / "r1")
    j.append(RunStartedEvent(run_id="r1", workflow="wf", entry="build", only_task="T-1"))
    j.append(NodeCompletedEvent(node_id="review", task_id="T-1",
                                outputs={"review.findings": [_finding("a", id="F1"), _finding("b", id="F2")]}))
    # the resumed run reads the journal again: a new finding gets the next id, a delivered id stays
    settled = settle_findings({"review.findings": [_finding("c"), _finding("a again", id="F1")]}, j.read_events())
    assert [f["id"] for f in settled["review.findings"]] == ["F3", "F1"]
    # an id the review made up itself is kept, and the engine counts on above it
    settled = settle_findings({"review.findings": [_finding("d", id="F7"), _finding("e")]}, j.read_events())
    assert [f["id"] for f in settled["review.findings"]] == ["F7", "F8"]


def test_a_journal_without_ids_or_verdicts_still_reads(tmp_path: Path) -> None:
    j = EventJournal(tmp_path / "runs" / "r1")
    j.append(RunStartedEvent(run_id="r1", workflow="wf", entry="build", only_task="T-1"))
    for findings in ([_finding("a"), _finding("b", severity="low")], [_finding("a")]):
        j.append(NodeStartedEvent(node_id="review", flow="build", step_id="review", node_type="agent", task_id="T-1"))
        j.append(SessionBoundEvent(node_id="review", task_id="T-1", session_id="s1"))
        j.append(NodeCompletedEvent(node_id="review", task_id="T-1", outputs={"review.findings": findings}))
    j.append(RunCompletedEvent(run_id="r1", ok=True))
    [task] = build_report(j)["tasks"]
    [review] = task["reviews"]
    # without ids every finding counts on its own
    assert (review["findings"], review["unanswered"], review["left_open"], review["fixed"]) == (3, 3, 1, 0)
    # a session whose runner reported no cost has an unknown cost, never $0
    assert review["cost_usd"] is None and review["cost_unknown"]
    assert "cost unknown" in render_report(build_report(j))
