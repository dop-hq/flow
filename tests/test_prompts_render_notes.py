"""The shipped prompts render a task's notes, so a ruling there reaches the agent."""

from __future__ import annotations

from pathlib import Path

import pytest

from dopflow.engine.context import _task_context, render_template
from dopflow.protocols import Task
from dopflow.unit_plan import details_of

ROOT = Path(__file__).resolve().parent.parent
RULING = "Ruling: open point 4 (notes): rulings go into the notes."


def _task() -> Task:
    return Task(id="T-1", title="t", meta={"notes": RULING})


@pytest.mark.parametrize("name", ["implement", "review", "security-review"])
def test_flow_prompts_render_the_ruling(name: str) -> None:
    text = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    out = render_template(text, _task_context(_task(), fresh=True, outputs={}))
    assert RULING in out
    assert "bind like the description" in out


@pytest.mark.parametrize("name", ["implementer", "reviewer"])
def test_example_prompts_render_the_ruling(name: str) -> None:
    text = (ROOT / "examples" / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    ctx = _task_context(_task(), fresh=True, outputs={})
    ctx["package"] = {"tasks": ["T-1"], "details": details_of([_task()])}
    out = render_template(text, ctx)
    assert RULING in out
    assert "bind like the description" in out
