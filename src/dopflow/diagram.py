"""Render a validated WorkflowSpec to Mermaid or a self-contained HTML preview."""

from __future__ import annotations

import html
import re

from dopflow.schema import StepSpec, WorkflowSpec

_SAFE = re.compile(r"[^a-zA-Z0-9_]")


def _nid(flow: str, step_id: str) -> str:
    return f"{_SAFE.sub('_', flow)}__{_SAFE.sub('_', step_id)}"


def _label(wf: WorkflowSpec, step: StepSpec) -> str:
    if step.type == "pool":
        conc = f", max {step.concurrency}" if step.concurrency else ""
        return f"{step.step_id} (pool{conc})"
    if step.type == "subflow":
        return f"{step.step_id} (subflow: {step.run})"
    if step.type == "switch":
        return f"{step.step_id} (switch: {step.by})"
    if step.type == "file-tasks":
        labels = f"<br/>labels: {', '.join(step.labels)}" if step.labels else ""
        return f"{step.step_id} (file-tasks)<br/>from: {step.from_}<br/>into: {step.into}{labels}"
    if step.type == "parallel":
        members = "".join(f"<br/>{name}" for name in step.modules or [])
        return f"{step.step_id} (parallel, min {step.min_delivered}){members}<br/>into: {step.into}"
    assert step.use is not None  # validated by WorkflowSpec
    mod = wf.modules[step.use]
    suffix = f", {mod.access}" if mod.type == "agent" else ""
    optional = f"<br/>optional: {', '.join(mod.optional_outputs)}" if mod.optional_outputs else ""
    return f"{step.step_id} ({mod.type}{suffix}){optional}"


def _edge_lines(wf: WorkflowSpec, flow_name: str) -> list[str]:
    """The `on_fail` and `on_findings` edges of a flow; each edge has call and `then` nodes of its own."""
    steps = wf.flows[flow_name]
    index = {s.step_id: i for i, s in enumerate(steps)}
    lines: list[str] = []

    def then_arrow(src: str, label: str, then: str, key: str, after: int) -> None:
        """Draws where the flow goes on from `src`; a `then` module goes on after step `after`."""
        if then in index:
            lines.append(f'        {src} -. "{label}" .-> {_nid(flow_name, then)}')
            return
        then_id = _nid(flow_name, f"then_{key}_{then}")
        lines.append(f'        {then_id}["{then} (then)"]')
        lines.append(f'        {src} -. "{label}" .-> {then_id}')
        if after + 1 < len(steps):
            lines.append(f"        {then_id} -.-> {_nid(flow_name, steps[after + 1].step_id)}")

    for idx, step in enumerate(steps):
        src = _nid(flow_name, step.step_id)
        for kind, edge in (("fail", step.on_fail), ("findings", step.on_findings)):
            if not edge:
                continue
            tag = f"{kind} (max {edge.max}{', park' if edge.park else ''})"
            key = f"{step.step_id}_{kind}"
            if edge.goto:
                dst = _nid(flow_name, edge.goto)
                lines.append(f'        {src} -. "{tag}" .-> {dst}')
                target = index[edge.goto]
                # the engine takes a goto's `then` only once a module step passes
                if edge.then and steps[target].use is not None:
                    label = f"then (after {kind} of {step.step_id})"
                    then_arrow(dst, label, edge.then, key, target)
            elif edge.call:
                call_id = _nid(flow_name, f"call_{key}_{edge.call}")
                lines.append(f'        {call_id}["{edge.call} (call)"]')
                lines.append(f'        {src} -. "{tag}" .-> {call_id}')
                if edge.then is None:  # the step that took the edge runs again
                    lines.append(f"        {call_id} -.-> {src}")
                else:
                    then_arrow(call_id, "then", edge.then, key, idx)
    return lines


def to_mermaid(wf: WorkflowSpec) -> str:
    """Renders all flows of a WorkflowSpec as a Mermaid flowchart."""
    lines = ["flowchart LR"]
    for flow_name, steps in wf.flows.items():
        safe_flow = _SAFE.sub("_", flow_name)
        lines.append(f'    subgraph {safe_flow}["Flow: {flow_name}"]')
        lines.append("        direction LR")
        for step in steps:
            nid = _nid(flow_name, step.step_id)
            lbl = _label(wf, step).replace('"', "'")
            if step.type == "file-tasks":  # a control step that writes the board: a hexagon
                lines.append(f'        {nid}{{{{"{lbl}"}}}}')
            elif step.type == "switch":  # a branching control step: a diamond
                lines.append(f'        {nid}{{"{lbl}"}}')
            else:
                lines.append(f'        {nid}["{lbl}"]')
        for idx in range(len(steps) - 1):
            src = _nid(flow_name, steps[idx].step_id)
            dst = _nid(flow_name, steps[idx + 1].step_id)
            cond = steps[idx + 1].when
            if cond:
                safe_cond = cond.replace('"', "'")
                lines.append(f'        {src} -- "when: {safe_cond}" --> {dst}')
            else:
                lines.append(f"        {src} --> {dst}")
        lines.extend(_edge_lines(wf, flow_name))
        lines.append("    end")

    # Link pool/subflow/switch steps to the first step of their target flows
    for flow_name, steps in wf.flows.items():
        for step in steps:
            if step.type in {"pool", "subflow"} and step.run and step.run in wf.flows:
                src = _nid(flow_name, step.step_id)
                dst = _nid(step.run, wf.flows[step.run][0].step_id)
                lines.append(f'    {src} -. "runs {step.run}" .-> {dst}')
            elif step.type == "switch":
                src = _nid(flow_name, step.step_id)
                labels_by_flow: dict[str, list[str]] = {}
                for val, target in (step.cases or {}).items():
                    labels_by_flow.setdefault(target, []).append(val)
                if step.default:
                    labels_by_flow.setdefault(step.default, []).append("default")
                for target, vals in labels_by_flow.items():
                    if target in wf.flows:
                        dst = _nid(target, wf.flows[target][0].step_id)
                        tag = ", ".join(vals).replace('"', "'")
                        lines.append(f'    {src} -. "{tag}" .-> {dst}')
    return "\n".join(lines) + "\n"


def to_html(wf: WorkflowSpec) -> str:
    """Renders a self-contained HTML page showing the workflow's Mermaid diagram."""
    mmd = to_mermaid(wf)
    title = html.escape(f"dopflow — {wf.name}")
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>{title}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 24px; background: #0f1115; color: #e6e8ee; }}
    h1 {{ font-size: 1.25rem; font-weight: 600; margin-bottom: 16px; }}
    .mermaid {{ background: #161a22; padding: 20px; border-radius: 10px; overflow: auto; }}
  </style>
</head>
<body>
  <h1>{title}</h1>
  <pre class="mermaid">
{html.escape(mmd)}
  </pre>
  <script type="module">
    import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";
    mermaid.initialize({{ startOnLoad: true, theme: "dark" }});
  </script>
</body>
</html>
"""
