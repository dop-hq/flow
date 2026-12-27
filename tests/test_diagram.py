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
    assert "build__call_a_fail_fix -.-> build__a\n" in mmd
    assert '"then"' not in mmd


def test_call_edge_returns_to_the_then_step(tmp_path: Path) -> None:
    mmd = _edge_workflow(tmp_path, ", then: b")
    assert 'build__call_a_fail_fix -. "then" .-> build__b\n' in mmd
    assert "build__call_a_fail_fix -.-> build__a" not in mmd


def test_call_edge_runs_a_then_module_and_goes_on_after_the_calling_step(tmp_path: Path) -> None:
    mmd = _edge_workflow(tmp_path, ", then: t")
    assert 'build__then_a_fail_t["t (then)"]' in mmd
    assert 'build__call_a_fail_fix -. "then" .-> build__then_a_fail_t\n' in mmd
    assert "build__then_a_fail_t -.-> build__b\n" in mmd
    assert "build__call_a_fail_fix -.-> build__a" not in mmd


def _build_workflow(tmp_path: Path, steps: str) -> str:
    path = tmp_path / "workflow.yaml"
    path.write_text(
        f"""
name: edges
modules:
  a: {{type: exec, cmd: "true"}}
  b: {{type: exec, cmd: "true"}}
  c: {{type: exec, cmd: "true"}}
  r: {{type: exec, cmd: "true", outputs: [r.findings]}}
  t: {{type: exec, cmd: "true"}}
flows:
  build:
{steps}
  fix:
    - use: t
""",
        encoding="utf-8",
    )
    return to_mermaid(load_workflow(path))


def test_on_fail_and_on_findings_calling_one_flow_each_get_a_call_node(tmp_path: Path) -> None:
    mmd = _build_workflow(
        tmp_path,
        """    - use: r
      on_fail: {call: fix, max: 1, then: c}
      on_findings: {call: fix, max: 2}
    - use: b
    - use: c""",
    )
    assert 'build__r -. "fail (max 1)" .-> build__call_r_fail_fix\n' in mmd
    assert 'build__r -. "findings (max 2)" .-> build__call_r_findings_fix\n' in mmd
    assert 'build__call_r_fail_fix -. "then" .-> build__c\n' in mmd
    assert "build__call_r_findings_fix -.-> build__r\n" in mmd
    assert "build__call_r_fail_fix -.-> build__r" not in mmd
    assert 'build__call_r_findings_fix -. "then"' not in mmd


def test_two_edges_with_one_then_module_each_get_a_then_node(tmp_path: Path) -> None:
    mmd = _build_workflow(
        tmp_path,
        """    - use: r
      on_fail: {call: fix, max: 1, then: t}
      on_findings: {call: fix, max: 1, then: t}
    - use: b""",
    )
    for kind in ("fail", "findings"):
        assert f'build__call_r_{kind}_fix -. "then" .-> build__then_r_{kind}_t\n' in mmd
        assert f"build__then_r_{kind}_t -.-> build__b\n" in mmd


def test_goto_edge_goes_on_at_the_then_step_after_the_target(tmp_path: Path) -> None:
    mmd = _build_workflow(
        tmp_path,
        """    - use: a
    - use: b
    - use: c
      on_fail: {goto: a, then: c, max: 1}""",
    )
    assert 'build__a -. "then (after fail of c)" .-> build__c\n' in mmd


def test_goto_edge_runs_a_then_module_and_goes_on_after_the_target(tmp_path: Path) -> None:
    mmd = _build_workflow(
        tmp_path,
        """    - use: a
    - use: b
    - use: r
      on_findings: {goto: a, then: t, max: 1}""",
    )
    assert 'build__then_r_findings_t["t (then)"]' in mmd
    assert 'build__a -. "then (after findings of r)" .-> build__then_r_findings_t\n' in mmd
    assert "build__then_r_findings_t -.-> build__b\n" in mmd


def test_goto_edge_to_a_control_step_draws_no_then(tmp_path: Path) -> None:
    # the engine takes a goto's then only once a module step passes
    mmd = _build_workflow(
        tmp_path,
        """    - id: sub
      type: subflow
      run: fix
    - use: b
      on_fail: {goto: sub, then: b, max: 1}""",
    )
    assert '"then' not in mmd
