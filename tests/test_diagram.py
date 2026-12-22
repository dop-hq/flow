from pathlib import Path

from dopflow.diagram import to_html, to_mermaid
from dopflow.schema import load_workflow

EXAMPLES = Path(__file__).parent.parent / "examples"
FIXTURES = Path(__file__).parent / "fixtures"


def test_mermaid_and_html_render_example_workflow() -> None:
    wf = load_workflow(EXAMPLES / "build.yaml")
    mmd = to_mermaid(wf)
    assert mmd.startswith("flowchart LR\n")
    assert 'subgraph build["Flow: build"]' in mmd
    assert 'subgraph task_steps["Flow: task-steps"]' in mmd
    assert 'runs unit-controller-flow' in mmd
    assert 'findings (max 2)' in mmd

    page = to_html(wf)
    assert "<title>dopflow — build</title>" in page
    assert "mermaid" in page
