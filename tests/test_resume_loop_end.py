"""A resume that goes through an ended findings loop again keeps the findings of the node's last
attempt: it journals no second `loop_ended`, and a journal that holds one reads as if it did not."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_resume_when import Died, Script, _out, _run, _workflow

from dopflow.engine import ExecResult
from dopflow.findings_store import collect_from_journal
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeStartedEvent,
    list_run_journals,
    reconstruct_state,
)
from dopflow.report import build_report
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider

F9 = {"id": "F9", "file": "a.py", "line": 1, "severity": "low", "body": "nit"}
HIGH = {"id": "F1", "file": "a.py", "line": 2, "severity": "high", "body": "hole"}


def _wf() -> WorkflowSpec:
    """Two reviews in a row: `rev` ends its loop on a low finding, `sec` sends the task back."""
    return _workflow(
        {
            "impl": {"type": "exec", "cmd": "impl"},
            "rev": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
            "sec": {"type": "exec", "cmd": "sec", "outputs": ["security.findings"]},
            "commit": {"type": "exec", "cmd": "commit"},
        },
        {
            "build": [
                {"use": "impl"},
                {"use": "rev", "on_findings": {"goto": "impl", "min_severity": "medium", "max": 2}},
                {"use": "sec", "on_findings": {"goto": "impl", "max": 2}},
                {"use": "commit"},
            ]
        },
    )


def _script() -> Script:
    return Script(
        rev=[ExecResult(0, stdout=_out(review__findings=[F9])), ExecResult(0, stdout=_out(review__findings=[]))],
        sec=[ExecResult(0, stdout=_out(security__findings=[HIGH])), ExecResult(0, stdout=_out(security__findings=[]))],
        commit=[Died, ExecResult(0)],
    )


def _journal(tmp_path: Path) -> EventJournal:
    (journal,) = list_run_journals(tmp_path / "runs")
    return journal


def _ends(journal: EventJournal) -> list[tuple[str, int]]:
    return [(e.node_id, e.attempt) for e in journal.read_events() if isinstance(e, LoopEndedEvent)]


def _tasks() -> FakeTaskProvider:
    return FakeTaskProvider([{"id": "T-1", "title": "T-1", "status": "ready"}])


def test_a_resume_journals_no_second_loop_end_and_lists_no_fixed_finding(tmp_path: Path) -> None:
    tasks, execs = _tasks(), _script()
    with pytest.raises(Died):
        _run(_wf(), tmp_path, execs=execs, tasks=tasks)
    assert _ends(_journal(tmp_path)) == [("build/rev", 1)]

    outcome = _run(_wf(), tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    journal = _journal(tmp_path)
    assert _ends(journal) == [("build/rev", 1)]
    state = journal.reconstruct()
    assert state.open_findings == 0
    assert not any(state.residual_by_node.values())
    assert collect_from_journal(journal, severities=None, nodes=None) == []
    assert build_report(journal)["tasks"][0]["open_findings"] == 0
    assert not any("no review loop acted on" in body for _, body in tasks.comments)


def test_a_resume_journals_a_loop_end_the_journal_lacks(tmp_path: Path) -> None:
    execs = _script()
    with pytest.raises(Died):
        _run(_wf(), tmp_path, execs=execs)
    # the run stopped between the end of the review and its `loop_ended`
    path = _journal(tmp_path).events_path
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    cut = next(i for i, line in enumerate(lines) if '"loop_ended"' in line)
    path.write_text("".join(lines[:cut]), encoding="utf-8")
    execs = Script(
        sec=[ExecResult(0, stdout=_out(security__findings=[]))],
    )

    outcome = _run(_wf(), tmp_path, execs=execs)

    assert outcome.ok, outcome.error
    assert _ends(_journal(tmp_path)) == [("build/rev", 1)]
    assert outcome.state.open_findings == 1


def _attempt(n: int, findings: list[dict[str, Any]]) -> list[JournalEvent]:
    return [
        NodeStartedEvent(node_id="b/review", task_id="T-1", flow="b", step_id="review", node_type="agent", attempt=n),
        NodeCompletedEvent(node_id="b/review", task_id="T-1", outputs={"review.findings": findings}),
    ]


def _ended(n: int, findings: list[dict[str, Any]]) -> LoopEndedEvent:
    return LoopEndedEvent(
        node_id="b/review", task_id="T-1", flow="b", step_id="review", attempt=n,
        reason="no_blocking", outcome="pass", residual="note", open_findings=findings,
    )


@pytest.mark.parametrize("last", [[], [{**F9, "id": "F11", "body": "new"}]], ids=["clean", "other-finding"])
def test_a_repeated_loop_end_of_an_older_attempt_changes_no_findings(
    tmp_path: Path, last: list[dict[str, Any]]
) -> None:
    events = [*_attempt(3, [F9]), _ended(3, [F9]), *_attempt(4, last)]
    if last:
        events.append(_ended(4, last))
    events.append(_ended(3, [F9]))
    journal = EventJournal(tmp_path / "20261227-1827-f65c")
    for ev in events:
        journal.append(ev)
    bodies = [f["body"] for f in last]

    state = reconstruct_state(events)

    assert [f["body"] for found in state.open_findings_by_node.values() for f in found] == bodies
    assert [f["body"] for found in state.residual_by_node.values() for f in found] == bodies
    assert [f.body for f in collect_from_journal(journal, severities=None, nodes=None)] == bodies
    report = build_report(journal)["tasks"][0]
    assert report["open_findings"] == len(bodies)
