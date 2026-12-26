"""Configuration fingerprints and resume comparison against the interrupted run."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dopflow.engine.context import _task_context, prompt_bases, render_template
from dopflow.journal import (
    ConfigChange,
    EventJournal,
    JournalEvent,
    NodeStartedEvent,
    ResumeChangesAcceptedEvent,
    RunStartedEvent,
    UnitRunStartedEvent,
    node_key,
    reconstruct_state,
)
from dopflow.prompt_files import prompt_files
from dopflow.protocols import Task
from dopflow.schema import ModuleSpec, WorkflowSpec


def _prompt_bytes(
    mod: ModuleSpec, dirs: Sequence[Path], *, cwd: Path | None, prompt_ref: str | None, resume: bool = False
) -> bytes | None:
    """Raw content of `mod`'s prompt file (its `resume_prompt` file with `resume`), read from the
    same base directories `_resolve_prompt` searches; None when the module has no such file on disk."""
    template = (mod.resume_prompt if resume else mod.prompt) or ""
    ref = prompt_ref if prompt_ref is not None else template
    if not ref:
        return None
    try:
        file = next(prompt_files(ref, prompt_bases(mod, dirs, cwd), template=template), None)
        return None if file is None else file.read_bytes()
    except OSError:
        return None


def _unset_fields(mod: ModuleSpec) -> set[str]:
    """The module fields its fingerprint leaves out: `description`, which changes nothing a node
    does, and the fields added later, while they are empty."""
    return {"description"} | {name for name in ("resume_prompt", "recorded_outputs") if not getattr(mod, name)}


def module_fingerprint(
    mod: ModuleSpec,
    workflow_dir: Path,
    *,
    base_dirs: Sequence[Path] = (),
    cwd: Path | None = None,
    prompt_ref: str | None = None,
    resume_prompt_ref: str | None = None,
) -> str:
    """Deterministic sha256 hex digest of a module's definition and its prompt files' content
    (the `resume_prompt` file too, for a module that names one)."""
    dirs = (workflow_dir, *base_dirs)
    raw_prompt = _prompt_bytes(mod, dirs, cwd=cwd, prompt_ref=prompt_ref)
    payload: dict[str, Any] = {
        # fields left at their default are left out, so a module written before they existed keeps its digest
        "module": mod.model_dump(mode="json", exclude=_unset_fields(mod)),
        "output_shapes": dict(sorted(mod.output_shapes.items())),
        "prompt_sha256": hashlib.sha256(raw_prompt).hexdigest() if raw_prompt is not None else None,
    }
    if mod.resume_prompt:
        raw_resume = _prompt_bytes(mod, dirs, cwd=cwd, prompt_ref=resume_prompt_ref, resume=True)
        payload["resume_prompt_sha256"] = hashlib.sha256(raw_resume).hexdigest() if raw_resume is not None else None
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _pool_split(events: list[JournalEvent], workflow: WorkflowSpec, runs_dir: Path) -> str | None:
    """The `split:` module of the pool that started the unit run of `events`, as the wave run's
    journal names that pool; None for any other run and for a pool without `split:`."""
    start = next((ev for ev in events if isinstance(ev, RunStartedEvent)), None)
    if start is None or start.wave_run is None:
        return None
    wave = EventJournal(runs_dir / start.wave_run)
    if not wave.events_path.is_file():
        return None
    pool_nid = next(
        (e.node_id for e in wave.read_events() if isinstance(e, UnitRunStartedEvent) and e.run_id == start.run_id), None
    )
    return next(
        (s.split for flow, steps in workflow.flows.items() for s in steps if f"{flow}/{s.step_id}" == pool_nid), None
    )


def workflow_nodes(workflow: WorkflowSpec, *, split: str | None = None) -> dict[str, ModuleSpec | None]:
    """Every node id (`<flow>/<step_id>`, `<flow>/<step_id>__<call>`, `<flow>/<then>`) defined by
    `workflow`, mapped to its `ModuleSpec` (or None for control steps such as `file-tasks` and `pool`).

    With `split`, the module of a pool's unit plan, also `<flow>/split` of every flow: the unit run
    journals that node under its lead task's flow, which is the pool's flow or the flow of an
    experiment arm, and the policy may name any flow for an arm."""
    nodes: dict[str, ModuleSpec | None] = {}
    for flow_name, steps in workflow.flows.items():
        step_ids = {s.step_id for s in steps}
        for step in steps:
            nid = f"{flow_name}/{step.step_id}"
            if step.use and step.use in workflow.modules:
                nodes[nid] = workflow.modules[step.use]
            elif step.type in {"file-tasks", "pool"}:
                nodes[nid] = None
            for edge in (step.on_fail, step.on_findings):
                if edge is None:
                    continue
                if edge.call and edge.call in workflow.modules:
                    nodes[f"{flow_name}/{step.step_id}__{edge.call}"] = workflow.modules[edge.call]
                if edge.then and edge.then in workflow.modules and edge.then not in step_ids:
                    nodes[f"{flow_name}/{edge.then}"] = workflow.modules[edge.then]
    if split is not None:
        nodes.update({f"{flow_name}/split": workflow.modules[split] for flow_name in workflow.flows})
    return nodes


def diff_run_config(
    events: list[JournalEvent],
    workflow: WorkflowSpec,
    *,
    workflow_dir: Path,
    runs_dir: Path,
    workflow_sha256: str | None = None,
    policy_sha256: str | None = None,
    dopflow_version: str | None = None,
    dopflow_commit: str | None = None,
    cwd: Path | None = None,
    task: Task | None = None,
) -> list[ConfigChange]:
    """Configuration differences between the interrupted run's first `run_started` and journaled
    node fingerprints, and the configuration at this resume."""
    first_start = next((ev for ev in events if isinstance(ev, RunStartedEvent)), None)
    if first_start is None:
        return []

    changes: list[ConfigChange] = []
    recorded_env = first_start.dopflow_version is not None or first_start.workflow_file is not None

    old_wf = first_start.workflow_file.sha256 if first_start.workflow_file is not None else None
    if old_wf is not None and old_wf != workflow_sha256:
        changes.append(ConfigChange(item="workflow", old=old_wf, new=workflow_sha256))

    old_pol = first_start.policy_file.sha256 if first_start.policy_file is not None else None
    if old_pol != policy_sha256 and (old_pol is not None or recorded_env):
        changes.append(ConfigChange(item="policy", old=old_pol, new=policy_sha256))

    old_ver = first_start.dopflow_version
    if old_ver is not None and dopflow_version is not None and old_ver != dopflow_version:
        changes.append(ConfigChange(item="dopflow_version", old=old_ver, new=dopflow_version))

    old_commit = first_start.dopflow_commit
    if old_commit != dopflow_commit and (old_commit is not None or first_start.dopflow_version is not None):
        changes.append(ConfigChange(item="dopflow_commit", old=old_commit, new=dopflow_commit))

    # First journaled `node_started` per node key, preserving journal order
    journaled_nodes: dict[str, tuple[str, str, str | None]] = {}
    for ev in events:
        if isinstance(ev, NodeStartedEvent):
            key = node_key(ev.node_id, ev.task_id)
            if key not in journaled_nodes or journaled_nodes[key][2] is None and ev.fingerprint is not None:
                journaled_nodes[key] = (ev.node_id, ev.node_type, ev.fingerprint)

    current_nodes = workflow_nodes(workflow, split=_pool_split(events, workflow, runs_dir))
    ctx: dict[str, Any] | None = None
    for key, (nid, node_type, old_fp) in journaled_nodes.items():
        if nid not in current_nodes:
            changes.append(ConfigChange(item=f"node:{key}", old=old_fp or "present", new=None))
            continue
        mod = current_nodes[nid]
        if mod is None:
            if node_type not in {"file-tasks", "pool"}:
                changes.append(ConfigChange(item=f"node:{key}", old=old_fp or node_type, new="control"))
            continue
        if old_fp is None:
            continue
        prompt_ref = mod.prompt
        if prompt_ref and "{{" in prompt_ref and task is not None:
            if ctx is None:
                ctx = _task_context(task, fresh=False, outputs=reconstruct_state(events).outputs)
            prompt_ref = render_template(prompt_ref, ctx)
        resume_ref = mod.resume_prompt
        if resume_ref and "{{" in resume_ref and task is not None:
            if ctx is None:
                ctx = _task_context(task, fresh=False, outputs=reconstruct_state(events).outputs)
            resume_ref = render_template(resume_ref, ctx)
        new_fp = module_fingerprint(
            mod,
            workflow_dir,
            base_dirs=workflow.prompt_dirs(workflow_dir)[1:],
            cwd=cwd,
            prompt_ref=prompt_ref,
            resume_prompt_ref=resume_ref,
        )
        if new_fp != old_fp:
            changes.append(ConfigChange(item=f"node:{key}", old=old_fp, new=new_fp))

    return changes


def unaccepted_changes(events: list[JournalEvent], changes: list[ConfigChange]) -> list[ConfigChange]:
    """The entries of `changes` that no `resume_changes_accepted` event in `events` already accepted."""
    accepted = {
        (c.item, c.old, c.new)
        for ev in events
        if isinstance(ev, ResumeChangesAcceptedEvent)
        for c in ev.changes
    }
    return [c for c in changes if (c.item, c.old, c.new) not in accepted]
