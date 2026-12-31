"""The read-only plan of `dop plan` and the resume plan a resumed run announces."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from dopflow import __version__
from dopflow.choices import HarnessSwitchMode
from dopflow.engine.context import _task_context, parse_requires
from dopflow.engine.resume_config import diff_run_config, unaccepted_changes
from dopflow.engine.run_files import _running_code_checkout, journaled_spec
from dopflow.journal import ConfigChange, RunState, find_resumable_run
from dopflow.protocols import RouteDecision, RouteRequest, SandboxProvider, Task, WorkspaceProvider
from dopflow.routing import AccountStatus, PolicyRouter, impl_model_of
from dopflow.sandboxes import checkout_of, enforcement_label
from dopflow.schema import EdgeSpec, StepSpec, WorkflowSpec


class ResumePlanItem(BaseModel):
    """Describes what happens to an interrupted node, or a configuration change, when resuming."""

    task_id: str | None = None
    node_id: str
    old_harness: str | None = None
    new_harness: str | None = None
    action: Literal["continue", "park", "takeover", "restart", "warn", "stop", "accept"]
    reason: str
    old_log_path: str | None = None


class PlannedStep(BaseModel):
    flow: str
    step_id: str
    node_type: str
    module: str | None = None
    access: str | None = None
    # how the access level is enforced on this machine: a sandbox provider name or `not enforced`,
    # followed by `push credentials withheld from env` when the node runs with credentials isolated
    enforcement: str | None = None
    lock: str | None = None
    lock_count: int | None = None
    prompt_source: str | None = None
    when: str | None = None
    account: str | None = None
    harness: str | None = None
    model: str | None = None
    effort: str | None = None  # None: the harness's own default, or the model name fixes it
    experiment: str | None = None
    arm: str | None = None
    route: str | None = None  # the key of the route that chose the account
    prefer: str | None = None  # the route's preference that chose the account
    # `<account> by <route key>`, or `no account (<reason>)`, per route the step can take when the
    # paths that lead to it select different ones; `account` and the fields beside it are None then
    route_alternatives: list[str] = Field(default_factory=list)
    # what the routed account adds to the session's settings: its settings files, then
    # `hooks: <event>, …` (`AccountSpec.extra_settings`)
    settings: list[str] = Field(default_factory=list)
    edges: list[str] = Field(default_factory=list)
    # the module's declared outputs, an optional one as `<key> (optional)`; a file-tasks step's `into:`
    outputs: list[str] = Field(default_factory=list)
    # a file-tasks step: the output it reads its task drafts from, and the label templates it adds
    reads: str | None = None
    labels: list[str] = Field(default_factory=list)


class PlanReport(BaseModel):
    """Read-only plan output produced by `build_plan` for `dop plan`."""

    workflow: str
    entry: str
    task: Task | None = None
    experiment: str | None = None
    arm: str | None = None
    flow_override: str | None = None
    accounts: list[AccountStatus] = Field(default_factory=list)
    steps: list[PlannedStep] = Field(default_factory=list)
    worktree: dict[str, Any] = Field(default_factory=dict)
    resume_run_id: str | None = None
    resume_plan: list[ResumePlanItem] = Field(default_factory=list)
    resume_changes: list[ConfigChange] = Field(default_factory=list)
    # the packages of the unit run `dop run` would continue, as its journal recorded them, and the
    # tasks its split left out; None for a run without a plan
    packages: list[list[str]] | None = None
    left_out: list[str] = Field(default_factory=list)
    # what stops the run before it starts: a request of a node that no route of the policy covers
    problems: list[str] = Field(default_factory=list)


def _findings_edge_terms(edge: EdgeSpec) -> str:
    """`max N` plus every adaptive-loop field set away from its default, for `dop plan`."""
    terms = [f"max {edge.max}"]
    if edge.min_severity != "low":
        terms.append(f"min_severity {edge.min_severity}")
    if edge.stop_on_stagnation:
        terms.append("stop_on_stagnation")
    if edge.exhausted != "fail":
        terms.append(f"exhausted {edge.exhausted}")
    if edge.fail_severity is not None:
        terms.append(f"fail_severity {edge.fail_severity}")
    return ", ".join(terms)


def _describe_resume_plan(
    state: RunState,
    *,
    router: PolicyRouter | None,
    harness_override: str | None,
    on_harness_switch: HarnessSwitchMode | None,
    changes: list[ConfigChange] | None = None,
    change_action: Literal["warn", "stop", "accept"] = "warn",
) -> list[ResumePlanItem]:
    items: list[ResumePlanItem] = []
    for change in changes or []:
        reason = f"{change.short_old()} -> {change.short_new()}"
        if change_action == "stop":
            reason += " (resume.on_change: stop; pass --accept-changes to continue)"
        items.append(
            ResumePlanItem(
                task_id=state.only_task,
                node_id=change.item,
                action=change_action,
                reason=reason,
            )
        )
    for key in state.node_order:
        rec = state.nodes.get(key)
        if rec is None or rec.status not in {"running", "waiting"}:
            continue
        old_h = rec.harness
        if not old_h:
            continue
        if harness_override and harness_override != old_h:
            mode: HarnessSwitchMode = on_harness_switch or "takeover"
            if mode == "park":
                items.append(
                    ResumePlanItem(
                        task_id=rec.task_id,
                        node_id=rec.node_id,
                        old_harness=old_h,
                        new_harness=old_h,
                        action="park",
                        reason=f"stays on {old_h}, waiting for its account instead of switching to {harness_override}",
                        old_log_path=rec.log_path,
                    )
                )
            elif mode == "restart":
                items.append(
                    ResumePlanItem(
                        task_id=rec.task_id,
                        node_id=rec.node_id,
                        old_harness=old_h,
                        new_harness=harness_override,
                        action="restart",
                        reason=f"restart requested: keep & reset WIP, start fresh on {harness_override}",
                        old_log_path=rec.log_path,
                    )
                )
            else:
                items.append(
                    ResumePlanItem(
                        task_id=rec.task_id,
                        node_id=rec.node_id,
                        old_harness=old_h,
                        new_harness=harness_override,
                        action="takeover",
                        reason=f"takeover {old_h} -> {harness_override} (keep WIP + pass old log)",
                        old_log_path=rec.log_path,
                    )
                )
            continue

        # Same harness (or no override): sticky resume, or park if account currently blocked
        blocked = False
        block_reason: str | None = None
        if router is not None and rec.account:
            blocked, _, block_reason = router.block_of(rec.account)
        if blocked:
            items.append(
                ResumePlanItem(
                    task_id=rec.task_id,
                    node_id=rec.node_id,
                    old_harness=old_h,
                    new_harness=old_h,
                    action="park",
                    reason=f"parked on {old_h} ({block_reason or 'quota blocked'}); will resume own session",
                    old_log_path=rec.log_path,
                )
            )
        else:
            items.append(
                ResumePlanItem(
                    task_id=rec.task_id,
                    node_id=rec.node_id,
                    old_harness=old_h,
                    new_harness=old_h,
                    action="continue",
                    reason=f"continue sticky session on {old_h} ({rec.model})",
                    old_log_path=rec.log_path,
                )
            )
    return items


RouteHistory = tuple[tuple[str, str | None], ...]
"""`(kind, account)` of the last agent node of a pass and, before it, of the last one of another
route kind: all that `after:` can read from a pass's earlier nodes."""

RouteHistories = dict[str | None, tuple[RouteHistory, ...]]
"""Per checked task (None: the planned task), every history a step can be reached with: one per
combination of the switch cases before it. A task that is absent has run no agent node."""


def _with_node(history: RouteHistory, kind: str, account: str | None) -> RouteHistory:
    """`history` after an agent node of route `kind` ran on `account`."""
    kept = history[:-1] if history and history[-1][0] == kind else history[-1:]
    return (*kept, (kind, account))


def _account_before(history: RouteHistory, kind: str, default: str | None) -> str | None:
    """The account of the last node of a route kind other than `kind`, or `default` when none ran."""
    return next((account for prev_kind, account in reversed(history) if prev_kind != kind), default)


def _merged(alternatives: list[RouteHistories]) -> RouteHistories:
    """Every history of `alternatives`, for a step that any one of them can lead to."""
    keys = dict.fromkeys(key for histories in alternatives for key in histories)
    return {
        key: tuple(dict.fromkeys(h for histories in alternatives for h in histories.get(key, ((),))))
        for key in keys
    }


def build_plan(
    workflow: WorkflowSpec,
    *,
    router: PolicyRouter | None = None,
    task: Task | None = None,
    workspace: WorkspaceProvider | None = None,
    harness_override: str | None = None,
    on_harness_switch: HarnessSwitchMode | None = None,
    runs_dir: Path | None = None,
    base_ref: str = "HEAD",
    sandbox: SandboxProvider | None = None,
    withheld: list[str] | None = None,
    read_only: str | None = None,
    locks: dict[str, int] | None = None,
    check_tasks: list[Task] | None = None,
    workflow_dir: Path | None = None,
    workflow_path: Path | None = None,
    read_task: Callable[[str], Task] | None = None,
) -> PlanReport:
    """Build a strictly read-only execution plan for `dop plan`.

    `workflow_path` is the file `workflow` was read from; with it, the run the plan previews a
    resume of is one that file would continue (`run_of_workflow`): a run outside a wave for a
    workflow without a pool, else a wave run, or for a task the unit run its wave continues.

    `sandbox` is the provider policy.yaml selects under `enforcement.sandbox`; None (`none`)
    marks every access level as not enforced. `withheld` lists the credential variables isolated
    nodes run without; None when credentials are not isolated. `read_only` is
    `enforcement.read_only`; read-only nodes show `disposable checkout` when it is
    `disposable-checkout`, or that they fail when the workspace provider makes no such copies.
    `locks` is policy.yaml's `locks:` map (count per lock name); an unlisted lock counts 1.
    `check_tasks` are the tasks whose agent nodes the report checks for a route (`problems`); the
    planned task is always one of them.
    `read_task` reads the other tasks of a unit run the plan previews a resume of.
    """
    in_wave = workflow.is_wave  # of the file: the journaled workflow of a run may replace `workflow`
    if runs_dir is not None:
        resumable = find_resumable_run(
            runs_dir,
            workflow=workflow.name,
            only_task=task.id if task else None,
            workflow_path=workflow_path,
            in_wave=in_wave,
        )
        if resumable is not None:  # a resume runs the merged workflow the run started with
            started_with = journaled_spec(resumable.run_dir, resumable.read_events())
            if started_with is not None:
                workflow = started_with
    accounts = router.account_statuses() if router else []
    lock_counts = locks if locks is not None else (router.spec.locks if router is not None else {})

    experiment: str | None = None
    arm: str | None = None
    flow_override: str | None = None
    if router and task and not harness_override:
        task_req = RouteRequest(kind="task", tier=task.tier, task_id=task.id)
        exp_match = router.experiment_for(task_req)
        if exp_match is not None:
            experiment, arm, arm_spec, _ = exp_match
            flow_override = arm_spec.flow

    ctx = _task_context(task, fresh=True, outputs={})
    planned: list[PlannedStep] = []
    problems: list[str] = []
    checked = [*(check_tasks or [])]
    if task is not None and all(t.id != task.id for t in checked):
        checked.insert(0, task)

    walked: set[str] = set()
    walking: list[str] = []
    # inside a `parallel` step: per checked task, each history the step starts with and the one its
    # members so far leave; every member routes from the first
    beside: dict[str | None, list[tuple[RouteHistory, RouteHistory]]] | None = None
    unit_ends: list[RouteHistories] = []

    def _route_node(
        histories: RouteHistories, key: str | None, for_task: Task | None, kind: str, tier: str | None
    ) -> list[RouteDecision]:
        """The distinct decisions of the router for a node of `kind`, one per history it can be
        reached with, and add the node to those histories."""
        assert router is not None
        label = impl_model_of(for_task.labels) if for_task else None
        decisions: list[RouteDecision] = []
        reached: list[RouteHistory] = []
        starts = histories.get(key, ((),))
        pairs = [(h, h) for h in starts] if beside is None else beside.setdefault(key, [(h, h) for h in starts])
        for history, end in pairs:
            req = RouteRequest(
                kind=kind,
                tier=tier,
                task_id=for_task.id if for_task else None,
                after_account=_account_before(history, kind, label),
            )
            decision = router.preview(req, harness_override=harness_override)
            reached.append(_with_node(end, kind, decision.account))
            # a wait counts down between two previews, so its length tells no routes apart
            if all(decision.model_copy(update={"wait_seconds": d.wait_seconds}) != d for d in decisions):
                decisions.append(decision)
        if beside is None:
            histories[key] = tuple(dict.fromkeys(reached))
        else:
            beside[key] = [(start, end) for (start, _), end in zip(pairs, reached, strict=True)]
        return decisions

    def _plan_node(
        flow_name: str, step: StepSpec, edges: list[str], histories: RouteHistories, *, listed: bool = True
    ) -> None:
        """Plan the module of `step`: its route, enforcement, lock and outputs. Without `listed`,
        only its routes: the step is in the plan already."""
        assert step.use is not None
        mod = workflow.modules[step.use]
        account_name: str | None = None
        harness_name: str | None = None
        model_name: str | None = None
        step_effort: str | None = None
        step_exp: str | None = None
        step_arm: str | None = None
        step_prefer: str | None = None
        step_route: str | None = None
        step_settings: list[str] = []
        step_alternatives: list[str] = []
        if mod.type == "agent":
            kind, tier = parse_requires(
                mod.requires, ctx, default_tier=task.tier if task else None
            )
            if router:
                decisions = _route_node(histories, None, task, kind, tier)
                for dec in decisions if task is None else []:
                    if dec.refused and dec.reason:
                        # no task to name: the node's own request, with no task's tier
                        problem = f"node {flow_name}/{step.step_id} cannot be routed: {dec.reason}"
                        if problem not in problems:
                            problems.append(problem)
                for other in checked:
                    other_kind, other_tier = parse_requires(
                        mod.requires,
                        _task_context(other, fresh=True, outputs={}),
                        default_tier=other.tier,
                    )
                    for other_dec in _route_node(histories, other.id, other, other_kind, other_tier):
                        if other_dec.refused and other_dec.reason:
                            problem = (
                                f"task {other.id}: node {flow_name}/{step.step_id} cannot be routed: "
                                f"{other_dec.reason}"
                            )
                            if problem not in problems:
                                problems.append(problem)
                if len(decisions) == 1:
                    dec = decisions[0]
                    account_name = dec.account
                    harness_name = dec.harness
                    model_name = dec.model
                    step_effort = dec.effort
                    step_exp = dec.experiment
                    step_arm = dec.arm
                    step_prefer = dec.prefer
                    step_route = dec.route
                    account_spec = router.spec.accounts.get(dec.account) if dec.account else None
                    step_settings = account_spec.extra_settings() if account_spec else []
                else:
                    step_alternatives = [
                        f"{dec.account} by {dec.route or 'every account'}"
                        if dec.account
                        else f"no account ({dec.reason or 'none free'})"
                        for dec in decisions
                    ]
            elif harness_override:
                harness_name = harness_override
        if not listed:
            return
        lock_name = step.lock or mod.lock
        lock_count = lock_counts.get(lock_name, 1) if lock_name else None
        planned.append(
            PlannedStep(
                flow=flow_name,
                step_id=step.step_id,
                node_type=mod.type,
                module=step.use,
                access=mod.access,
                enforcement=enforcement_label(
                    mod.type,
                    mod.access,
                    sandbox,
                    checkout=checkout_of(mod.type, mod.access, read_only, workspace),
                    withheld=withheld,
                ),
                lock=lock_name,
                lock_count=lock_count,
                prompt_source=mod.prompt_source if mod.prompt else None,
                when=step.when,
                account=account_name,
                harness=harness_name,
                model=model_name,
                effort=step_effort,
                experiment=step_exp,
                arm=step_arm,
                route=step_route,
                prefer=step_prefer,
                settings=step_settings,
                route_alternatives=step_alternatives,
                edges=edges,
                outputs=mod.output_labels(),
            )
        )

    def _walk(flow_name: str, histories: RouteHistories) -> RouteHistories:
        """Plan the steps of a flow, those of the flows its pool, subflow, switch and `call` steps
        run included, and return the histories the flow ends with. A flow that several steps run
        is listed once, by the first; a later walk only follows its routes."""
        nonlocal beside
        if flow_name in walking:
            return histories
        listed = flow_name not in walked
        walked.add(flow_name)
        walking.append(flow_name)
        histories = dict(histories)
        called: list[tuple[str, RouteHistories]] = []
        for step in workflow.flows[flow_name]:
            edges: list[str] = []
            if step.on_fail:
                target = step.on_fail.goto or step.on_fail.call or ""
                edges.append(f"on_fail->{target} (max {step.on_fail.max})")
            if step.on_findings:
                target = step.on_findings.goto or step.on_findings.call or ""
                edges.append(f"on_findings->{target} ({_findings_edge_terms(step.on_findings)})")

            if step.type == "file-tasks":
                if not listed:
                    continue
                planned.append(
                    PlannedStep(
                        flow=flow_name,
                        step_id=step.step_id,
                        node_type=step.type,
                        when=step.when,
                        outputs=[step.into or ""],
                        reads=step.from_,
                        labels=list(step.labels or []),
                    )
                )
                continue

            if step.type == "parallel":
                members = step.modules or []
                if listed:
                    planned.append(
                        PlannedStep(
                            flow=flow_name,
                            step_id=step.step_id,
                            node_type=step.type,
                            when=step.when,
                            edges=[f"at least {step.min_delivered} of {len(members)}: {', '.join(members)}"],
                            outputs=[step.into or ""],
                        )
                    )
                beside = {}
                for name in members:
                    _plan_node(flow_name, StepSpec(use=name), [], histories, listed=listed)
                histories.update({key: tuple(dict.fromkeys(e for _, e in pairs)) for key, pairs in beside.items()})
                beside = None
                continue

            if step.type == "switch":
                switch_edges = [f"{val}->{flow}" for val, flow in (step.cases or {}).items()]
                if step.default:
                    switch_edges.append(f"default->{step.default}")
                if listed:
                    planned.append(
                        PlannedStep(
                            flow=flow_name,
                            step_id=step.step_id,
                            node_type=step.type,
                            when=step.when,
                            reads=step.by,
                            edges=switch_edges,
                        )
                    )
                # the run takes one case, so the next step can follow any of them
                cases = [_walk(flow, histories) for flow in step.switch_flows() if flow in workflow.flows]
                if cases:
                    histories = _merged(cases)
                continue

            if step.type in {"pool", "subflow"}:
                target_flow = step.run or ""
                if step.type == "pool" and flow_override and flow_override in workflow.flows:
                    target_flow = flow_override
                if step.type == "pool" and step.split:
                    edges = [*edges, f"split->{step.split}"]
                if listed:
                    planned.append(
                        PlannedStep(
                            flow=flow_name,
                            step_id=step.step_id,
                            node_type=step.type,
                            when=step.when,
                            edges=edges,
                        )
                    )
                if step.type == "pool":
                    # a pool runs each unit in a pass of its own: neither split nor the unit's
                    # nodes share route history with each other or with the enclosing wave flow
                    if step.split in workflow.modules:
                        _plan_node(target_flow, StepSpec(id="split", use=step.split), [], {}, listed=listed)
                    if target_flow in workflow.flows:
                        unit_ends.append(_walk(target_flow, {}))
                elif target_flow in workflow.flows:
                    histories = _walk(target_flow, histories)
                continue

            _plan_node(flow_name, step, edges, histories, listed=listed)
            for edge in (step.on_fail, step.on_findings):
                if listed and edge is not None and edge.call in workflow.flows:
                    called.append((edge.call, dict(histories)))
        for called_flow, call_histories in called:
            _walk(called_flow, call_histories)
        walking.pop()
        return histories

    entry_end = _walk(workflow.entry, {})
    if workflow.scheduler.land is not None:
        # the land flow continues the pass before it: the entry flow's, or a unit's inside a pool
        _walk(workflow.scheduler.land, _merged([entry_end, *unit_ends]))

    wt_info: dict[str, Any] = {}
    if workspace is not None and hasattr(workspace, "describe"):
        lane = f"lane-{task.id}" if task else "lane-0"
        desc = workspace.describe(lane, base_ref)
        wt_info = {
            "provider": workspace.name,
            "lane": lane,
            "path": str(desc.path),
            "exists": desc.exists,
            "branch": getattr(desc, "branch", None),
            "head": getattr(desc, "head", None),
            "dirty": getattr(desc, "dirty", False),
            "ahead_of_base": getattr(desc, "ahead_of_base", None),
        }

    resume_run_id: str | None = None
    resume_plan: list[ResumePlanItem] = []
    resume_changes: list[ConfigChange] = []
    packages: list[list[str]] | None = None
    left_out: list[str] = []
    if runs_dir is not None:
        resumable = find_resumable_run(
            runs_dir,
            workflow=workflow.name,
            only_task=task.id if task else None,
            workflow_path=workflow_path,
            in_wave=in_wave,
        )
        if resumable is not None:
            resume_run_id = resumable.run_id
            resumed_state = resumable.reconstruct()
            packages = resumed_state.packages
            left_out = [f"{e.task}: {e.reason}" for e in resumed_state.left_out]
            events = resumable.read_events()
            wf_sha = hashlib.sha256(workflow.source).hexdigest() if workflow.source is not None else None
            pol_src = getattr(getattr(router, "spec", None), "source", None)
            pol_sha = hashlib.sha256(pol_src).hexdigest() if pol_src is not None else None
            code_commit, _ = _running_code_checkout()
            lane_cwd = Path(wt_info["path"]) if wt_info.get("exists") and wt_info.get("path") else None
            resume_changes = diff_run_config(
                events,
                workflow,
                workflow_dir=workflow_dir or Path.cwd(),
                runs_dir=runs_dir,
                workflow_sha256=wf_sha,
                policy_sha256=pol_sha,
                dopflow_version=__version__,
                dopflow_commit=code_commit,
                cwd=lane_cwd,
                task=task,
                read_task=read_task,
            )
            unaccepted = unaccepted_changes(events, resume_changes)
            change_action: Literal["warn", "stop"] = (
                "stop" if workflow.resume.on_change == "stop" and unaccepted else "warn"
            )
            resume_plan = _describe_resume_plan(
                resumable.reconstruct(),
                router=router,
                harness_override=harness_override,
                on_harness_switch=on_harness_switch,
                changes=resume_changes,
                change_action=change_action,
            )

    return PlanReport(
        workflow=workflow.name,
        entry=workflow.entry,
        task=task,
        experiment=experiment,
        arm=arm,
        flow_override=flow_override,
        accounts=accounts,
        steps=planned,
        worktree=wt_info,
        resume_run_id=resume_run_id,
        resume_plan=resume_plan,
        resume_changes=resume_changes,
        packages=packages,
        left_out=left_out,
        problems=problems,
    )
