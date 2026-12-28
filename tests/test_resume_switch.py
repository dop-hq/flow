"""A `switch` step of a called flow that runs again after a park or a wave resume branches on the
output of that run, not on the `switch_taken` the earlier one journaled."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_resume_when import FAIL, Script, _events, _exec, _out, _run, _workflow

from dopflow.engine import ExecResult
from dopflow.journal import SwitchTakenEvent
from dopflow.schema import WorkflowSpec


def _repair_flow(**pick: Any) -> WorkflowSpec:
    modules = _exec("gate", "fix-a", "fix-b")
    modules["triage"] = {"type": "exec", "cmd": "triage", "outputs": [{"name": "triage.kind", "enum": ["a", "b"]}]}
    switch = {"id": "pick", "type": "switch", "by": "triage.kind", "cases": {"a": "flow-a", "b": "flow-b"}}
    return _workflow(
        modules,
        {
            "build": [{"use": "gate", "on_fail": {"call": "repair", "max": 3, "park": True}}],
            "repair": [{"use": "triage"}, {**switch, **pick}],
            "flow-a": [{"use": "fix-a"}],
            "flow-b": [{"use": "fix-b"}],
        },
    )


def _park_then_resume(wf: WorkflowSpec, tmp_path: Path, gate: list[ExecResult]) -> Script:
    """Parks `gate` after `triage` said `a` and `fix-a` failed, then resumes with `triage` saying `b`
    and `gate` returning `gate`; the commands of the resume."""
    kinds = [ExecResult(0, stdout=_out(triage__kind=k)) for k in ("a", "b")]
    execs = Script(gate=[FAIL], triage=kinds, **{"fix-a": [FAIL], "fix-b": [FAIL]})
    assert not _run(wf, tmp_path, execs=execs).ok
    assert execs.calls == ["gate", "triage", "fix-a"]

    execs.calls.clear()
    execs.results["gate"] = list(gate)
    _run(wf, tmp_path, execs=execs)
    return execs


def _switched(tmp_path: Path) -> list[tuple[str, str]]:
    return [(e.value, e.target) for e in _events(tmp_path) if isinstance(e, SwitchTakenEvent)]


def test_a_switch_of_a_flow_called_again_after_a_park_branches_on_the_new_value(tmp_path: Path) -> None:
    execs = _park_then_resume(_repair_flow(), tmp_path, [FAIL])

    assert execs.calls == ["gate", "triage", "fix-b"]
    assert _switched(tmp_path) == [("a", "flow-a"), ("b", "flow-b")]


def test_a_switch_taken_before_a_park_does_not_force_its_false_when_after_it(tmp_path: Path) -> None:
    execs = _park_then_resume(_repair_flow(when="triage.kind == 'a'"), tmp_path, [FAIL, ExecResult(0)])

    assert execs.calls == ["gate", "triage", "gate"]
    assert _switched(tmp_path) == [("a", "flow-a")]
