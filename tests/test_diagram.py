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
    assert 'runs task-steps' in mmd
    assert 'findings (max 2)' in mmd

    page = to_html(wf)
    assert "<title>dopflow — build</title>" in page
    assert "mermaid" in page


def _edge_workflow(tmp_path: Path, then: str) -> str:
    path = tmp_path / "workflow.yaml"
    path.write_text(
        f"""
name: edges
modules:
  a: {{type: exec, cmd: "true"}}
  b: {{type: exec, cmd: "true"}}
  r: {{type: exec, cmd: "true"}}
  t: {{type: exec, cmd: "true"}}
flows:
  build:
    - use: a
      on_fail: {{call: fix, max: 2{then}}}
    - use: b
  fix:
    - use: r
""",
        encoding="utf-8",
    )
    return to_mermaid(load_workflow(path))


def test_call_edge_returns_to_the_calling_step_without_then(tmp_path: Path) -> None:
    mmd = _edge_workflow(tmp_path, "")
    assert "build__call_a_fix -.-> build__a\n" in mmd
    assert '"then"' not in mmd


def test_call_edge_returns_to_the_then_step(tmp_path: Path) -> None:
    mmd = _edge_workflow(tmp_path, ", then: b")
    assert 'build__call_a_fix -. "then" .-> build__b\n' in mmd
    assert "build__call_a_fix -.-> build__a" not in mmd


def test_call_edge_runs_a_then_module_and_goes_on_after_the_calling_step(tmp_path: Path) -> None:
    mmd = _edge_workflow(tmp_path, ", then: t")
    assert 'build__then_a_t["t (then)"]' in mmd
    assert 'build__call_a_fix -. "then" .-> build__then_a_t\n' in mmd
    assert "build__then_a_t -.-> build__b\n" in mmd
    assert "build__call_a_fix -.-> build__a" not in mmd
