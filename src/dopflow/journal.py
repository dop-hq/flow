"""Append-only event journal (`events.jsonl`) and deterministic crash-resume reconstruction."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Collection, Container, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

import yaml
from pydantic import BaseModel, Field, TypeAdapter

from dopflow.actor import Actor, git_actor
from dopflow.jsonl import append_line, read_records
from dopflow.ownership import OwnedElsewhere, run_lock
from dopflow.plain_console import printable
from dopflow.processes import process_identity
from dopflow.protocols import TaskPark, TokenUsage
from dopflow.schema import UNCHECKED_PLUGINS, RouteOverride, journaled_workflow_spec
from dopflow.unit_plan import LeftOut, Package, describe


def utc_now_iso() -> str:
    """Current UTC timestamp in ISO-8601 (`...Z`)."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def epoch_utc(epoch: float) -> str:
    """An epoch time as `utc_now_iso` writes one, to the microsecond."""
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")


def epoch_iso(epoch_s: int) -> str:
    """An epoch time in seconds as an ISO-8601 UTC timestamp."""
    return datetime.fromtimestamp(epoch_s, tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


RUN_ID_SUFFIX_HEX = 4


def new_run_id(now: datetime | None = None, *, runs_dir: Path | None = None) -> str:
    """A readable, sortable, unique run identifier: UTC date, UTC time to the minute and a short
    random suffix (`20261209-1429-9fda`).

    With `runs_dir`, the id is reserved by creating its run directory; a suffix whose directory
    exists already is drawn again, so two runs that start in the same minute get distinct ids.
    """
    dt = (now or datetime.now(UTC)).astimezone(UTC)
    stem = dt.strftime("%Y%m%d-%H%M")
    while True:
        run_id = f"{stem}-{uuid.uuid4().hex[:RUN_ID_SUFFIX_HEX]}"
        if runs_dir is None:
            return run_id
        runs_dir.mkdir(parents=True, exist_ok=True)
        try:
            (runs_dir / run_id).mkdir()
        except FileExistsError:
            continue
        return run_id


_RUN_ID_NEW = re.compile(r"^(\d{8}-\d{4})(?:-[0-9a-f]+)?$")
_RUN_ID_OLD = re.compile(r"^(\d{8}T\d{6}Z)(?:-[0-9a-f]+)?$")


def run_id_time(run_id: str) -> datetime | None:
    """The UTC start time a run id names, for both id forms: `20261209-1429-9fda` (to the minute)
    and the older `20261209T142905Z-9fdadbad` (to the second); either without its suffix names
    that time (`20261209-1429`). None for any other name."""
    for pattern, fmt in ((_RUN_ID_NEW, "%Y%m%d-%H%M"), (_RUN_ID_OLD, "%Y%m%dT%H%M%SZ")):
        m = pattern.match(run_id)
        if m:
            try:
                return datetime.strptime(m.group(1), fmt).replace(tzinfo=UTC)
            except ValueError:
                return None
    return None


_NO_TIME = datetime.min.replace(tzinfo=UTC)


def run_order_key(run_id: str) -> tuple[datetime, str]:
    """Sort key that orders runs of both id forms by their UTC start time, ties by the id string.
    A name that is no run id sorts first."""
    return (run_id_time(run_id) or _NO_TIME, run_id)


def check_run_id(run_id: str, option: str | None = None) -> str:
    """Return `run_id` when it names a run time, else raise `ValueError`."""
    if run_id_time(run_id) is None:
        prefix = f"{option} " if option else ""
        raise ValueError(f"{prefix}{run_id} is no run id (20261209-1429-9fda or 20261209T142905Z-9fdadbad)")
    return run_id


def attempt_ref(
    run_id: str | None, task_id: str | None, node: str, attempt: int
) -> str:
    """The reference of one node attempt: `<run>/<task>/<node>#<attempt>`, with `node` the step's
    name as configured in the workflow (`20261209-1429-9fda/TASK-0033/implement#2`).

    A display whose context already names the run or the task passes None for it and the part is
    dropped (`20261209-1429-9fda/implement#2` in a comment on the task itself). The runner is not
    part of the reference: it can change between attempts and is shown beside it (`runner_label`).
    """
    parts = [p for p in (run_id, task_id) if p]
    return "/".join([*parts, f"{node}#{attempt}"])


def runner_label(harness: str | None, model: str | None, effort: str | None = None) -> str | None:
    """The runner of an attempt as shown beside its reference (`claude:sonnet`, or
    `claude:sonnet/medium` with an effort); None without a harness (a node no agent ran)."""
    if not harness:
        return None
    label = f"{harness}:{model or 'default'}"
    return f"{label}/{effort}" if effort else label


def step_cost_text(known: float | None, estimated: float | None) -> str:
    """The cost of one step in a list of them: `$0.94`, an estimate as `~$0.44`; empty without any."""
    parts = [f"${known:.2f}"] if known is not None else []
    return " + ".join([*parts, *([f"~${estimated:.2f}"] if estimated is not None else [])])


def agent_route_text(
    harness: str | None, model: str | None, effort: str | None = None, account: str | None = None
) -> str | None:
    """Harness, model, effort and account an agent attempt ran with, as the board notes show them
    (`claude/sonnet-medium via claude-sub`); None without a harness (a node no agent ran)."""
    if not harness:
        return None
    text = f"{harness}/{model or 'default'}"
    if effort:
        text += f"-{effort}"
    return text + (f" via {account}" if account else "")


def node_key(node_id: str, task_id: str | None = None) -> str:
    """Composite lookup key of a node execution for an optional task."""
    return f"{task_id}::{node_id}" if task_id else node_id


def board_task(task_id: str | None, run_id: str) -> str | None:
    """The task of an event with `task_id` in the journal of run `run_id`; None when the event is the
    run's own. A wave run journals its own steps with its run id as `task_id`."""
    return None if task_id == run_id else task_id


def scope_key(flow: str, task_id: str | None = None) -> str:
    """Key of one flow instance (a flow run for a task)."""
    return f"{task_id}::{flow}" if task_id else flow


# ------------------------------------------------------------------ events


class CommitSize(BaseModel):
    """The size of the commits a node added on top of the HEAD it started on: the files they
    change and their added and deleted lines (a binary file counts 0 lines)."""

    files: int
    added: int
    deleted: int


class _BaseEvent(BaseModel):
    ts: str = Field(default_factory=utc_now_iso)


class TaskAsRead(BaseModel):
    """The task text a run was given, as the task provider returned it."""

    id: str
    title: str
    description: str = ""
    criteria: list[str] = Field(default_factory=list)
    definition_of_done: list[str] = Field(default_factory=list)
    notes: Any = None  # the provider's notes as it keeps them: a text or a list of entries
    meta: dict[str, Any] = Field(default_factory=dict)  # `Task.meta` whole; dopflow reads no key of it here


class SourceFile(BaseModel):
    """A file a run started from: its path, the sha256 of its content, and the run-relative path
    of the copy kept under `artifacts/`."""

    path: str
    sha256: str
    copy_path: str
    extends: list[str] | None = None
    """The base files of a workflow with `extends`, nearest first; the copy then holds the merged
    workflow, which a resume of the run runs."""


class RunBase(BaseModel):
    """The base a run lands on, resolved once at its first start: the name that follows it as it
    moves (`--base-ref`, `HEAD` read as the branch the base checkout was on), its commit then, the
    branch of the base checkout a landing writes (None for a detached HEAD, or a workspace
    provider that cannot tell), and the `--base-ref` value itself, which `{{base.ref}}` of
    `scheduler.land_branch` reads."""

    name: str
    commit: str | None = None
    branch: str | None = None
    ref: str | None = None


class RunStartedEvent(_BaseEvent):
    """A run starts or resumes. Every start journals what the run was given at that moment: the
    task as read, the workflow the engine parsed and the policy file (hashed and copied), the
    dopflow version, the commit of the running dopflow code with its dirty flag, and the commit
    the lane was cut from.

    A wave run journals `wave_units`, the units of the wave as the intake admitted them when it
    started; a unit run journals `wave_run`, the wave run that started it, and `wave_outputs`, the
    outputs of the wave steps that ended before its pool, which it reads as its own. `wave_unit_tasks`
    lists the tasks of each wave unit, and `unit_tasks` the tasks of a unit run, in the order its
    passes run them; both are absent for units of one task (the unit's id is its task's id).

    `run_base` is the base of a wave run or a run outside a wave: the first start resolves it and
    every later one journals it again. A unit run has none, as it lands on its wave lane."""

    event: Literal["run_started"] = "run_started"
    run_id: str
    workflow: str
    entry: str
    only_task: str | None = None
    resumed: bool = False
    task: TaskAsRead | None = None
    workflow_file: SourceFile | None = None
    policy_file: SourceFile | None = None  # absent when the run has no policy.yaml
    dopflow_version: str | None = None
    # the commit of the git checkout the running dopflow code was imported from, and whether that
    # checkout had uncommitted changes; absent for an installed dopflow outside a checkout
    dopflow_commit: str | None = None
    dopflow_dirty: bool | None = None
    base_commit: str | None = None
    base_name: str | None = None
    run_base: RunBase | None = None
    wave_units: list[str] | None = None
    wave_unit_tasks: dict[str, list[str]] | None = None
    # the `--intake` clauses the run started with; a continued run keeps them. Absent without any
    intake_filters: list[str] | None = None
    # the task `dop run --only` started this wave for; its pools take in no other unit
    wave_only: str | None = None
    wave_run: str | None = None
    wave_outputs: dict[str, Any] | None = None
    # the name of the folder the run works in, as the workspace provider gave it
    worktree: str | None = None
    # the workflow's outputs declared with `record: true`, which `dop report` lists per task
    recorded_outputs: list[str] | None = None
    unit_tasks: list[str] | None = None
    # `--prefer` and `--route` of this start: what the router takes in place of the policy's routes
    # and preference for the first choice of an account; absent without them
    route_override: RouteOverride | None = None
    # who started or resumed the run: git `user.name` and `user.email`; present only when the
    # workflow sets `journal.actor`
    actor: Actor | None = None


class KeptOut(BaseModel):
    """A task a pool's `items:` names and the intake keeps out of the pool, with the reason."""

    task: str
    reason: str


class PoolStartedEvent(_BaseEvent):
    """A wave run's pool step fixed its units: the unit IDs it starts a unit run for, the `items:`
    it read them from, and each task those items name that the intake keeps out, with the reason."""

    event: Literal["pool_started"] = "pool_started"
    node_id: str
    units: list[str]
    items: str | None = None
    kept_out: list[KeptOut] = Field(default_factory=list)
    unit_tasks: dict[str, list[str]] = Field(default_factory=dict)
    """The tasks of each unit, in the order the unit's passes run them; absent for a unit of one task."""
    titles: dict[str, str] = Field(default_factory=dict)
    """The title of each task of the units, as the board gave it."""
    order: Literal["critical-path", "board"] | None = None
    """The start order in effect (`critical-path` or `board`)."""
    order_source: str | None = None
    """Where `order` came from: `workflow` (the pool step's `order:` or its default) or `cli` (`--order`)."""
    intake: Literal["fixed", "live"] | None = None
    """Whether the pool takes in what the intake admits while it runs; absent for a pool over an output."""
    intake_source: str | None = None
    """Where `intake` came from: `workflow`, `cli` (`--intake-mode`) or `only` (`--only` fixes it)."""


class PoolIntakeEvent(_BaseEvent):
    """A resumed pool step takes the intake mode `--intake-mode` names instead of the one it started with."""

    event: Literal["pool_intake"] = "pool_intake"
    node_id: str
    intake: Literal["fixed", "live"]


class PoolOrderEvent(_BaseEvent):
    """A resumed pool step takes the start order `--order` names instead of the one it started with."""

    event: Literal["pool_order"] = "pool_order"
    node_id: str
    order: Literal["critical-path", "board"]
    order_source: str = "cli"


class PoolUnitAddedEvent(_BaseEvent):
    """A running pool holds a unit to run: one it had not held, an ended one that did not land and
    comes back, or a landed one with new tasks. `source` says who asked."""

    event: Literal["pool_unit_added"] = "pool_unit_added"
    node_id: str
    unit: str
    unit_tasks: list[str] = Field(default_factory=list)
    """The unit's tasks in pass order; empty when the unit is its own one task."""
    titles: dict[str, str] = Field(default_factory=dict)
    """The title of each task of the unit, as the board gave it."""
    source: Literal["add", "refresh", "intake"] | None = None
    """`dop wave add`, `dop wave refresh` or the pool's `intake: live`."""


class PoolUnitDroppedEvent(_BaseEvent):
    """An operator removed a waiting unit from a running pool (`dop wave drop`)."""

    event: Literal["pool_unit_dropped"] = "pool_unit_dropped"
    node_id: str
    unit: str


class PoolUnitMovedEvent(_BaseEvent):
    """An operator changed a waiting unit's place in a running pool's start order (`dop wave move`)."""

    event: Literal["pool_unit_moved"] = "pool_unit_moved"
    node_id: str
    unit: str
    direction: Literal["up", "down"]
    order: list[str] = Field(default_factory=list)
    """The waiting units' start order after the move."""


class WaveUpdatedEvent(_BaseEvent):
    """An operator had a running wave take the policy or the prompt files as they are now
    (`dop wave update`)."""

    event: Literal["wave_updated"] = "wave_updated"
    policy: bool
    prompts: bool
    changes: list[str] = Field(default_factory=list)


class PoolStoppingEvent(_BaseEvent):
    """A running pool starts no further unit because an operator asked the wave to stop softly
    (`dop stop`, the first Ctrl-C), or starts units again (`stopping` false) after `dop stop --undo`."""

    event: Literal["pool_stopping"] = "pool_stopping"
    node_id: str
    stopping: bool


class UnitRunStartedEvent(_BaseEvent):
    """A pool started the unit run `run_id` for the unit `unit`, on lane `lane`."""

    event: Literal["unit_run_started"] = "unit_run_started"
    node_id: str
    unit: str
    run_id: str | None = None
    lane: str


class MetCriteria(BaseModel):
    """Agent criterion numbers (`ac`, `dod`) that `review.criteria` reported `met: true` for a task."""

    ac: list[int] = Field(default_factory=list)
    dod: list[int] = Field(default_factory=list)


class UnitRunEndedEvent(_BaseEvent):
    """A pool's unit ended: `landed` tells whether it landed on the wave lane; `status` is `ok`,
    `failed`, `parked` (its task parked), `closed` (a person closed its unit run) or `not_started`
    (the pool does not run it; `error` says why). A continued wave ends a unit `not_started` when
    other runs completed it (`unit_finish`); `run_id` then names its interrupted or closed unit
    run, and an interrupted one stays open until `dop close`. A unit whose task the board no longer holds
    ends `not_started` too; `run_id` then names its unit run, if it had one. A unit run parked on an
    account limit has not ended: it journals `UnitRunParkedEvent` instead."""

    event: Literal["unit_run_ended"] = "unit_run_ended"
    node_id: str
    unit: str
    run_id: str | None = None
    landed: bool
    status: str
    error: str | None = None
    landed_tasks: list[str] = Field(default_factory=list)
    """The unit's tasks that reached the wave lane: all of them when the unit landed, and with
    `land_per: task` the ones that landed before the unit stopped."""
    met_criteria: dict[str, MetCriteria] = Field(default_factory=dict)
    """Per task, the agent criteria numbers that `review.criteria` reported `met: true` in its pass."""


class PassEndedEvent(_BaseEvent):
    """A unit run's pass for `task_id` ended ok: the pool's flow ran to its end for that task, and
    with `landed` so did the land flow. The task's change then sits on the unit lane, which a unit
    run that stops later keeps."""

    event: Literal["pass_ended"] = "pass_ended"
    task_id: str
    landed: bool = False
    met_ac: list[int] = Field(default_factory=list)
    met_dod: list[int] = Field(default_factory=list)


class UnitPlannedEvent(_BaseEvent):
    """A unit run of several tasks fixed its packages before its first pass: the tasks of each
    package in pass order, the tasks the split left out (each parks), and where the plan came
    from: `split` (the pool's `split:` module, `node_id`) or `default` (one package per task). A
    resumed unit run reads its packages from this event and does not split again."""

    event: Literal["unit_planned"] = "unit_planned"
    source: Literal["split", "default"]
    node_id: str | None = None
    packages: list[Package]
    left_out: list[LeftOut] = Field(default_factory=list)


class UnitRunParkedEvent(_BaseEvent):
    """A pool's unit run `run_id` parked: either on an account limit (`account` frees up at `until`
    epoch seconds, `wait_seconds` from now) or through an `exec` module's `park_on_exit` or a spent `retry_on_exit` (`reason`).
    `waits` is true when the pool waits for that reset and then continues the unit run; false when
    the pool starts no further unit and parks the wave run once its running unit runs ended."""

    event: Literal["unit_run_parked"] = "unit_run_parked"
    node_id: str
    unit: str
    run_id: str | None = None
    account: str | None = None
    until: int | None = None
    wait_seconds: int | None = None
    reason: str | None = None
    waits: bool


class LandSkippedEvent(_BaseEvent):
    """A wave run, or a run outside a wave that ended ok, runs no land flow `flow`: `reason` says
    why."""

    event: Literal["land_skipped"] = "land_skipped"
    flow: str
    reason: str


class LaneCommitsLeftOutEvent(_BaseEvent):
    """A unit run took `commits`, work its unit did not do, off the kept lane it continues on;
    `refs` keep the lane as it stood before."""

    event: Literal["lane_commits_left_out"] = "lane_commits_left_out"
    lane: str
    commits: list[str]
    refs: list[str]

    @property
    def warning(self) -> str:
        named = ", ".join(c[:12] for c in self.commits)
        return (
            f"lane '{self.lane}' held commits of other work, now left out: {named}; "
            f"the lane as it stood is on {', '.join(self.refs)}"
        )


class KeptLaneGoneEvent(_BaseEvent):
    """A wave run's pool `node_id` found no lane `lane` for the unit `unit`, though unit runs left
    work on it: the workspace provider says the lane was removed. `tasks` are those whose work
    went with it, which the unit lane holds no more and no unit run names as landed
    (`lost_passes`). `on_wave_lane` are those the wave lane of this run holds: they land with it,
    and are off the unit lane for as long as this run can still bring them to the base or has done
    so. `under_way` are the tasks of a pass that had not ended and lost work (`pass_under_way`):
    the unit run that is continued fails at it. `done` are those of all these that the board shows
    as done, which the unit lane holds no more and no warning names."""

    event: Literal["kept_lane_gone"] = "kept_lane_gone"
    node_id: str
    unit: str
    lane: str
    tasks: list[str]
    on_wave_lane: list[str] = Field(default_factory=list)
    under_way: list[str] = Field(default_factory=list)
    done: list[str] = Field(default_factory=list)

    @property
    def warns(self) -> bool:
        """Whether a person is warned: not when the board shows every task of the lane as done."""
        return bool(self.tasks or set(self.on_wave_lane) - set(self.done))

    @property
    def warning(self) -> str:
        if not self.warns:
            return f"lane '{self.lane}' is gone; the board shows {', '.join(self.done)} done"
        if not self.tasks:
            held = ", ".join(t for t in self.on_wave_lane if t not in self.done)
            return f"lane '{self.lane}' is gone; the wave lane holds {held}, which lands with the wave"
        then = (
            f"the pass of {', '.join(self.under_way)} was under way, so its unit run fails; "
            if self.under_way
            else "the board keeps their status, so "
        )
        return (
            f"lane '{self.lane}' is gone, and with it the passes of {', '.join(self.tasks)}, which have not reached "
            f"the base; {then}set a task back to ready to run it again"
        )


class PoolEndedEvent(_BaseEvent):
    """A wave run's pool step ended: the units that landed on the wave lane and those that did not,
    delivered as `<pool id>.landed` and `<pool id>.not_landed`."""

    event: Literal["pool_ended"] = "pool_ended"
    node_id: str
    landed: list[str]
    not_landed: list[str]


class NodeStartedEvent(_BaseEvent):
    event: Literal["node_started"] = "node_started"
    node_id: str
    flow: str
    step_id: str
    module: str | None = None
    node_type: str
    task_id: str | None = None
    attempt: int = 1
    account: str | None = None
    harness: str | None = None
    # the `contract_version` of the adapter of `harness` as this attempt ran it; None for a node
    # without a harness, or a journal that does not say
    adapter_contract: str | None = None
    model: str | None = None
    effort: str | None = None
    experiment: str | None = None
    arm: str | None = None
    # the key of the route that chose the account (`*` and a named key of `--route` read as the
    # route they replace); None for an experiment arm, a session without an account, or no route
    route: str | None = None
    # the route's preference that chose the account (`order`, `least-busy`, `least-headroom`,
    # `most-headroom`); None for an experiment arm or a session without an account
    prefer: str | None = None
    log_path: str | None = None
    prompt_path: str | None = None
    # `resume`: the follow-up `resume_prompt` went to the continued session; None: the full `prompt`
    # (a journal from before the follow-up reads as full)
    prompt_kind: Literal["resume"] | None = None
    # `continue` and `park` keep the node's session, as does a start without a `harness`, see `starts_new_session`
    switch_mode: Literal["continue", "park", "takeover", "restart"] | None = None
    takeover_from: str | None = None
    # the enforcement the node runs under, from the same `confining()` and `withheld_credentials()`
    # answers the engine applies to it
    access: str | None = None
    sandbox: str | None = None  # the confining provider's name, or `none`
    credentials_withheld: bool | None = None
    checkout: Literal["disposable"] | None = None  # `disposable`: the node runs in a throwaway copy of its lane
    # an interactive exec node's stdin: `terminal` (attached to `dop run`'s terminal) or `closed`
    stdin: Literal["terminal", "closed"] | None = None
    # sha256 fingerprint of the node's module definition and prompt file content
    fingerprint: str | None = None
    # the workspace's HEAD and uncommitted-changes flag when the attempt started
    head: str | None = None
    dirty: bool | None = None
    # the snapshot of the workspace a writing agent node's attempt started on, which a restart of the
    # attempt goes back to; None for any other node and a provider that restores no snapshot
    start_state: str | None = None
    # the id of the `parallel` step the node runs in as a member; None for a step of its own
    parallel: str | None = None


class StepSilentEvent(_BaseEvent):
    """A running agent or exec step has written nothing to its log for longer than
    `policy.silent_step_after_min`; journaled once per silence. The step goes on."""

    event: Literal["step_silent"] = "step_silent"
    node_id: str
    step_id: str
    task_id: str | None = None
    attempt: int
    last_write: str
    """When the log was last written, or when the step started running if it has written nothing."""
    log_path: str
    after_min: int

    @property
    def warning(self) -> str:
        ref = attempt_ref(None, self.task_id, self.step_id, self.attempt)
        return (
            f"{ref} has written nothing since {self.last_write} (limit {self.after_min}m) "
            f"· log {self.log_path}"
        )


def starts_new_session(harness: str | None, switch_mode: str | None) -> bool:
    """Whether a `node_started` with `harness` and `switch_mode` ends the use of the node's earlier
    session. One without a `harness` started no session."""
    return harness is not None and switch_mode not in ("continue", "park")


class StartDroppedEvent(_BaseEvent):
    """A continued unit run found its lane removed before node `node_id` had ended. What the node
    started on and what its session wrote went with the lane: its next start takes the workspace
    state of the new lane and a new session, not `session_id`, the one it had bound."""

    event: Literal["start_dropped"] = "start_dropped"
    node_id: str
    task_id: str | None = None
    session_id: str | None = None


class SessionBoundEvent(_BaseEvent):
    event: Literal["session_bound"] = "session_bound"
    node_id: str
    task_id: str | None = None
    session_id: str


class ToolDeniedEvent(_BaseEvent):
    event: Literal["tool_denied"] = "tool_denied"
    node_id: str
    task_id: str | None = None
    tool: str
    reason: str


class RemoteRun(BaseModel):
    """One run on a remote runner that the command of an `exec` node reported in
    `$DOP_EXEC_META_FILE`. `cost_source` `estimated` marks a cost that nobody measured."""

    run_id: str | None = None
    target: str
    backend: str | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    command_ms: int | None = None
    cpus: int | float | None = None
    memory_gib: int | float | None = None
    cost_source: Literal["measured", "estimated"] = "measured"


class NodeWaitingEvent(_BaseEvent):
    """A node waits for an account or a slot. After a session that ended on an account limit it
    carries the reset time (`resets_at`, epoch seconds) and the usage of that limited session.

    With `parks_step` the node's last execution failed and the run parked on it (`on_fail.park`):
    a resume runs the step again."""

    event: Literal["node_waiting"] = "node_waiting"
    node_id: str
    task_id: str | None = None
    reason: str
    parks_step: bool = False
    wait_seconds: int | None = None
    resets_at: int | None = None
    tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    # dopflow's estimate from the reported tokens and the policy's price, when the runner reports no cost
    cost_usd_estimated: float | None = None
    usage: TokenUsage | None = None
    duration_ms: int = 0
    cmd: str | None = None  # rendered command of an exec attempt
    exit_code: int | None = None  # exit code of an exec attempt
    runs: list[RemoteRun] | None = None  # the remote runs an exec attempt's command reported
    # the part of an exec attempt's `cost_usd` that runs left out of `runs` marked as estimated
    unlisted_estimated_usd: float | None = None


LockKind = Literal["lock", "land", "account"]
"""`lock`: a named `lock:`; `land`: the turn of a unit run to land on its target branch."""


class LockHolder(BaseModel):
    """A run that holds a lock or a slot of an account, with its task and the node it is at; `node_id`
    is None for a unit run that took its turn to land and runs no node yet. The run can be another
    process's, of another runs directory."""

    run_id: str
    task_id: str | None = None
    node_id: str | None = None


class LockWaitingEvent(_BaseEvent):
    """A node, or a landing (`node_id` is then the land flow), waits for the lock `lock`, held by
    `holders`; journaled again when the holders change. With `kind` `account`, the node waits for a
    slot of the account `lock` (several are joined by commas). `holders` is empty when another
    process holds it and names no run. The wait comes before `node_started`."""

    event: Literal["lock_waiting"] = "lock_waiting"
    node_id: str
    task_id: str | None = None
    kind: LockKind
    lock: str
    """The lock's name, or for `land` the target branch."""
    holders: list[LockHolder]


class LockAcquiredEvent(_BaseEvent):
    """The wait of the last `lock_waiting` ended: the node or landing holds the lock, or the node a
    slot of the account `lock`."""

    event: Literal["lock_acquired"] = "lock_acquired"
    node_id: str
    task_id: str | None = None
    kind: LockKind
    lock: str


class NodeCompletedEvent(_BaseEvent):
    event: Literal["node_completed"] = "node_completed"
    node_id: str
    task_id: str | None = None
    tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    # dopflow's estimate from the reported tokens and the policy's price, when the runner reports no cost
    cost_usd_estimated: float | None = None
    usage: TokenUsage | None = None
    duration_ms: int = 0
    denials: int = 0
    model: str | None = None  # model the session actually ran; absent when unreported
    outputs: dict[str, Any] = Field(default_factory=dict)
    # declared optional outputs the session left out (ADR-0003); an explicit empty value sits in outputs
    absent: list[str] | None = None
    output_channel: Literal["files", "fenced"] | None = None  # how the declared outputs arrived
    # the workspace's HEAD after the node, when the node moved it
    head: str | None = None
    # the base checkout's HEAD after a node that writes it (`access: base-write`), when the node moved it
    base_head: str | None = None
    # the size of the commits the node added on top of the HEAD it started on, taken when it ended;
    # absent when the node made no commit, replaced the HEAD it started on (a rebase), or the
    # workspace provider cannot tell
    commit_size: CommitSize | None = None
    cmd: str | None = None  # rendered command of an exec attempt
    exit_code: int | None = None  # exit code of an exec attempt
    runs: list[RemoteRun] | None = None  # the remote runs an exec attempt's command reported
    # the part of an exec attempt's `cost_usd` that runs left out of `runs` marked as estimated
    unlisted_estimated_usd: float | None = None


class NodeSkippedEvent(_BaseEvent):
    """A node was skipped with a warning (for example an interactive node with `on_detached: skip`
    running without an attached terminal)."""

    event: Literal["node_skipped"] = "node_skipped"
    node_id: str
    flow: str
    step_id: str
    module: str
    task_id: str | None = None
    reason: str

    @property
    def warning(self) -> str:
        return f"skipped {self.node_id}: {self.reason}"


class RouteFallbackEvent(_BaseEvent):
    """A node fell back to a route's `fallback:` account because no primary account was free."""

    event: Literal["route_fallback"] = "route_fallback"
    node_id: str
    task_id: str | None = None
    route: str
    account: str
    reason: str

    @property
    def warning(self) -> str:
        return f"route '{self.route}' fell back to '{self.account}' for {self.node_id}: {self.reason}"


class NodeFailedEvent(_BaseEvent):
    event: Literal["node_failed"] = "node_failed"
    node_id: str
    task_id: str | None = None
    end_kind: str = "error"
    error: str
    tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    # dopflow's estimate from the reported tokens and the policy's price, when the runner reports no cost
    cost_usd_estimated: float | None = None
    usage: TokenUsage | None = None
    duration_ms: int = 0
    denials: int = 0
    model: str | None = None  # model the session actually ran; absent when unreported
    outputs: dict[str, Any] = Field(default_factory=dict)
    absent: list[str] | None = None  # declared optional outputs the session left out (ADR-0003)
    output_channel: Literal["files", "fenced"] | None = None
    cmd: str | None = None  # rendered command of an exec attempt
    exit_code: int | None = None  # exit code of an exec attempt
    runs: list[RemoteRun] | None = None  # the remote runs an exec attempt's command reported
    # the part of an exec attempt's `cost_usd` that runs left out of `runs` marked as estimated
    unlisted_estimated_usd: float | None = None


class NodeCancelledEvent(_BaseEvent):
    """An `exec` node was cancelled after its command had reported a cost or remote runs in
    `$DOP_EXEC_META_FILE`. It does not end the attempt: a resume runs the node again."""

    event: Literal["node_cancelled"] = "node_cancelled"
    node_id: str
    task_id: str | None = None
    cost_usd: float | None = None
    runs: list[RemoteRun] | None = None
    unlisted_estimated_usd: float | None = None


_ROUNDED_AWAY_USD = 0.00005  # below this a remainder is a runner's rounding of its total


def cost_parts(
    ev: NodeWaitingEvent | NodeCompletedEvent | NodeFailedEvent | NodeCancelledEvent,
) -> tuple[float | None, float | None]:
    """The measured and the estimated cost a node event books, each None when it books none.

    The `cost_usd` of a command that reported remote runs is its runner total, measured and
    estimated together: the cost of the runs marked `estimated`, listed or left out
    (`unlisted_estimated_usd`), is its estimated part, at most the total, and the rest is measured."""
    total = ev.cost_usd
    estimated = None if isinstance(ev, NodeCancelledEvent) else ev.cost_usd_estimated
    runs = [r for r in ev.runs or [] if r.cost_usd is not None]
    shares = [r.cost_usd for r in runs if r.cost_source == "estimated" and r.cost_usd is not None]
    if ev.unlisted_estimated_usd is not None:
        shares.append(ev.unlisted_estimated_usd)
    if total is None or not shares:
        return total, estimated
    part = max(0.0, min(round(sum(shares), 6), total))
    measured: float | None = round(total - part, 6)
    if round(total - part, 6) <= _ROUNDED_AWAY_USD and all(r.cost_source == "estimated" for r in runs):
        measured, part = None, total
    return measured, (estimated or 0.0) + part


class TaskCreatedEvent(_BaseEvent):
    """A `file-tasks` step created the task `created` on the board for draft `index` (0-based) of
    its `from:` output, in attempt `attempt` of node `node_id`; `labels_dropped` are the labels the
    board could not take. A resumed run does not create a journaled draft again."""

    event: Literal["task_created"] = "task_created"
    node_id: str
    task_id: str | None = None
    attempt: int = 1
    index: int
    created: str
    labels_dropped: list[str] = Field(default_factory=list)


BoardOp = Literal["create", "comment", "note", "label"]


class BoardWriteEvent(_BaseEvent):
    """A session wrote to the board through the engine broker (`dop board`).

    `op` is `create`, `comment`, `note` or `label`. `target_task_id` is the task written to (the
    created task's ID for `create`, once ok). `request_key` is the canonical sha256 fingerprint of
    the validated request, so a resumed execution returns its journaled `result` without repeating
    the write. `ok` is false when the provider refused the write, with `error`."""

    event: Literal["board_write"] = "board_write"
    node_id: str
    task_id: str | None = None
    attempt: int = 1
    op: BoardOp
    target_task_id: str | None = None
    request_key: str
    result: dict[str, Any] = Field(default_factory=dict)
    labels_dropped: list[str] = Field(default_factory=list)
    ok: bool = True
    error: str | None = None


class EdgeTakenEvent(_BaseEvent):
    """A bounded `on_fail` / `on_findings` edge was followed; `count` is the cumulative round count
    for `(task, node, edge)` across runs when `rounds.across_runs` is `keep`."""

    event: Literal["edge_taken"] = "edge_taken"
    node_id: str
    task_id: str | None = None
    flow: str
    step_id: str
    edge: Literal["on_fail", "on_findings"]
    target: str
    then: str | None = None
    count: int


class SwitchTakenEvent(_BaseEvent):
    """A `switch` step chose the case flow for the value of its `by` output."""

    event: Literal["switch_taken"] = "switch_taken"
    node_id: str
    task_id: str | None = None
    flow: str
    step_id: str
    by: str
    value: str
    target: str


class FailedMember(BaseModel):
    """A member of a `parallel` step that did not deliver, as the step's `into:` output lists it."""

    module: str
    node: str
    end_kind: str | None = None
    error: str | None = None


class ParallelEndedEvent(_BaseEvent):
    """Every member of a `parallel` step has ended. `attempts` holds the attempt of each member, by
    module, in the step's order. The outcome is `ok` with at least `min` members delivered, else
    `waits` (for the quota of `account`, until the epoch second `until`, to run the failed members
    again) or `failed`."""

    event: Literal["parallel_ended"] = "parallel_ended"
    node_id: str
    task_id: str | None = None
    flow: str
    step_id: str
    attempts: dict[str, int]
    failed: list[FailedMember] = Field(default_factory=list)
    min: int
    into: str
    outcome: Literal["ok", "waits", "failed"]
    account: str | None = None
    until: int | None = None
    wait_seconds: int | None = None


class WhenEvaluatedEvent(_BaseEvent):
    """A `when:` of step `node_id` was decided for one pass of the step: the step's own, or with
    `edge` the condition of that edge. A resume reads the decision back instead of evaluating `when`
    against a state that may have changed."""

    event: Literal["when_evaluated"] = "when_evaluated"
    node_id: str
    task_id: str | None = None
    flow: str
    step_id: str
    edge: Literal["on_fail", "on_findings"] | None = None
    when: str
    holds: bool
    forced: bool = False
    """It holds without being evaluated: the step's latest attempt failed, or the journal already
    holds what the decision led to."""


class RoundsCarriedEvent(_BaseEvent):
    """A new run of `task_id` carried its edge round counts over from its latest earlier run
    `from_run`, so `max` holds across runs and a later run reads only this journal."""

    event: Literal["rounds_carried"] = "rounds_carried"
    task_id: str
    from_run: str
    edge_counts: dict[str, int] = Field(default_factory=dict)
    commit: str | None = None


class WorkDiscardedEvent(_BaseEvent):
    """The earlier run's commits for `task_id` are no longer in the lane, or its journal is missing
    under `runs_dir`; edge round counts start from 1 again and the earlier work is recorded as
    discarded."""

    event: Literal["work_discarded"] = "work_discarded"
    task_id: str
    discarded_run: str
    commit: str | None = None
    reason: str | None = None
    prior_edge_counts: dict[str, int] = Field(default_factory=dict)

    @property
    def warning(self) -> str:
        if self.commit is not None:
            return (
                f"earlier work of {self.task_id} from run {self.discarded_run} "
                f"(commit {self.commit[:12]}) is not in the lane; starting edge rounds from 1"
            )
        detail = f" ({self.reason})" if self.reason else ""
        return (
            f"journal of earlier run {self.discarded_run} for {self.task_id} is missing{detail}; "
            "starting edge rounds from 1"
        )


class RoundsResetEvent(_BaseEvent):
    """Edge round counts for `task_id` were reset on purpose (`dop reset`), so this run counts from 1."""

    event: Literal["rounds_reset"] = "rounds_reset"
    task_id: str
    from_run: str | None = None
    reason: str | None = None
    actor: Actor | None = None


class LoopEndedEvent(_BaseEvent):
    """An `on_findings` loop ended without taking its edge, with the findings it leaves open.

    `reason`: `no_blocking` (no finding at or above `min_severity`), `stagnation` (as many blocking
    findings as the attempt before, whose findings the edge had sent back) or `max` (the edge was taken `max` times). `outcome` is `pass`
    when the flow goes on and `fail` when the loop fails it.
    """

    event: Literal["loop_ended"] = "loop_ended"
    node_id: str
    task_id: str | None = None
    flow: str
    step_id: str
    attempt: int
    reason: Literal["no_blocking", "stagnation", "max"]
    outcome: Literal["pass", "fail"]
    open_findings: list[dict[str, Any]] = Field(default_factory=list)
    residual: Literal["note", "ignore"] = "ignore"
    """The review module's `residual_findings` setting when the loop ended."""


class ResidualNotePostedEvent(_BaseEvent):
    """The board note listing the findings no loop acted on was posted through the task provider."""

    event: Literal["residual_note_posted"] = "residual_note_posted"
    task_id: str | None = None
    count: int


class AttemptCommentEvent(_BaseEvent):
    """The engine posted the `tasks.comments` comment of attempt `attempt` of node `node_id` through
    the task provider; `ok` is false when the write raised, `error` then carries the provider's
    message. A resumed run does not post an attempt's comment again once one is journaled ok."""

    event: Literal["attempt_comment"] = "attempt_comment"
    task_id: str | None = None
    node_id: str
    attempt: int
    ok: bool = True
    error: str | None = None


class RunSummaryNoteEvent(_BaseEvent):
    """The engine posted the note summarizing the run through the task provider (`tasks.comments`
    configured); `ok` false: the write raised, with `error`. Journaled ok, it is not posted again."""

    event: Literal["run_summary_note"] = "run_summary_note"
    task_id: str | None = None
    ok: bool = True
    error: str | None = None


class OpenHumanCriteriaEvent(_BaseEvent):
    """An ok run left criteria open that only a person can verify; `items` name them."""

    event: Literal["open_human_criteria"] = "open_human_criteria"
    task_id: str | None = None
    items: list[str]


class LandedHeldEvent(_BaseEvent):
    """A wave landing skipped the `landed` transition for `task_id` because criteria remained open;
    `items` name the open criteria, `noted` tells whether a board note was written, and `error`
    carries any board-write failure."""

    event: Literal["landed_held"] = "landed_held"
    task_id: str
    items: list[str]
    noted: bool = True
    error: str | None = None


class BoardTransitionEvent(_BaseEvent):
    """The engine applied the `tasks.transitions` entry of a task event: it set `status`, added and
    removed labels and posted the entry's comment. `ok` is false when a board write raised, `error`
    then carries the provider's message. An event configured as null journals nothing."""

    event: Literal["board_transition"] = "board_transition"
    task_id: str
    task_event: Literal["start", "success", "landed", "failure", "exhausted", "parked"]
    status: str
    labels_added: list[str] = Field(default_factory=list)
    labels_removed: list[str] = Field(default_factory=list)
    ok: bool = True
    error: str | None = None
    applied: list[Literal["status", "labels", "comment"]] = Field(default_factory=list)
    """With `ok` false, the writes that succeeded before the one that raised."""
    owed_from: str | None = None
    """Set on a write made up for an ended run: the `ts` of the `run_completed` that owed it."""
    superseded: bool = False
    """The write was owed, and nothing was written because the board moved the task since."""


class OwedTransition(BaseModel):
    """A board transition an ended run owes its task, with what writing it takes."""

    task_id: str
    event: Literal["success", "landed", "failure", "exhausted", "parked"]
    note: str = ""  # the status note of `failure`, `exhausted` and `parked`
    reason: str = ""
    kind: str = ""
    findings: list[Any] = Field(default_factory=list)
    # for `success` and `landed`: what the note says and which criteria the review met
    landed: bool = False
    on_wave_lane: bool = False
    residual_error: str = ""
    met: MetCriteria = Field(default_factory=lambda: MetCriteria())


class SnapshotTakenEvent(_BaseEvent):
    """The workspace provider kept the workspace state at the end of a node attempt under `ref`."""

    event: Literal["snapshot_taken"] = "snapshot_taken"
    node_id: str
    task_id: str | None = None
    module: str
    attempt: int
    ref: str


class LaneReleaseEvent(_BaseEvent):
    """After a run ended, the engine gave its lane back through the workspace provider
    (`released`), or kept it; `reason` says why it kept it, or what the provider removed."""

    event: Literal["lane_release"] = "lane_release"
    task_id: str
    lane: str
    released: bool
    reason: str


class RunCompletedEvent(_BaseEvent):
    """The run ended. `park` is set when a node delivered `task.park`: the run then ends neither ok
    nor failed but parked, and its task waits for a person."""

    event: Literal["run_completed"] = "run_completed"
    run_id: str
    ok: bool
    duration_ms: int = 0
    error: str | None = None
    park: TaskPark | None = None
    landed_tasks: list[str] = Field(default_factory=list)
    """The tasks whose pass the land flow landed: the one task of a run that landed, every task of a
    unit run that landed, and with `land_per: task` the tasks that landed before a unit run stopped."""
    board_owed: list[OwedTransition] = Field(default_factory=list)
    """The configured board transitions this end of the run owes. One that no `board_transition`
    records as written is written by the next start or resume."""


class RunClosedEvent(_BaseEvent):
    """An unfinished run was closed (`dop close`), so `dop run` and `dop resume` skip it."""

    event: Literal["run_closed"] = "run_closed"
    run_id: str
    reason: str | None = None
    actor: Actor | None = None  # who closed it; present only when the run records actors


class LaneMergedEvent(_BaseEvent):
    """A lane branch merged (or not) into the base after its run. dopflow reads it in older journals
    and writes it no more: a `scheduler.land` flow lands a lane, and its nodes are journaled."""

    event: Literal["lane_merged"] = "lane_merged"
    run_id: str
    task_id: str
    lane: str
    ok: bool
    mode: str = "ff-only"
    error: str | None = None


class NotifierFailedEvent(_BaseEvent):
    """A notifier raised while it received an event; the run and the round go on."""

    event: Literal["notifier_failed"] = "notifier_failed"
    notifier: str
    notified: str
    """The `kind` of the event the notifier received."""
    error: str


class DeprecatedTermEvent(_BaseEvent):
    """The run met a term dopflow renamed: in a template, a `requires:` or a policy route key. It
    still works under the old name; the run journals this once per old term."""

    event: Literal["deprecated_term"] = "deprecated_term"
    old: str
    new: str
    where: str


WORKFLOW_CHANGED_HINT = "restart the scheduler to run the workflow file as it is now"


class WorkflowChangedEvent(_BaseEvent):
    """At run start the workflow file differs from the workflow the engine parsed, which the run
    goes on with. `parsed_sha256` is the `workflow_file` hash `run_started` journals;
    `file_sha256` is None when the file is gone."""

    event: Literal["workflow_changed"] = "workflow_changed"
    path: str
    parsed_sha256: str
    file_sha256: str | None = None

    @property
    def warning(self) -> str:
        now = f"is now {self.file_sha256[:12]}" if self.file_sha256 else "is gone"
        return (
            f"workflow file {self.path} {now}, this run goes on with the parsed workflow "
            f"{self.parsed_sha256[:12]}; {WORKFLOW_CHANGED_HINT}"
        )


POLICY_CHANGED_HINT = "restart the scheduler to run the policy file as it is now"


class PolicyChangedEvent(_BaseEvent):
    """At run start the policy file differs from the policy the scheduler parsed, which the run
    goes on with. `parsed_sha256` is the `policy_file` hash `run_started` journals;
    `file_sha256` is None when the file is gone."""

    event: Literal["policy_changed"] = "policy_changed"
    path: str
    parsed_sha256: str
    file_sha256: str | None = None

    @property
    def warning(self) -> str:
        now = f"is now {self.file_sha256[:12]}" if self.file_sha256 else "is gone"
        return (
            f"policy file {self.path} {now}, this run goes on with the parsed policy "
            f"{self.parsed_sha256[:12]}; {POLICY_CHANGED_HINT}"
        )


def _short_config_value(item: str, value: str | None, *, is_new: bool) -> str:
    """Human-readable form of a configuration value: 12-char prefix for hex hashes, `removed` for a
    missing node key, `none` for an absent value."""
    if value is None:
        return "removed" if is_new and item.startswith("node:") else "none"
    if len(value) >= 40 and all(c in "0123456789abcdef" for c in value.lower()):
        return value[:12]
    return value


class ConfigChange(BaseModel):
    """One configuration item that differs between an interrupted run and its resume."""

    item: str
    old: str | None = None
    new: str | None = None

    def short_old(self) -> str:
        return _short_config_value(self.item, self.old, is_new=False)

    def short_new(self) -> str:
        return _short_config_value(self.item, self.new, is_new=True)

    def format(self) -> str:
        return f"{self.item}: {self.short_old()} -> {self.short_new()}"


class ResumeConfigChangedEvent(_BaseEvent):
    """A resumed run differs from the interrupted run's configuration items (workflow sha256,
    policy sha256, dopflow version or commit, node fingerprints, or removed node keys)."""

    event: Literal["resume_config_changed"] = "resume_config_changed"
    run_id: str
    changes: list[ConfigChange]

    @property
    def warning(self) -> str:
        return "resumed with configuration changes: " + "; ".join(c.format() for c in self.changes)

    @property
    def summary(self) -> str:
        """`warning` on one line: the changed files, the dopflow commit (or version) and how many
        steps changed, without a hash per step."""
        by_item = {c.item: c for c in self.changes}
        parts: list[str] = [item for item in ("workflow", "policy") if item in by_item]
        if code := by_item.get("dopflow_commit") or by_item.get("dopflow_version"):
            old, new = (v[:7] if len(v) == 12 else v for v in (code.short_old(), code.short_new()))
            parts.append(f"dopflow {old} → {new}")
        nodes = [c for c in self.changes if c.item.startswith("node:")]
        if nodes:
            steps = f"{len(nodes)} step{'s' if len(nodes) != 1 else ''}"
            tasks = {key.split("::", 1)[0] for c in nodes if "::" in (key := c.item.removeprefix("node:"))}
            if len(tasks) > 1:
                steps += f" in {len(tasks)} tasks"
            if removed := sum(c.new is None for c in nodes):
                steps += f" ({removed} removed)"
            parts.append(steps)
        return "resumed with changes: " + ", ".join(parts)


class ResumeChangesAcceptedEvent(_BaseEvent):
    """An operator accepted the configuration changes of a resumed run."""

    event: Literal["resume_changes_accepted"] = "resume_changes_accepted"
    run_id: str
    changes: list[ConfigChange]
    actor: Actor | None = None


class LandedDirtyEvent(_BaseEvent):
    """A lane landed while it held uncommitted changes, so its base lacks them."""

    event: Literal["landed_dirty"] = "landed_dirty"
    task_id: str
    lane: str
    path: str
    base: str

    @property
    def warning(self) -> str:
        return (
            f"lane '{self.lane}' landed with uncommitted changes: they are not on {self.base} "
            f"and stay in {self.path}"
        )


# The events whose `warning` a run's reader sees
WarningEvent = (
    WorkflowChangedEvent
    | PolicyChangedEvent
    | ResumeConfigChangedEvent
    | WorkDiscardedEvent
    | NodeSkippedEvent
    | RouteFallbackEvent
    | LandedDirtyEvent
    | LaneCommitsLeftOutEvent
    | KeptLaneGoneEvent
)


JournalEvent = Annotated[
    RunStartedEvent
    | NodeStartedEvent
    | StepSilentEvent
    | SessionBoundEvent
    | StartDroppedEvent
    | ToolDeniedEvent
    | NodeWaitingEvent
    | LockWaitingEvent
    | LockAcquiredEvent
    | NodeCompletedEvent
    | NodeSkippedEvent
    | RouteFallbackEvent
    | NodeFailedEvent
    | NodeCancelledEvent
    | TaskCreatedEvent
    | BoardWriteEvent
    | EdgeTakenEvent
    | SwitchTakenEvent
    | ParallelEndedEvent
    | WhenEvaluatedEvent
    | RoundsCarriedEvent
    | WorkDiscardedEvent
    | RoundsResetEvent
    | LoopEndedEvent
    | ResidualNotePostedEvent
    | AttemptCommentEvent
    | RunSummaryNoteEvent
    | OpenHumanCriteriaEvent
    | LandedHeldEvent
    | BoardTransitionEvent
    | SnapshotTakenEvent
    | LaneReleaseEvent
    | LandedDirtyEvent
    | RunCompletedEvent
    | RunClosedEvent
    | LaneMergedEvent
    | DeprecatedTermEvent
    | WorkflowChangedEvent
    | NotifierFailedEvent
    | PoolStartedEvent
    | PoolOrderEvent
    | PoolIntakeEvent
    | PoolUnitAddedEvent
    | PoolUnitDroppedEvent
    | PoolUnitMovedEvent
    | WaveUpdatedEvent
    | PoolStoppingEvent
    | UnitRunStartedEvent
    | UnitRunEndedEvent
    | PassEndedEvent
    | UnitPlannedEvent
    | UnitRunParkedEvent
    | PoolEndedEvent
    | LandSkippedEvent
    | LaneCommitsLeftOutEvent
    | KeptLaneGoneEvent
    | PolicyChangedEvent
    | ResumeConfigChangedEvent
    | ResumeChangesAcceptedEvent,
    Field(discriminator="event"),
]

_EVENT_ADAPTER: TypeAdapter[JournalEvent] = TypeAdapter(JournalEvent)


_RENAMED_FIELDS = {"unit_id": "task_id", "only_unit": "only_task", "pool": "account"}


def parse_event(payload: dict[str, Any]) -> JournalEvent:
    """One journal event from its JSON payload; older names (`transition_taken`, `unit_id`,
    `only_unit`, `pool`) read as the current ones."""
    if payload.get("event") == "transition_taken":
        payload = {**payload, "event": "edge_taken"}
    if any(old in payload for old in _RENAMED_FIELDS):
        payload = {_RENAMED_FIELDS.get(k, k): v for k, v in payload.items()}
    return _EVENT_ADAPTER.validate_python(payload)


def estimate_text(cost_usd_estimated: float) -> str:
    """An estimated dollar cost, marked as an estimate."""
    return f"~${cost_usd_estimated:.4f} est."


def format_duration(duration_ms: int) -> str:
    """Format a duration in milliseconds as compact human-readable d/h/m/s text."""
    ms = max(0, duration_ms)
    if ms < 60_000:
        tenths = round(ms / 100)
        if tenths < 600:
            return f"{tenths / 10:.1f}s"
    total_seconds = round(ms / 1000)
    days, rem = divmod(total_seconds, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, seconds = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m {seconds}s"
    if hours:
        return f"{hours}h {minutes}m {seconds}s"
    return f"{minutes}m {seconds}s"


def _usage(
    tokens: int, cost_usd: float | None, duration_ms: int, denials: int, estimated: float | None = None
) -> str:
    parts = [format_duration(duration_ms), f"tokens={tokens}"]
    if cost_usd is not None:
        parts.append(f"${cost_usd:.4f}")
    if estimated is not None:
        parts.append(estimate_text(estimated))
    if denials:
        parts.append(f"denials={denials}")
    return " ".join(parts)


SUMMARY_CHARS = 60
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


def _cut(text: str, limit: int = SUMMARY_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def summarize_output(value: Any) -> str:
    """A short summary of one declared output, by its JSON shape alone.

    A list shows its item count; a list of objects with `severity` adds the count per
    severity, a list of objects with a boolean `met` shows met of total. A string shows its
    first line, other values their JSON, both cut to `SUMMARY_CHARS` with `…`.
    """
    if isinstance(value, list):
        objs = [x for x in value if isinstance(x, dict)]
        if value and len(objs) == len(value):
            if all(isinstance(x.get("met"), bool) for x in objs):
                return f"{sum(1 for x in objs if x['met'])}/{len(objs)} met"
            if all("severity" in x for x in objs):
                counts: dict[str, int] = {}
                for x in objs:
                    key = str(x["severity"])
                    counts[key] = counts.get(key, 0) + 1
                order = sorted(counts, key=lambda k: _SEVERITY_RANK.get(k.lower(), len(_SEVERITY_RANK)))
                return f"{len(value)} ({', '.join(f'{k} {counts[k]}' for k in order)})"
        return str(len(value))
    if isinstance(value, str):
        lines = value.strip().splitlines() or [""]
        first = lines[0].strip()
        if len(lines) > 1 and len(first) < SUMMARY_CHARS:
            return first + "…"
        return _cut(first)
    return _cut(json.dumps(value, ensure_ascii=False))


def _run_relative(path: str, runs_dir: Path | None) -> str:
    """`path` relative to its run directory when it lies inside `runs_dir/<run-id>/`."""
    if runs_dir is None:
        return path
    try:
        rel = Path(path).resolve().relative_to(runs_dir.resolve())
    except ValueError:
        return path
    return Path(*rel.parts[1:]).as_posix() if len(rel.parts) > 1 else path


def head_state_text(head: str | None, dirty: bool | None) -> str | None:
    """Short display of a workspace's starting HEAD and dirty flag: `head <sha12> (clean|dirty)`."""
    flag = "dirty" if dirty else "clean" if dirty is not None else None
    if head is not None and flag is not None:
        return f"head {head[:12]} ({flag})"
    if head is not None:
        return f"head {head[:12]}"
    return flag


def one_line(text: str) -> str:
    """Render a command or message on one line without losing newlines."""
    return text.replace("\r\n", "\\n").replace("\n", "\\n")


def format_event(
    ev: JournalEvent, *, runs_dir: Path | None = None, full: bool = False, run_id: str | None = None
) -> str:
    """One human-readable line for a journal event (`dop run --log`).

    A node start names its attempt by `attempt_ref`, with the run when `run_id` is given (a log
    of one run names the run on its `run_started` line), and the attempt's runner beside it.

    With `runs_dir`, the `run_started` line names the run directory and paths inside it print
    relative to it. Declared outputs print as summaries (`summarize_output`), or whole as JSON
    with `full`.
    """
    time = ev.ts[11:19]
    match ev:
        case RunStartedEvent():
            if ev.wave_units is not None:
                what = f"{ev.run_id} workflow={ev.workflow} wave units={','.join(ev.wave_units) or '—'}"
            else:
                what = f"{ev.run_id} workflow={ev.workflow} task={ev.only_task or '—'}"
                if ev.wave_run:
                    what += f" wave={ev.wave_run}"
            if ev.resumed:
                what += " (resumed)"
            if ev.route_override is not None:
                what += f" · {ev.route_override.describe()}"
            if ev.intake_filters:
                what += f" · intake {','.join(ev.intake_filters)}"
            if runs_dir is not None:
                what += f" · dir {runs_dir / ev.run_id}"
        case NodeStartedEvent():
            what = f"{ev.node_id} ({ev.node_type}) {attempt_ref(run_id, ev.task_id, ev.step_id, ev.attempt)}"
            if ev.harness:
                what += f" · {runner_label(ev.harness, ev.model, ev.effort)}"
            if state := head_state_text(ev.head, ev.dirty):
                what += f" · {state}"
            if ev.log_path:
                what += f" · log {_run_relative(ev.log_path, runs_dir)}"
        case StepSilentEvent():
            what = f"{ev.node_id} {ev.warning}"
        case SessionBoundEvent():
            what = f"{ev.node_id} session {ev.session_id}"
        case StartDroppedEvent():
            what = f"{ev.node_id} starts anew, as the lane was removed"
            if ev.session_id is not None:
                what += f"; session {ev.session_id} is not continued"
        case ToolDeniedEvent():
            what = f"{ev.node_id} {ev.tool}: {ev.reason}"
        case NodeWaitingEvent():
            what = f"{ev.node_id} {ev.reason}"
            if ev.exit_code is not None:
                what += f" · exit {ev.exit_code}"
            if ev.cmd is not None:
                what += f" · cmd {one_line(ev.cmd)}"
            if ev.wait_seconds is not None:
                what += f" ({ev.wait_seconds}s)"
            if ev.resets_at is not None:
                what += f" · resets {epoch_iso(ev.resets_at)}"
        case LockWaitingEvent():
            what = f"{ev.node_id} {lock_wait_text(ev.kind, ev.lock, ev.holders)}"
        case LockAcquiredEvent():
            holds = {
                "land": f"lands on '{ev.lock}'",
                "lock": f"holds lock '{ev.lock}'",
                "account": f"holds a slot of account '{ev.lock}'",
            }
            what = f"{ev.node_id} {holds[ev.kind]}"
        case NodeCompletedEvent():
            measured, estimated = cost_parts(ev)
            what = f"{ev.node_id} · {_usage(ev.tokens, measured, ev.duration_ms, ev.denials, estimated)}"
            if ev.exit_code is not None:
                what += f" · exit {ev.exit_code}"
            if ev.cmd is not None:
                what += f" · cmd {one_line(ev.cmd)}"
            if ev.outputs and full:
                what += f" · outputs {json.dumps(ev.outputs, ensure_ascii=False)}"
            elif ev.outputs:
                what += " · outputs " + "; ".join(f"{k}: {summarize_output(v)}" for k, v in ev.outputs.items())
            if ev.absent:
                what += f" · absent {', '.join(ev.absent)}"
        case NodeFailedEvent():
            what = f"{ev.node_id} {ev.end_kind}: {ev.error}"
            if ev.exit_code is not None:
                what += f" · exit {ev.exit_code}"
            if ev.cmd is not None:
                what += f" · cmd {one_line(ev.cmd)}"
            measured, estimated = cost_parts(ev)
            what += f" · {_usage(ev.tokens, measured, ev.duration_ms, ev.denials, estimated)}"
        case NodeCancelledEvent():
            what = f"{ev.node_id} cancelled"
            measured, estimated = cost_parts(ev)
            if measured is not None:
                what += f" · ${measured:.4f}"
            if estimated is not None:
                what += f" · {estimate_text(estimated)}"
            if ev.runs:
                what += f" · {len(ev.runs)} remote run{'s' if len(ev.runs) != 1 else ''}"
        case TaskCreatedEvent():
            what = f"{ev.node_id} draft {ev.index} -> {ev.created}"
            if ev.labels_dropped:
                what += f" · labels dropped {', '.join(ev.labels_dropped)}"
        case BoardWriteEvent():
            target = f" {ev.target_task_id}" if ev.target_task_id else ""
            what = f"{ev.node_id} {ev.op}{target}"
            if ev.labels_dropped:
                what += f" · labels dropped {', '.join(ev.labels_dropped)}"
            what += " · written" if ev.ok else f" · write failed: {ev.error}"
        case EdgeTakenEvent():
            what = f"{ev.node_id} {ev.edge} -> {ev.target} (#{ev.count})"
        case SwitchTakenEvent():
            what = f"{ev.node_id} switch {ev.by}={ev.value!r} -> {ev.target}"
        case ParallelEndedEvent():
            what = f"{ev.node_id} {len(ev.attempts) - len(ev.failed)} of {len(ev.attempts)} members delivered"
            if ev.failed:
                what += f" · failed: {', '.join(m.module for m in ev.failed)}"
            if ev.outcome == "waits":
                what += f" · waits for {ev.account}"
            elif ev.outcome == "failed":
                what += f" · fewer than min {ev.min}"
        case WhenEvaluatedEvent():
            what = f"{ev.node_id} {f'{ev.edge} ' if ev.edge else ''}when `{ev.when}` "
            what += ("holds" if ev.holds else "does not hold") + (" (forced)" if ev.forced else "")
        case RoundsCarriedEvent():
            counts = ", ".join(f"{k}={v}" for k, v in sorted(ev.edge_counts.items()))
            what = f"{ev.task_id} carried edge rounds from {ev.from_run}" + (f": {counts}" if counts else "")
        case RoundsResetEvent():
            what = f"{ev.task_id} edge rounds reset"
            if ev.from_run:
                what += f" (from {ev.from_run})"
            if ev.reason:
                what += f" · {ev.reason}"
        case LoopEndedEvent():
            what = (
                f"{ev.node_id} attempt {ev.attempt}: {ev.reason} -> {ev.outcome} · "
                f"{len(ev.open_findings)} open findings"
            )
        case ResidualNotePostedEvent():
            what = f"residual findings note posted · {ev.count} findings"
        case AttemptCommentEvent():
            what = f"{ev.node_id} attempt {ev.attempt} · " + ("posted" if ev.ok else f"write failed: {ev.error}")
        case RunSummaryNoteEvent():
            what = "run summary note " + ("posted" if ev.ok else f"write failed: {ev.error}")
        case OpenHumanCriteriaEvent():
            what = f"open for a person · {'; '.join(ev.items)}"
        case LandedHeldEvent():
            what = f"{ev.task_id} held from landed · open criteria: {'; '.join(ev.items)}"
            if ev.error:
                what += f" · note failed: {ev.error}"
            elif not ev.noted:
                what += " · no board note written"
        case BoardTransitionEvent():
            what = f"{ev.task_id} {ev.task_event} -> {ev.status}"
            if ev.labels_added or ev.labels_removed:
                what += " · labels " + " ".join([f"+{x}" for x in ev.labels_added] + [f"-{x}" for x in ev.labels_removed])
            what += " · written" if ev.ok else f" · write failed: {ev.error}"
        case SnapshotTakenEvent():
            what = f"{ev.node_id} attempt {ev.attempt} -> {ev.ref}"
        case LandedDirtyEvent() | LaneCommitsLeftOutEvent() | KeptLaneGoneEvent():
            what = ev.warning
        case LandSkippedEvent():
            what = f"{ev.flow} skipped · {ev.reason}"
        case LaneReleaseEvent():
            what = f"{ev.lane} {'released' if ev.released else 'kept'} · {ev.reason}"
        case RunCompletedEvent():
            outcome = "ok" if ev.ok else f"parked ({ev.park.kind}): {ev.park.reason}" if ev.park else "failed"
            what = f"{ev.run_id} {outcome} · {format_duration(ev.duration_ms)}"
            if ev.error:
                what += f" · {ev.error}"
        case RunClosedEvent():
            what = f"{ev.run_id} closed"
            if ev.reason:
                what += f" · {ev.reason}"
        case LaneMergedEvent():
            what = f"{ev.lane} {ev.mode} {'merged' if ev.ok else 'not merged'}"
            if ev.error:
                what += f" · {ev.error}"
        case NotifierFailedEvent():
            what = f"{ev.notifier} failed on {ev.notified} · {ev.error}"
        case DeprecatedTermEvent():
            what = f"{ev.old} is deprecated, use {ev.new} · {ev.where}"
        case (
            WorkflowChangedEvent()
            | PolicyChangedEvent()
            | ResumeConfigChangedEvent()
            | WorkDiscardedEvent()
            | NodeSkippedEvent()
            | RouteFallbackEvent()
        ):
            what = ev.warning
        case ResumeChangesAcceptedEvent():
            what = "accepted configuration changes: " + "; ".join(c.format() for c in ev.changes)
            if ev.actor is not None:
                what += f" · by {ev.actor.name} <{ev.actor.email}>"
        case PoolStartedEvent():
            what = f"{ev.node_id} units {', '.join(ev.units) or '—'}"
            if ev.order:
                what += f" · order {ev.order} from {ev.order_source or 'workflow'}"
            if ev.intake == "live":
                what += f" · intake live from {ev.intake_source or 'workflow'}"
            if ev.kept_out:
                what += " · kept out " + "; ".join(f"{k.task}: {k.reason}" for k in ev.kept_out)
        case PoolIntakeEvent():
            what = f"{ev.node_id} intake {ev.intake} from cli"
        case PoolOrderEvent():
            what = f"{ev.node_id} order {ev.order} from {ev.order_source}"
        case PoolUnitAddedEvent():
            what = f"{ev.node_id} added {ev.unit}"
            if ev.unit_tasks and ev.unit_tasks != [ev.unit]:
                what += f" ({', '.join(ev.unit_tasks)})"
            if ev.source == "intake":
                what += " from the intake"
        case PoolUnitDroppedEvent():
            what = f"{ev.node_id} dropped {ev.unit}"
        case PoolUnitMovedEvent():
            what = f"{ev.node_id} moved {ev.unit} {ev.direction}"
            if ev.order:
                what += f" · order {', '.join(ev.order)}"
        case WaveUpdatedEvent():
            took = " and ".join(n for n, on in (("policy", ev.policy), ("prompts", ev.prompts)) if on)
            what = f"wave took the {took} as it is now: {'; '.join(ev.changes) or 'nothing changed'}"
        case PoolStoppingEvent():
            what = f"{ev.node_id} {'starts no further unit (dop stop)' if ev.stopping else 'starts units again'}"
        case UnitRunStartedEvent():
            what = f"{ev.node_id} {ev.unit} run {ev.run_id or '—'} · {ev.lane}"
        case UnitRunEndedEvent():
            what = f"{ev.node_id} {ev.unit} {ev.status}, {'landed' if ev.landed else 'not landed'}"
            if ev.error:
                what += f" · {ev.error}"
        case PassEndedEvent():
            what = f"{ev.task_id} pass ended ok" + (", landed" if ev.landed else "")
        case UnitPlannedEvent():
            what = f"packages {describe([p.tasks for p in ev.packages])} ({ev.source})"
            if ev.left_out:
                what += " · left out " + "; ".join(f"{e.task}: {e.reason}" for e in ev.left_out)
        case UnitRunParkedEvent():
            if ev.account is not None or ev.until is not None:
                what = f"{ev.node_id} {ev.unit} run {ev.run_id or '—'} parked on {ev.account or 'an account'}"
                if ev.wait_seconds is not None:
                    what += f", reset in {ev.wait_seconds}s"
                what += " · the pool waits for it" if ev.waits else " · beyond the wait: the wave parks"
            else:
                what = f"{ev.node_id} {ev.unit} run {ev.run_id or '—'} parked"
                if ev.reason:
                    what += f": {ev.reason}"
                what += " · set aside, the other units run on"
        case PoolEndedEvent():
            what = (
                f"{ev.node_id} landed {', '.join(ev.landed) or '—'} · "
                f"not landed {', '.join(ev.not_landed) or '—'}"
            )
    what = " ".join(what.split())  # one line: fold newlines from errors and outputs
    return f"{time} {ev.event:<16} {what}"


# ------------------------------------------------------------------ state


class StickyRoute(BaseModel):
    """Harness/model binding of a node's latest attempt, kept across resumes (ADR-0001: never switch mid-session)."""

    account: str | None = None
    harness: str
    model: str
    effort: str | None = None
    experiment: str | None = None
    arm: str | None = None
    route: str | None = None  # the key of the route that chose the account
    prefer: str | None = None  # the route's preference that chose the account
    log_path: str | None = None
    switch_mode: Literal["continue", "park", "takeover", "restart"] | None = None
    takeover_from: str | None = None


class NodeRecord(BaseModel):
    """Reconstructed state of the latest execution of one node."""

    node_id: str
    flow: str
    step_id: str
    module: str | None = None
    node_type: str
    task_id: str | None = None
    status: Literal["running", "waiting", "completed", "failed"] = "running"
    started_at: str | None = None
    waiting_reason: str | None = None  # why a `waiting` node waits
    resets_at: int | None = None  # reset time (epoch seconds) of the account a `waiting` node waits for
    attempt: int = 1
    account: str | None = None
    harness: str | None = None
    model: str | None = None
    actual_model: str | None = None  # reported by the runner; `model` stays the requested one
    effort: str | None = None
    experiment: str | None = None
    arm: str | None = None
    session_id: str | None = None
    log_path: str | None = None
    switch_mode: Literal["continue", "park", "takeover", "restart"] | None = None
    takeover_from: str | None = None
    tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    # dopflow's estimate from the reported tokens and the policy's price, when the runner reports no cost
    cost_usd_estimated: float | None = None
    duration_ms: int = 0
    denials: int = 0
    outputs: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    end_kind: str | None = None
    edge_taken: bool = False
    # the `parallel` step the node runs in as a member
    parallel: str | None = None
    # the latest silence reported for this execution, until the node waits or ends
    silent: StepSilentEvent | None = None


def waiting_text(rec: NodeRecord) -> str:
    """What a `waiting` node waits for, with the reset time when one is known."""
    text = rec.waiting_reason or "waiting"
    if rec.resets_at is not None:
        text += f" · resets {epoch_iso(rec.resets_at)}"
    return text


def waiting_reason(state: RunState) -> str | None:
    """What the latest `waiting` node or step of `state` waits for, or None when none waits."""
    for key in reversed(state.node_order):
        rec = state.nodes.get(key)
        if rec is not None and rec.status == "waiting" and rec.waiting_reason:
            return waiting_text(rec)
    # a `parallel` step that waits for a quota has no record of its own
    wait = state.quota_wait
    return f"{wait.reason} · resets {epoch_iso(wait.until)}" if wait is not None else None


def holders_text(holders: Sequence[LockHolder]) -> str:
    """Each holding run with its task and node; `another process` when none is named."""
    named = []
    for holder in holders:
        task = holder.task_id if holder.task_id != holder.run_id else None
        detail = ", ".join(part for part in (task, holder.node_id) if part)
        named.append(f"run {holder.run_id} ({detail})" if detail else f"run {holder.run_id}")
    return "; ".join(named) or "another process"


def lock_wait_text(kind: LockKind, lock: str, holders: Sequence[LockHolder]) -> str:
    """What a wait for a lock or a slot shows: what it waits for and each run that holds it."""
    waits = {
        "land": f"waiting to land on '{lock}'",
        "lock": f"waiting for lock '{lock}'",
        "account": f"waiting for a slot of account '{lock}'",
    }
    return f"{waits[kind]} held by {holders_text(holders)}"


class LockWait(BaseModel):
    """The lock or account slot a run waits for now; `since` is when this wait began, whoever held it
    then."""

    kind: LockKind
    lock: str
    node_id: str
    since: str
    holders: list[LockHolder]

    @property
    def text(self) -> str:
        return lock_wait_text(self.kind, self.lock, self.holders)


class QuotaWait(BaseModel):
    """The wait of a run for the quota of an account; `since` and `until`, the expected end, are epoch
    seconds."""

    node_id: str
    reason: str
    since: int
    until: int


def _quota_wait(ev: NodeWaitingEvent) -> QuotaWait | None:
    """The quota wait `ev` opens, or None: a park of a failed step and a wait with neither a reset
    time nor a duration (a full account, a parking exit code) wait for no quota."""
    if ev.parks_step or (ev.resets_at is None and ev.wait_seconds is None):
        return None
    since = int(datetime.fromisoformat(ev.ts).timestamp())
    return QuotaWait(
        node_id=ev.node_id,
        reason=printable(" ".join(ev.reason.split())),
        since=since,
        until=ev.resets_at if ev.resets_at is not None else since + (ev.wait_seconds or 0),
    )


class PendingThen(BaseModel):
    """A `goto … then:` jump that must happen once the goto target finishes."""

    source: str
    goto: str
    then: str


class RunState(BaseModel):
    """Deterministic run state folded from an `events.jsonl` stream."""

    run_id: str = ""
    workflow: str = ""
    entry: str = "build"
    only_task: str | None = None
    # the `--intake` clauses of the run, from its `run_started`
    intake_filters: list[str] = Field(default_factory=list)
    # a wave run's units as it started; None for any other run
    wave_units: list[str] | None = None
    # the tasks of each wave unit that holds several; a unit of one task is absent
    wave_unit_tasks: dict[str, list[str]] | None = None
    # the wave run that started this unit run; None for any other run
    wave_run: str | None = None
    # the tasks of a unit run, in pass order; None for a run of one task
    unit_tasks: list[str] | None = None
    # the title of the run's task (its first one) and the name of the folder the run works in
    title: str | None = None
    worktree: str | None = None
    # the tasks the run's land flow landed, as its last `run_completed` journals them
    landed_tasks: list[str] = Field(default_factory=list)
    # the packages of a unit run of several tasks, in pass order, and the tasks its split left out;
    # None before the run planned them and for a run of one task
    packages: list[list[str]] | None = None
    left_out: list[LeftOut] = Field(default_factory=list)
    # the tasks of a unit run whose pass ended ok, in the order the passes ended
    passed_tasks: list[str] = Field(default_factory=list)
    # per task, the agent criteria numbers reported `met: true` in its unit pass
    met_criteria: dict[str, MetCriteria] = Field(default_factory=dict)
    status: Literal["running", "completed", "failed", "parked", "interrupted", "closed"] = "interrupted"
    # the park a node delivered, when the run ended parked
    park: TaskPark | None = None
    resumes: int = 0
    nodes: dict[str, NodeRecord] = Field(default_factory=dict)
    # per node that waits, the lock it waits for, as the journal ends; a process that died leaves it standing
    lock_waits: dict[str, LockWait] = Field(default_factory=dict)
    # per node that waits, the quota it waits for, as the journal ends; a process that died leaves it standing
    quota_waits: dict[str, QuotaWait] = Field(default_factory=dict)
    node_order: list[str] = Field(default_factory=list)
    start_counts: dict[str, int] = Field(default_factory=dict)
    sticky_by_node: dict[str, StickyRoute] = Field(default_factory=dict)
    sessions_by_node: dict[str, str] = Field(default_factory=dict)
    outputs: dict[str, Any] = Field(default_factory=dict)
    edge_counts: dict[str, int] = Field(default_factory=dict)
    pending_then: dict[str, PendingThen] = Field(default_factory=dict)
    open_findings_by_node: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    residual_by_node: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    residual_note_posted: bool = False
    # the tasks whose residual findings note was posted; "" stands for a note that names no task
    residual_note_tasks: list[str] = Field(default_factory=list)
    # `<node key>#<attempt>` of each attempt whose `tasks.comments` comment was posted
    attempt_comments: list[str] = Field(default_factory=list)
    run_summary_posted: bool = False
    total_tokens: int = 0
    total_cached_tokens: int = 0
    total_usage: TokenUsage = Field(default_factory=TokenUsage)
    has_usage: bool = False
    total_cost_usd: float = 0.0
    has_known_cost: bool = False
    # estimates apart from the measured total: dopflow's arithmetic, not a cost a runner reported
    total_cost_usd_estimated: float = 0.0
    has_estimated_cost: bool = False
    total_denials: int = 0
    duration_ms: int = 0
    error: str | None = None
    closed_reason: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    # warnings the run journaled for its reader, such as a workflow file that changed under it
    warning_events: list[WarningEvent] = Field(default_factory=list)

    @property
    def lock_wait(self) -> LockWait | None:
        """The lock wait that began last; only members of a `parallel` step wait beside each other."""
        return next(reversed(self.lock_waits.values()), None)

    @property
    def quota_wait(self) -> QuotaWait | None:
        """The quota wait that began last; only members of a `parallel` step wait beside each other."""
        return next(reversed(self.quota_waits.values()), None)

    @property
    def warnings(self) -> list[str]:
        """The full text of each warning."""
        return [ev.warning for ev in self.warning_events]

    @property
    def cost_text(self) -> str:
        """The measured cost and, apart from it, the estimated cost marked as such; `—` for neither."""
        parts = [f"${self.total_cost_usd:.4f}"] if self.has_known_cost else []
        if self.has_estimated_cost:
            parts.append(estimate_text(self.total_cost_usd_estimated))
        return " + ".join(parts) or "—"

    @property
    def usage_text(self) -> str | None:
        """Compact token breakdown (`r / w · cache r [/ w]`), or None when no usage was journaled."""
        if not self.has_usage:
            return None
        u = self.total_usage
        cache = f"cache r {_compact_tokens(u.cache_read)}"
        if u.cache_write:
            cache += f" / w {_compact_tokens(u.cache_write)}"
        return f"r {_compact_tokens(u.input)} / w {_compact_tokens(u.output)} · {cache}"

    @property
    def open_findings(self) -> int:
        """Findings each node's latest review attempt left open when its `on_findings` loop ended."""
        return sum(len(found) for found in self.open_findings_by_node.values())

    def record(self, node_id: str, task_id: str | None = None) -> NodeRecord | None:
        return self.nodes.get(node_key(node_id, task_id))

    def is_node_completed(self, node_id: str, task_id: str | None = None) -> bool:
        rec = self.record(node_id, task_id)
        return rec is not None and rec.status == "completed"

    def is_node_interrupted(self, node_id: str, task_id: str | None = None) -> bool:
        rec = self.record(node_id, task_id)
        return rec is not None and rec.status in {"running", "waiting"}

    def sticky_route_for(self, node_id: str, task_id: str | None = None) -> StickyRoute | None:
        return self.sticky_by_node.get(node_key(node_id, task_id))

    def session_id_for(self, node_id: str, task_id: str | None = None) -> str | None:
        return self.sessions_by_node.get(node_key(node_id, task_id))

    def resume_binding_for(
        self,
        node_id: str,
        task_id: str | None = None,
        *,
        force_resume_session: bool = False,
    ) -> tuple[StickyRoute | None, str | None]:
        """`(sticky_route, resume_session_id)` for (re)starting a node.

        An interrupted node always resumes its own session on its own harness/model; a node re-entered
        through a `session: resume` edge resumes its last session too.
        """
        sticky = self.sticky_route_for(node_id, task_id)
        session_id: str | None = None
        if force_resume_session or self.is_node_interrupted(node_id, task_id):
            session_id = self.session_id_for(node_id, task_id)
        return sticky, session_id


def _compact_tokens(n: int) -> str:
    if n < 1_000:
        return str(n)
    if n < 1_000_000:
        tenths = round(n / 100)
        if tenths < 10_000:
            return f"{tenths / 10:.1f}k"
    return f"{n / 1_000_000:.1f}M"


def _add_usage(total: TokenUsage, delta: TokenUsage) -> TokenUsage:
    return TokenUsage(
        input=total.input + delta.input,
        output=total.output + delta.output,
        thinking=total.thinking + delta.thinking,
        cache_read=total.cache_read + delta.cache_read,
        cache_write=total.cache_write + delta.cache_write,
    )


def _add_cost(
    state: RunState,
    tokens: int,
    cached: int,
    cost: float | None,
    estimated: float | None,
    usage: TokenUsage | None = None,
) -> None:
    state.total_tokens += tokens
    state.total_cached_tokens += cached
    if usage is not None:
        state.total_usage = _add_usage(state.total_usage, usage)
        state.has_usage = True
    if cost is not None:
        state.total_cost_usd += cost
        state.has_known_cost = True
    if estimated is not None:
        state.total_cost_usd_estimated += estimated
        state.has_estimated_cost = True


def _add_record_cost(rec: NodeRecord, cost: float | None, estimated: float | None) -> None:
    if cost is not None:
        rec.cost_usd = (rec.cost_usd or 0.0) + cost
    if estimated is not None:
        rec.cost_usd_estimated = (rec.cost_usd_estimated or 0.0) + estimated


def without_stale_loop_ends(events: list[JournalEvent]) -> list[JournalEvent]:
    """`events` without each stale `loop_ended`: one of an attempt older than the last finished
    attempt of its node says nothing about what is open, as the later attempt's findings stand. It
    counts when the attempt's own `on_findings` edge was taken before it: the event then revises
    that decision (a resume under an edited workflow ends the loop there). From such a revision on,
    the ends of the node's later attempts count too: a later resume may end the loop on one of them."""
    sent: set[tuple[str, int]] = set()
    revised: dict[str, int] = {}  # per node, the oldest attempt whose stale end counts
    started: dict[str, int] = {}
    finished: dict[str, int] = {}
    kept: list[JournalEvent] = []
    for ev in events:
        if isinstance(ev, NodeStartedEvent):
            started[node_key(ev.node_id, ev.task_id)] = ev.attempt
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
            key = node_key(ev.node_id, ev.task_id)
            finished[key] = started.get(key, 0)
        elif isinstance(ev, EdgeTakenEvent) and ev.edge == "on_findings":
            key = node_key(ev.node_id, ev.task_id)
            sent.add((key, started.get(key, 0)))
        elif isinstance(ev, LoopEndedEvent):
            key = node_key(ev.node_id, ev.task_id)
            if ev.attempt < finished.get(key, 0):
                if (key, ev.attempt) in sent:
                    revised[key] = min(ev.attempt, revised.get(key, ev.attempt))
                elif ev.attempt <= revised.get(key, ev.attempt):
                    continue
        kept.append(ev)
    return kept


def standing_loop_end(
    events: list[JournalEvent], node_id: str, task_id: str | None
) -> tuple[LoopEndedEvent | None, int]:
    """The `loop_ended` of node `node_id` whose findings and setting `reconstruct_state` holds (the
    last one that is not stale, unless an attempt of the node delivered findings after it), and the
    last attempt of the node that delivered findings (0: none)."""
    standing: LoopEndedEvent | None = None
    started = delivered = 0
    for ev in without_stale_loop_ends(events):
        if not isinstance(ev, NodeStartedEvent | NodeCompletedEvent | NodeFailedEvent | LoopEndedEvent):
            continue
        if (ev.node_id, ev.task_id) != (node_id, task_id):
            continue
        if isinstance(ev, LoopEndedEvent):
            standing = ev
        elif isinstance(ev, NodeStartedEvent):
            started = ev.attempt
        elif any(k.endswith(".findings") for k in ev.outputs):
            standing, delivered = None, started
    return standing, delivered


def reconstruct_state(events: list[JournalEvent]) -> RunState:
    """Fold an append-only event stream into a `RunState`."""
    state = RunState()
    flow_sequences: dict[str, list[str]] = {}
    finished = False
    # the attempt each node started last, and the nodes whose attempt has not ended
    attempts: dict[str, int] = {}
    unended: set[str] = set()

    for ev in without_stale_loop_ends(events):
        if isinstance(ev, RunStartedEvent):
            state.run_id = ev.run_id
            state.workflow = ev.workflow
            state.entry = ev.entry
            state.only_task = ev.only_task
            state.intake_filters = ev.intake_filters or []
            state.wave_units = ev.wave_units
            state.wave_unit_tasks = ev.wave_unit_tasks
            state.unit_tasks = ev.unit_tasks
            state.wave_run = ev.wave_run
            state.title = ev.task.title if ev.task is not None else state.title
            state.worktree = ev.worktree
            state.started_at = state.started_at or ev.ts
            if ev.resumed:
                state.resumes += 1
            finished = False
            state.status = "running"
            state.lock_waits.clear()
            state.quota_waits.clear()
            state.error = None
            state.closed_reason = None
            # an end an earlier segment reached is not this segment's end
            state.park = None
            state.finished_at = None
            # each start warns about the engine it ran with; what a run did stays across starts
            state.warning_events = [
                w
                for w in state.warning_events
                if isinstance(w, NodeSkippedEvent | RouteFallbackEvent | LaneCommitsLeftOutEvent | KeptLaneGoneEvent)
            ]

        elif isinstance(ev, WarningEvent):
            if not isinstance(ev, KeptLaneGoneEvent) or ev.warns:
                state.warning_events.append(ev)
            if isinstance(ev, NodeSkippedEvent):
                key = node_key(ev.node_id, ev.task_id)
                seq = flow_sequences.setdefault(scope_key(ev.flow, ev.task_id), [])
                if key not in seq:
                    seq.append(key)
                if key not in state.node_order:
                    state.node_order.append(key)
                state.nodes[key] = NodeRecord(
                    node_id=ev.node_id,
                    flow=ev.flow,
                    step_id=ev.step_id,
                    module=ev.module,
                    node_type="exec",
                    task_id=ev.task_id,
                    status="completed",
                    end_kind="skipped",
                )

        elif isinstance(ev, NodeStartedEvent):
            key = node_key(ev.node_id, ev.task_id)
            seq = flow_sequences.setdefault(scope_key(ev.flow, ev.task_id), [])
            # A loop re-entering an earlier step invalidates everything after it in that flow
            # instance, so resume never skips work of the abandoned iteration.
            if key in seq:
                idx = seq.index(key)
                beside = [
                    k
                    for k in seq[idx + 1 :]
                    if ev.parallel is not None and k in state.nodes and state.nodes[k].parallel == ev.parallel
                ]
                for trailing in seq[idx + 1 :]:
                    if trailing not in beside:  # a member restarts nothing of its neighbours
                        state.nodes.pop(trailing, None)
                seq[idx + 1 :] = beside
            else:
                seq.append(key)
            if key not in state.node_order:
                state.node_order.append(key)
            state.start_counts[key] = state.start_counts.get(key, 0) + 1

            # a start continues an attempt that has not ended, as in `build_replay_log`
            continued = key in unended
            if not continued and attempts.get(key) != ev.attempt:
                state.sticky_by_node.pop(key, None)  # a new attempt has a route of its own
            unended.add(key)
            attempts[key] = ev.attempt
            state.quota_waits.pop(ev.node_id, None)
            if ev.parallel is not None:  # the step's own wait, for a quota of its failed members, is over
                state.quota_waits.pop(f"{ev.flow}/{ev.parallel}", None)
            if ev.harness and ev.model:
                new_sticky = StickyRoute(
                    account=ev.account,
                    harness=ev.harness,
                    model=ev.model,
                    effort=ev.effort,
                    experiment=ev.experiment,
                    arm=ev.arm,
                    route=ev.route,
                    prefer=ev.prefer,
                )
                if not continued or ev.switch_mode in {"takeover", "restart"}:
                    state.sticky_by_node[key] = new_sticky
                else:
                    state.sticky_by_node.setdefault(key, new_sticky)
            if starts_new_session(ev.harness, ev.switch_mode):
                state.sessions_by_node.pop(key, None)
            sticky = state.sticky_by_node.get(key)
            prev_rec = state.nodes.get(key)
            state.nodes[key] = NodeRecord(
                node_id=ev.node_id,
                flow=ev.flow,
                step_id=ev.step_id,
                module=ev.module,
                node_type=ev.node_type,
                task_id=ev.task_id,
                started_at=ev.ts,
                attempt=ev.attempt,
                account=sticky.account if sticky else ev.account,
                harness=sticky.harness if sticky else ev.harness,
                model=sticky.model if sticky else ev.model,
                effort=sticky.effort if sticky else ev.effort,
                experiment=sticky.experiment if sticky else ev.experiment,
                arm=sticky.arm if sticky else ev.arm,
                session_id=state.sessions_by_node.get(key),
                log_path=ev.log_path or (prev_rec.log_path if prev_rec else None),
                switch_mode=ev.switch_mode,
                takeover_from=ev.takeover_from,
                parallel=ev.parallel,
            )
            scope = scope_key(ev.flow, ev.task_id)
            pend = state.pending_then.get(scope)
            if pend is not None and pend.then == ev.step_id:
                del state.pending_then[scope]

        elif isinstance(ev, StepSilentEvent):
            if rec := state.nodes.get(node_key(ev.node_id, ev.task_id)):
                rec.silent = ev

        elif isinstance(ev, SessionBoundEvent):
            key = node_key(ev.node_id, ev.task_id)
            state.sessions_by_node[key] = ev.session_id
            if rec := state.nodes.get(key):
                rec.session_id = ev.session_id

        elif isinstance(ev, StartDroppedEvent):
            key = node_key(ev.node_id, ev.task_id)
            state.sessions_by_node.pop(key, None)
            if rec := state.nodes.get(key):
                rec.session_id = None

        elif isinstance(ev, ToolDeniedEvent):
            state.total_denials += 1
            if rec := state.nodes.get(node_key(ev.node_id, ev.task_id)):
                rec.denials += 1

        elif isinstance(ev, NodeWaitingEvent):
            state.lock_waits.pop(ev.node_id, None)  # it waits for something else now; a wait for a slot is journaled after
            state.quota_waits.pop(ev.node_id, None)
            if (quota := _quota_wait(ev)) is not None:
                state.quota_waits[ev.node_id] = quota
            measured, estimated = cost_parts(ev)
            _add_cost(state, ev.tokens, ev.cached_tokens, measured, estimated, ev.usage)
            if rec := state.nodes.get(node_key(ev.node_id, ev.task_id)):
                rec.status = "waiting"
                rec.silent = None
                rec.waiting_reason = ev.reason
                rec.resets_at = ev.resets_at
                rec.tokens += ev.tokens
                rec.cached_tokens += ev.cached_tokens
                _add_record_cost(rec, measured, estimated)
                rec.duration_ms += ev.duration_ms

        elif isinstance(ev, NodeCancelledEvent):
            measured, estimated = cost_parts(ev)
            _add_cost(state, 0, 0, measured, estimated)
            if rec := state.nodes.get(node_key(ev.node_id, ev.task_id)):
                _add_record_cost(rec, measured, estimated)

        elif isinstance(ev, LockWaitingEvent):
            state.quota_waits.pop(ev.node_id, None)
            prev = state.lock_waits.pop(ev.node_id, None)
            same = prev is not None and (prev.kind, prev.lock) == (ev.kind, ev.lock)
            state.lock_waits[ev.node_id] = LockWait(
                kind=ev.kind,
                lock=ev.lock,
                node_id=ev.node_id,
                since=prev.since if prev is not None and same else ev.ts,
                holders=ev.holders,
            )

        elif isinstance(ev, LockAcquiredEvent):
            state.lock_waits.pop(ev.node_id, None)

        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
            measured, estimated = cost_parts(ev)
            _add_cost(state, ev.tokens, ev.cached_tokens, measured, estimated, ev.usage)
            unended.discard(node_key(ev.node_id, ev.task_id))
            state.quota_waits.pop(ev.node_id, None)
            rec = state.nodes.get(node_key(ev.node_id, ev.task_id))
            if rec is not None:
                rec.tokens += ev.tokens
                rec.cached_tokens += ev.cached_tokens
                _add_record_cost(rec, measured, estimated)
                rec.duration_ms += ev.duration_ms
                if ev.model:
                    rec.actual_model = ev.model
                if ev.denials > rec.denials:
                    # adapters report the session total; live tool_denied events may have
                    # counted part of it already
                    state.total_denials += ev.denials - rec.denials
                    rec.denials = ev.denials
                rec.outputs = dict(ev.outputs)
                rec.silent = None
                if isinstance(ev, NodeCompletedEvent):
                    rec.status = "completed"
                    rec.error = None
                    rec.end_kind = "ok"
                else:
                    rec.status = "failed"
                    rec.error = ev.error
                    rec.end_kind = ev.end_kind
            state.outputs.update(ev.outputs)
            if any(k.endswith(".findings") for k in ev.outputs):
                # a new review attempt supersedes the open findings of the node's last loop end;
                # a loop end journaled right after it records what this attempt leaves open
                state.open_findings_by_node.pop(node_key(ev.node_id, ev.task_id), None)
                state.residual_by_node.pop(node_key(ev.node_id, ev.task_id), None)

        elif isinstance(ev, RoundsCarriedEvent):
            for count_key, count in ev.edge_counts.items():
                state.edge_counts[count_key] = max(state.edge_counts.get(count_key, 0), count)

        elif isinstance(ev, EdgeTakenEvent):
            key = node_key(ev.node_id, ev.task_id)
            count_key = f"{key}:{ev.edge}"
            state.edge_counts[count_key] = max(
                state.edge_counts.get(count_key, 0), ev.count
            )
            if rec := state.nodes.get(key):
                rec.edge_taken = True
            scope = scope_key(ev.flow, ev.task_id)
            if ev.then and ev.edge and ev.target and ev.target != ev.step_id:
                state.pending_then[scope] = PendingThen(
                    source=ev.step_id, goto=ev.target, then=ev.then
                )

        elif isinstance(ev, ParallelEndedEvent):
            state.outputs[ev.into] = [m.model_dump() for m in ev.failed]

        elif isinstance(ev, LoopEndedEvent):
            state.open_findings_by_node[node_key(ev.node_id, ev.task_id)] = list(ev.open_findings)
            if ev.residual == "note":
                state.residual_by_node[node_key(ev.node_id, ev.task_id)] = list(ev.open_findings)
            else:
                state.residual_by_node.pop(node_key(ev.node_id, ev.task_id), None)

        elif isinstance(ev, ResidualNotePostedEvent):
            state.residual_note_posted = True
            state.residual_note_tasks.append(ev.task_id or "")

        elif isinstance(ev, AttemptCommentEvent) and ev.ok:
            state.attempt_comments.append(f"{node_key(ev.node_id, ev.task_id)}#{ev.attempt}")

        elif isinstance(ev, RunSummaryNoteEvent) and ev.ok:
            state.run_summary_posted = True

        elif isinstance(ev, RunCompletedEvent):
            finished = True
            state.lock_waits.clear()
            state.quota_waits.clear()
            # each `run_completed` carries the run's whole duration, earlier segments included
            state.duration_ms = ev.duration_ms
            state.status = "completed" if ev.ok else "parked" if ev.park is not None else "failed"
            state.park = ev.park
            state.error = ev.error
            state.landed_tasks = list(ev.landed_tasks)
            state.finished_at = ev.ts

        elif isinstance(ev, UnitPlannedEvent):
            state.packages = [list(p.tasks) for p in ev.packages]
            state.left_out = list(ev.left_out)

        elif isinstance(ev, PassEndedEvent):
            if ev.task_id not in state.passed_tasks:
                state.passed_tasks.append(ev.task_id)
            if ev.met_ac or ev.met_dod:
                state.met_criteria[ev.task_id] = MetCriteria(ac=list(ev.met_ac), dod=list(ev.met_dod))

        elif isinstance(ev, RunClosedEvent):
            finished = True
            state.lock_waits.clear()
            state.quota_waits.clear()
            state.status = "closed"
            state.closed_reason = ev.reason
            state.finished_at = ev.ts

    if not finished:
        state.status = "interrupted"
    return state


# ------------------------------------------------------------------ replay


class ExecutionRecord(BaseModel):
    """One execution of a node as journaled: started, optionally bound, optionally terminated."""

    node_id: str
    task_id: str | None = None
    route: StickyRoute | None = None
    session_id: str | None = None
    new_session: bool = False
    """A start of this execution left the node's earlier session behind."""
    log_path: str | None = None
    prompt_kind: Literal["resume"] | None = None
    """`resume` when the execution's latest start sent the follow-up `resume_prompt`."""
    start_head: str | None = None
    """The workspace's HEAD when the execution first started."""
    start_dirty: bool | None = None
    """Whether the workspace held uncommitted changes then."""
    start_state: str | None = None
    """The snapshot of the workspace then, for a writing agent node."""
    start_dropped: bool = False
    """The lane the execution started on was removed: it holds no start state until its next start."""
    terminal: Literal["completed", "failed"] | None = None
    outputs: dict[str, Any] = Field(default_factory=dict)
    absent: list[str] = Field(default_factory=list)  # declared optional outputs the attempt left out
    error: str | None = None
    end_kind: str | None = None
    created: dict[int, str] = Field(default_factory=dict)
    """A `file-tasks` execution: the task created per draft index so far."""
    board_writes: list[BoardWriteEvent] = Field(default_factory=list)
    """Successful `dop board` writes journaled during this execution so far."""
    superseded: bool = False
    """The run parked on a step and this execution is that step's failed one, or ran after it: a
    resume passes it by and runs the node again."""
    spent_rounds: dict[str, int] = Field(default_factory=dict)
    """A superseded execution only: the edge rounds taken up to the park, which stay spent."""
    park: int | None = None
    """A superseded execution only: the index in `ReplayLog.parks` of the park that superseded it."""
    module: str | None = None
    """The module the execution runs; None for a step without one."""
    retried: bool = False
    """This execution's failure ended a wave run that was resumed: the next one runs it again."""

    def retry(self) -> ExecutionRecord:
        """The execution that runs this failed one again, not yet ended: it continues this one's
        session on its route and holds what this one wrote to the board."""
        rerun = self.model_copy(update={"created": dict(self.created), "board_writes": list(self.board_writes)})
        rerun.reopen()
        return rerun

    def start_from(self, ev: NodeStartedEvent) -> None:
        """Take the workspace state the execution starts on from its first `node_started`."""
        self.start_head, self.start_dirty, self.start_state = ev.head, ev.dirty, ev.start_state
        self.start_dropped = False

    def drop_start(self) -> None:
        """Forget the session and the workspace state the execution started on."""
        self.session_id, self.new_session = None, True
        self.start_head = self.start_dirty = self.start_state = None
        self.start_dropped = True

    def reopen(self) -> None:
        """Take this execution's end back."""
        self.terminal = self.error = self.end_kind = None
        self.outputs, self.absent = {}, []
        self.retried = False


class ReplayLog(BaseModel):
    """Per-node execution history used to replay a run deterministically on resume.

    The engine is deterministic given node outcomes, so on resume it re-walks the workflow and consumes
    journaled executions in order: a terminated one returns its recorded outcome without running
    anything, an unterminated one is continued on its sticky harness/model with its session id.
    """

    executions: dict[str, list[ExecutionRecord]] = Field(default_factory=dict)
    parks: list[list[tuple[str, int]]] = Field(default_factory=list)
    """Per park on a step, the `(node key, attempt)` of every execution it superseded, in start order."""
    edge_counts: dict[str, int] = Field(default_factory=dict)
    initial_edge_counts: dict[str, int] = Field(default_factory=dict)
    switches: dict[str, list[SwitchTakenEvent]] = Field(default_factory=dict)
    """The `switch_taken` events per node key, in the order the walk decided them."""
    whens: dict[str, list[WhenEvaluatedEvent]] = Field(default_factory=dict)
    """The `when_evaluated` events per `when_key`, in the order the walk decided them.

    `switches` and `whens` leave out the decisions of a task taken after a superseded or retried
    execution of it started: its next attempt decides anew."""

    def rerun_attempts(self, key: str, attempt: int) -> list[int]:
        """The failed attempts directly before attempt `attempt` of `key` that it runs again, in
        order; empty for an attempt that is no rerun."""
        history = self.executions.get(key, [])
        first = attempt
        while 1 < first <= len(history) + 1 and history[first - 2].retried:
            first -= 1
        return list(range(first, attempt))


def when_key(node_id: str, task_id: str | None, edge: str | None) -> str:
    """The key of one `when:` of a step: its own, or the condition of its edge `edge`."""
    return f"{node_key(node_id, task_id)}:{edge or 'step'}"


def session_totals(events: list[JournalEvent], session_id: str) -> tuple[int, int, float]:
    """`(tokens, cached_tokens, cost)` journaled so far for one session id.

    `cost` is what the session's events booked, measured (`cost_usd`) and estimated
    (`cost_usd_estimated`) together: a runner that reports a session-cumulative cost has it journaled
    under either, depending on the account's billing, and the next attempt subtracts all of it.
    Node events journal per-attempt deltas (a `node_waiting` after an account limit carries the
    limited session's delta), so their sum is the session's last cumulative total.
    """
    current: dict[str, str] = {}
    tokens = cached = 0
    cost = 0.0
    for ev in events:
        if isinstance(ev, SessionBoundEvent):
            current[node_key(ev.node_id, ev.task_id)] = ev.session_id
        elif (
            isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent)
            and current.get(node_key(ev.node_id, ev.task_id)) == session_id
        ):
            tokens += ev.tokens
            cached += ev.cached_tokens
            cost += (ev.cost_usd or 0.0) + (ev.cost_usd_estimated or 0.0)
    return tokens, cached, cost


def session_usage(events: list[JournalEvent], session_id: str) -> TokenUsage | None:
    """Cumulative `TokenUsage` journaled so far for one session id, or None when none was journaled."""
    current: dict[str, str] = {}
    total: TokenUsage | None = None
    for ev in events:
        if isinstance(ev, SessionBoundEvent):
            current[node_key(ev.node_id, ev.task_id)] = ev.session_id
        elif (
            isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent)
            and current.get(node_key(ev.node_id, ev.task_id)) == session_id
            and ev.usage is not None
        ):
            total = ev.usage if total is None else _add_usage(total, ev.usage)
    return total


def session_estimates(events: list[JournalEvent]) -> dict[str, float]:
    """Session id -> the sum of the estimated costs (`cost_usd_estimated`) its node events journaled."""
    current: dict[str, str] = {}
    estimates: dict[str, float] = {}
    for ev in events:
        if isinstance(ev, SessionBoundEvent):
            current[node_key(ev.node_id, ev.task_id)] = ev.session_id
        elif (
            isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent)
            and ev.cost_usd_estimated is not None
        ):
            sid = current.get(node_key(ev.node_id, ev.task_id))
            if sid is not None:
                estimates[sid] = estimates.get(sid, 0.0) + ev.cost_usd_estimated
    return estimates


def session_costs(events: list[JournalEvent]) -> dict[str, float]:
    """Session id -> the sum of the measured costs (`cost_usd`) its node events journaled."""
    current: dict[str, str] = {}
    costs: dict[str, float] = {}
    for ev in events:
        if isinstance(ev, SessionBoundEvent):
            current[node_key(ev.node_id, ev.task_id)] = ev.session_id
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent) and ev.cost_usd is not None:
            sid = current.get(node_key(ev.node_id, ev.task_id))
            if sid is not None:
                costs[sid] = costs.get(sid, 0.0) + ev.cost_usd
    return costs


def run_passes(events: list[JournalEvent]) -> list[list[JournalEvent]]:
    """`events` cut before each `run_started` without `resumed`, one list per pass; what precedes the
    first of them belongs to the first pass.

    `dop run --run-id` of a completed run starts a new pass in the same journal."""
    starts = [i for i, ev in enumerate(events) if isinstance(ev, RunStartedEvent) and not ev.resumed]
    cuts = [0, *starts[1:], len(events)]
    return [events[start:end] for start, end in itertools.pairwise(cuts)]


def latest_pass(events: list[JournalEvent]) -> list[JournalEvent]:
    """The events of the last pass of a run (`run_passes`)."""
    return run_passes(events)[-1]


def build_replay_log(events: list[JournalEvent]) -> ReplayLog:
    """The executions and edges of `events`, as a resume replays them.

    Only the last pass is replayed (`latest_pass`): nothing an earlier one ran counts for it.

    The failed members of a `parallel` step that waits for a quota (`parallel_ended`) run again as
    their next attempts, and so do all of them when the step's failure ended a wave run.

    A wave run that failed and is resumed (`run_started` with `resumed` and `wave_units` after a
    `run_completed` that is not ok) runs the node whose failure ended it again, as its next attempt
    and continuing its session, where a failed run's replay would fail at it once more. The failed
    execution stays ended and is marked `retried`. A journal whose next start of the node carries
    the failed attempt's number continues that execution instead."""
    events = latest_pass(events)
    log = ReplayLog()
    # the execution that terminated last, or the members a `parallel` step that ended last failed with
    last_ended: list[ExecutionRecord] = []
    failing: list[ExecutionRecord] = []  # the failed executions that ended the run
    started: list[ExecutionRecord] = []  # every execution, in start order
    # every `when:` and switch decision, with how many executions had started
    decided: list[tuple[int, WhenEvaluatedEvent | SwitchTakenEvent]] = []

    def forget_decisions_after(execution: ExecutionRecord) -> None:
        first = next(i for i, rec in enumerate(started) if rec is execution)
        decided[:] = [(n, ev) for n, ev in decided if n <= first or ev.task_id != execution.task_id]

    for ev in events:
        if isinstance(ev, NodeWaitingEvent) and ev.parks_step:
            parked = log.executions.get(node_key(ev.node_id, ev.task_id))
            if parked:
                first = next(i for i, rec in enumerate(started) if rec is parked[-1])
                members: list[tuple[str, int]] = []
                for rec in started[first:]:
                    if rec.task_id == ev.task_id:
                        rec.superseded = True
                        rec.spent_rounds = dict(log.edge_counts)
                        rec.park = len(log.parks)
                        key = node_key(rec.node_id, rec.task_id)
                        attempt = next(n for n, other in enumerate(log.executions[key], 1) if other is rec)
                        members.append((key, attempt))
                log.parks.append(members)
                forget_decisions_after(parked[-1])
        elif isinstance(ev, RunCompletedEvent):
            failing = [] if ev.ok else [rec for rec in last_ended if rec.terminal == "failed"]
        elif isinstance(ev, RunStartedEvent):
            if ev.resumed and ev.wave_units is not None:
                for rec in failing:
                    rec.retried = True
                    forget_decisions_after(rec)
            failing = []
        elif isinstance(ev, ParallelEndedEvent):
            ended_failed = [log.executions[node_key(m.node, ev.task_id)][-1] for m in ev.failed]
            for rec in ended_failed if ev.outcome == "waits" else []:
                rec.retried = True
            last_ended = ended_failed if ev.outcome == "failed" else []
        elif isinstance(ev, NodeStartedEvent):
            key = node_key(ev.node_id, ev.task_id)
            execs = log.executions.setdefault(key, [])
            route = (
                StickyRoute(
                    account=ev.account,
                    harness=ev.harness,
                    model=ev.model,
                    effort=ev.effort,
                    experiment=ev.experiment,
                    arm=ev.arm,
                    route=ev.route,
                    prefer=ev.prefer,
                )
                if ev.harness and ev.model
                else None
            )
            if execs and execs[-1].retried:
                if ev.attempt > len(execs):
                    execs.append(execs[-1].retry())
                    execs[-1].start_from(ev)
                    started.append(execs[-1])
                else:
                    execs[-1].reopen()
            if execs and execs[-1].terminal is None:
                # a restart of an interrupted execution continues it (or takes it over)
                if execs[-1].start_dropped:
                    execs[-1].start_from(ev)
                if starts_new_session(ev.harness, ev.switch_mode):
                    execs[-1].new_session = True
                    execs[-1].session_id = None
                if execs[-1].route is None or (ev.switch_mode in {"takeover", "restart"} and route is not None):
                    execs[-1].route = route
                if ev.log_path:
                    execs[-1].log_path = ev.log_path
                if ev.harness:
                    execs[-1].prompt_kind = ev.prompt_kind
                continue
            execs.append(
                ExecutionRecord(
                    node_id=ev.node_id,
                    task_id=ev.task_id,
                    module=ev.module,
                    route=route,
                    new_session=starts_new_session(ev.harness, ev.switch_mode),
                    log_path=ev.log_path,
                    prompt_kind=ev.prompt_kind,
                )
            )
            execs[-1].start_from(ev)
            started.append(execs[-1])
        elif isinstance(ev, SessionBoundEvent):
            bound = log.executions.get(node_key(ev.node_id, ev.task_id))
            if bound:
                bound[-1].session_id = ev.session_id
        elif isinstance(ev, StartDroppedEvent):
            dropped = log.executions.get(node_key(ev.node_id, ev.task_id))
            if dropped:
                dropped[-1].drop_start()
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
            ended = log.executions.get(node_key(ev.node_id, ev.task_id))
            if ended and ended[-1].terminal is None:
                rec = ended[-1]
                rec.terminal = "completed" if isinstance(ev, NodeCompletedEvent) else "failed"
                rec.outputs = dict(ev.outputs)
                rec.absent = list(ev.absent or [])
                last_ended = [rec]
                if isinstance(ev, NodeFailedEvent):
                    rec.error = ev.error
                    rec.end_kind = ev.end_kind
        elif isinstance(ev, TaskCreatedEvent):
            creating = log.executions.get(node_key(ev.node_id, ev.task_id))
            if creating and creating[-1].terminal is None:
                creating[-1].created[ev.index] = ev.created
        elif isinstance(ev, BoardWriteEvent) and ev.ok:
            writing = log.executions.get(node_key(ev.node_id, ev.task_id))
            if writing and writing[-1].terminal is None:
                writing[-1].board_writes.append(ev)
        elif isinstance(ev, RoundsCarriedEvent):
            for ck, count in ev.edge_counts.items():
                log.initial_edge_counts[ck] = max(log.initial_edge_counts.get(ck, 0), count)
                log.edge_counts[ck] = max(log.edge_counts.get(ck, 0), count)
        elif isinstance(ev, EdgeTakenEvent):
            ck = f"{node_key(ev.node_id, ev.task_id)}:{ev.edge}"
            log.edge_counts[ck] = max(log.edge_counts.get(ck, 0), ev.count)
        elif isinstance(ev, SwitchTakenEvent | WhenEvaluatedEvent):
            decided.append((len(started), ev))
    for _, ev in decided:
        if isinstance(ev, SwitchTakenEvent):
            log.switches.setdefault(node_key(ev.node_id, ev.task_id), []).append(ev)
        else:
            log.whens.setdefault(when_key(ev.node_id, ev.task_id, ev.edge), []).append(ev)
    for execs in log.executions.values():
        if execs and execs[-1].retried:  # the rerun has not started yet
            execs.append(execs[-1].retry())
    return log


class PoolPass(BaseModel):
    """One run of a pool step as its wave journal records it: the units it holds, the unit run
    started for each, how each unit ended, and the pool's end when it came."""

    started: PoolStartedEvent
    units: list[str] = Field(default_factory=list)
    """The pool's units after `pool_started` and any `pool_unit_added` / `pool_unit_dropped`."""
    unit_tasks: dict[str, list[str]] = Field(default_factory=dict)
    """Per multi-task unit, its tasks in pass order."""
    unit_runs: dict[str, str] = Field(default_factory=dict)
    """Per unit, the unit run its pool started last (`unit_run_started`)."""
    unit_ends: dict[str, UnitRunEndedEvent] = Field(default_factory=dict)
    ended: PoolEndedEvent | None = None
    order: Literal["critical-path", "board"] | None = None
    """The start order the pass last took, from `pool_started` or a later `pool_order`."""
    manual_order: list[str] | None = None
    """The waiting units' order after the last `pool_unit_moved`, cleared by a later `pool_order`."""
    intake: Literal["fixed", "live"] = "fixed"
    """The intake mode the pass last took, from `pool_started` or a later `pool_intake`."""
    earlier_ends: list[UnitRunEndedEvent] = Field(default_factory=list)
    """The ends of units that run again since (`pool_unit_added`); tasks they landed stay landed."""
    dropped: list[str] = Field(default_factory=list)
    """The tasks of units an operator dropped and no one added again."""
    set_aside: list[str] = Field(default_factory=list)
    """The units whose unit run parked without an account limit and has not started again."""

    def landed_tasks(self) -> set[str]:
        """Every task of the pass that reached the wave lane."""
        return {t for end in [*self.earlier_ends, *self.unit_ends.values()] for t in end.landed_tasks}

    def landed_units(self) -> set[str]:
        """The units whose last unit run landed."""
        return {u for u, end in self.unit_ends.items() if end.landed}

    def held_tasks(self) -> set[str]:
        """Every task of the pool's units, landed before, or dropped."""
        return {t for u in self.units for t in self.unit_tasks.get(u, [u])} | self.landed_tasks() | set(self.dropped)


def pool_passes(events: list[JournalEvent], node_id: str) -> list[PoolPass]:
    """The runs of the pool step `node_id` in a wave journal, in order: each from its `pool_started`
    to the next one's. A pool step a flow re-enters runs more than once."""
    passes: list[PoolPass] = []
    for ev in events:
        if isinstance(ev, PoolStartedEvent) and ev.node_id == node_id:
            passes.append(
                PoolPass(
                    started=ev,
                    units=list(ev.units),
                    unit_tasks={k: list(v) for k, v in ev.unit_tasks.items()},
                    order=ev.order,
                    intake=ev.intake or "fixed",
                )
            )
        elif passes and getattr(ev, "node_id", None) == node_id:
            cur = passes[-1]
            if isinstance(ev, UnitRunStartedEvent) and ev.run_id:
                cur.unit_runs[ev.unit] = ev.run_id
                if ev.unit in cur.set_aside:
                    cur.set_aside.remove(ev.unit)
            elif isinstance(ev, UnitRunParkedEvent) and ev.account is None and ev.until is None:
                if ev.unit not in cur.set_aside:
                    cur.set_aside.append(ev.unit)
            elif isinstance(ev, UnitRunEndedEvent):
                cur.unit_ends[ev.unit] = ev
            elif isinstance(ev, PoolUnitAddedEvent):
                if ev.unit not in cur.units:
                    cur.units.append(ev.unit)
                # a unit taken back waits again: its earlier end and unit run are history
                if (earlier := cur.unit_ends.pop(ev.unit, None)) is not None:
                    cur.earlier_ends.append(earlier)
                added = ev.unit_tasks or [ev.unit]
                cur.dropped = [t for t in cur.dropped if t not in added]
                cur.unit_runs.pop(ev.unit, None)
                cur.unit_tasks.pop(ev.unit, None)
                if ev.unit_tasks and ev.unit_tasks != [ev.unit]:
                    cur.unit_tasks[ev.unit] = list(ev.unit_tasks)
                if cur.manual_order is not None and ev.unit not in cur.manual_order:
                    cur.manual_order.append(ev.unit)
            elif isinstance(ev, PoolUnitDroppedEvent):
                cur.dropped.extend(cur.unit_tasks.get(ev.unit, [ev.unit]))
                if ev.unit in cur.units:
                    cur.units.remove(ev.unit)
                cur.unit_tasks.pop(ev.unit, None)
                if cur.manual_order is not None and ev.unit in cur.manual_order:
                    cur.manual_order.remove(ev.unit)
            elif isinstance(ev, PoolUnitMovedEvent):
                cur.manual_order = list(ev.order)
            elif isinstance(ev, PoolIntakeEvent):
                cur.intake = ev.intake
            elif isinstance(ev, PoolOrderEvent):
                cur.order = ev.order
                cur.manual_order = None
            elif isinstance(ev, PoolEndedEvent):
                cur.ended = ev
    return passes


def open_pool_pass(events: list[JournalEvent]) -> tuple[str, PoolPass] | None:
    """The `(node_id, PoolPass)` of the pool step currently open in a wave journal, or None."""
    node_ids = list(dict.fromkeys(ev.node_id for ev in events if isinstance(ev, PoolStartedEvent)))
    for node_id in reversed(node_ids):
        passes = pool_passes(events, node_id)
        if passes and passes[-1].ended is None:
            return node_id, passes[-1]
    return None


def build_history(events: list[JournalEvent], task_id: str | None) -> dict[str, Any]:
    """A task's history: declared outputs per attempt, nested as `{module: {output: [entry, …]}}`.

    Each entry is `{"attempt": n, "node": node_id, "value": v}`, in journal order; it names the node
    because the attempt number counts per node. An optional output the session left out is the
    entry `{"attempt": n, "node": node_id, "absent": True}`, without a value, so "the agent did not
    say" stays apart from an explicit empty value (ADR-0003). Only the events of `task_id` count, so a task never
    sees another task's attempts. Failed attempts count too when they journaled outputs (a review
    that fails still delivers its findings). Declared output `review.findings` sits under
    `history["review"]["findings"]`.
    """
    attempts: dict[str, int] = {}
    history: dict[str, Any] = {}
    for ev in events:
        if isinstance(ev, NodeStartedEvent) and ev.task_id == task_id:
            attempts[ev.node_id] = ev.attempt
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent) and ev.task_id == task_id:
            attempt = attempts.get(ev.node_id, 1)
            delivered = [(name, {"value": value}) for name, value in ev.outputs.items()]
            for name, entry in [*delivered, *((name, {"absent": True}) for name in ev.absent or [])]:
                cur = history
                *parents, last = name.split(".")
                for part in parents:
                    nxt = cur.setdefault(part, {})
                    if not isinstance(nxt, dict):
                        break
                    cur = nxt
                else:
                    entries = cur.setdefault(last, [])
                    if isinstance(entries, list):
                        entries.append({"attempt": attempt, "node": ev.node_id, **entry})
    return history


def build_snapshots(events: list[JournalEvent], task_id: str | None) -> dict[str, list[str]]:
    """Snapshot refs of a task, `{module: [ref, …]}` in attempt order (journal order)."""
    snapshots: dict[str, list[str]] = {}
    for ev in events:
        if isinstance(ev, SnapshotTakenEvent) and ev.task_id == task_id:
            snapshots.setdefault(ev.module, []).append(ev.ref)
    return snapshots


# ------------------------------------------------------------------ journal files


class EventJournal:
    """Append-only `events.jsonl` reader/writer of one run directory."""

    def __init__(
        self, run_dir: Path, *, listener: Callable[[JournalEvent], None] | None = None
    ) -> None:
        self.run_dir = run_dir
        self.events_path = run_dir / "events.jsonl"
        self.listener = listener  # sees each event after it is written (`dop run --log`)
        self._lock = threading.Lock()
        self._tail: list[JournalEvent] = []  # events read so far by `history`
        self._tail_offset = 0  # bytes of `events.jsonl` already in `_tail`

    @property
    def run_id(self) -> str:
        return self.run_dir.name

    def append(
        self,
        event: JournalEvent,
        *,
        notify_loop: asyncio.AbstractEventLoop | None = None,
        catch_listener_errors: bool = False,
    ) -> None:
        with self._lock:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            line = event.model_dump_json(exclude_none=True)
            append_line(self.events_path, line)
            listener = self.listener
        if listener is None:
            return
        if notify_loop is not None and not notify_loop.is_closed():
            with contextlib.suppress(RuntimeError):
                notify_loop.call_soon_threadsafe(listener, event)
            return
        if catch_listener_errors:
            with contextlib.suppress(Exception):
                listener(event)
            return
        listener(event)

    def read_events(self) -> list[JournalEvent]:
        if not self.events_path.exists():
            return []
        return [parse_event(payload) for payload in read_records(self.events_path)]

    def reconstruct(self) -> RunState:
        return reconstruct_state(self.read_events())

    def replay_log(self) -> ReplayLog:
        return build_replay_log(self.read_events())

    def journaled(self) -> list[JournalEvent]:
        """The events journaled so far; reads only the bytes appended since the last call."""
        return list(self._read_tail())

    def history(self, task_id: str | None) -> dict[str, Any]:
        """`build_history` over the journal; reads only the bytes appended since the last call."""
        return build_history(self._read_tail(), task_id)

    def _read_tail(self) -> list[JournalEvent]:
        if self.events_path.exists():
            with self.events_path.open("rb") as fh:
                fh.seek(self._tail_offset)
                chunk = fh.read()
            end = chunk.rfind(b"\n") + 1  # a torn last line stays unread until it is complete
            for line in chunk[:end].split(b"\n"):
                if line.strip():
                    self._tail.append(parse_event(json.loads(line)))
            self._tail_offset += end
        return self._tail

    def last_full_prompt(self, node_id: str, task_id: str | None) -> str | None:
        """The run-relative path of the latest prompt file a start of node `node_id` for `task_id`
        sent in full (not as a follow-up `resume_prompt`); None when no start did."""
        for ev in reversed(self._read_tail()):
            if (
                isinstance(ev, NodeStartedEvent)
                and (ev.node_id, ev.task_id) == (node_id, task_id)
                and ev.prompt_path
                and ev.prompt_kind is None
            ):
                return ev.prompt_path
        return None

    def start_head(self, node_id: str, task_id: str | None) -> str | None:
        """The `head` of the first `node_started` of node `node_id` for `task_id` since the node last
        completed or its lane was removed (`start_dropped`); None when it has not started since, or
        that start journaled no `head`."""
        first: NodeStartedEvent | None = None
        for ev in self._read_tail():
            if isinstance(ev, NodeStartedEvent | NodeCompletedEvent | StartDroppedEvent) and (
                ev.node_id,
                ev.task_id,
            ) == (node_id, task_id):
                first = (first or ev) if isinstance(ev, NodeStartedEvent) else None
        return first.head if first is not None else None

    def absent(self, node_id: str, task_id: str | None) -> list[str]:
        """The optional outputs the last journaled attempt of node `node_id` left out (`absent` of
        its `node_completed` or `node_failed`); empty when it left none out or never ended."""
        for ev in reversed(self._read_tail()):
            if isinstance(ev, NodeCompletedEvent | NodeFailedEvent) and (ev.node_id, ev.task_id) == (node_id, task_id):
                return list(ev.absent or [])
        return []

    def snapshots(self, task_id: str | None) -> dict[str, list[str]]:
        """`build_snapshots` over the journal, read incrementally like `history`."""
        return build_snapshots(self._read_tail(), task_id)

    def note_deprecated(self, old: str, new: str, where: str) -> None:
        """Journal a `DeprecatedTermEvent` for `old`, unless this run journaled one already."""
        if any(isinstance(ev, DeprecatedTermEvent) and ev.old == old for ev in self._read_tail()):
            return
        self.append(DeprecatedTermEvent(old=old, new=new, where=where))


class _RunCache:
    """In-memory cache of run journals, their events, states and unit-lane replay for one query
    (`run_hold`, `finished_since_start`, `_unit_lanes`), so each journal in `runs_dir` is read at most once."""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = runs_dir
        self._journals: list[EventJournal] | None = None
        self._events: dict[str, list[JournalEvent]] = {}
        self._states: dict[str, RunState] = {}
        self._reached: dict[str, datetime | None] = {}
        self._lanes: dict[str, dict[str, MetCriteria]] | None = None
        self._carried: dict[str, dict[str, MetCriteria]] | None = None

    def journals(self) -> list[EventJournal]:
        if self._journals is None:
            self._journals = list_run_journals(self.runs_dir)
        return self._journals

    def events(self, journal: EventJournal) -> list[JournalEvent]:
        if journal.run_id not in self._events:
            self._events[journal.run_id] = journal.read_events()
        return self._events[journal.run_id]

    def state(self, journal: EventJournal) -> RunState:
        if journal.run_id not in self._states:
            self._states[journal.run_id] = reconstruct_state(self.events(journal))
        return self._states[journal.run_id]

    def reached_base(self, wave_run: str) -> datetime | None:
        if wave_run not in self._reached:
            self._reached[wave_run] = _reached_base(self.runs_dir, wave_run, _cache=self)
        return self._reached[wave_run]

    def _replay_lanes(self) -> None:
        if self._lanes is None:
            carried: dict[str, dict[str, MetCriteria]] = {}
            self._lanes = _unit_lanes(self.runs_dir, carried=carried, _cache=self)
            self._carried = carried

    def lanes(self) -> dict[str, dict[str, MetCriteria]]:
        self._replay_lanes()
        assert self._lanes is not None
        return self._lanes

    def carried(self) -> dict[str, dict[str, MetCriteria]]:
        self._replay_lanes()
        assert self._carried is not None
        return self._carried


def kept_lane_tasks(
    runs_dir: Path, *, exclude_run: str | None = None, _cache: _RunCache | None = None
) -> dict[str, list[str]]:
    """Per unit, the tasks its kept lane holds: a unit run's pass of them ended ok, and their latest
    pass has not reached the base (`_unit_lanes`). `exclude_run` does not count."""
    lanes = (
        _cache.lanes()
        if _cache is not None and exclude_run is None
        else _unit_lanes(runs_dir, exclude_run=exclude_run, _cache=_cache)
    )
    return {unit: list(passes) for unit, passes in lanes.items() if passes}


def lane_is_gone(workspace: object, unit_id: str) -> bool:
    """Whether the workspace provider `workspace` says the unit lane of `unit_id` is removed. A
    provider without `has_lane`, or one that cannot tell, leaves it to the journals."""
    has_lane = getattr(workspace, "has_lane", None)
    return has_lane is not None and has_lane(f"lane-{unit_id}") is False


def existing_lane_tasks(runs_dir: Path, workspace: object) -> dict[str, list[str]]:
    """`kept_lane_tasks` without the units whose lane is gone (`lane_is_gone`): what a reader sees
    before a wave has journaled `kept_lane_gone` for them."""
    return {u: tasks for u, tasks in kept_lane_tasks(runs_dir).items() if not lane_is_gone(workspace, u)}


class _LaneChange(NamedTuple):
    """What a journal event does to the unit lanes: a `pass` puts `task` on the lane of `unit`, a
    `base` takes `task` off every lane as its change reached the base, a `release` empties the
    lane of `unit`, a `gone` takes `task` off the lane of `unit`, which was removed, and a `carry` is a landed pass of the unit run `run` of `unit`, which takes
    every task on that lane along, apart from its `own`; with `brought` they reach the base."""

    at: datetime
    kind: Literal["pass", "base", "release", "gone", "carry"]
    unit: str = ""
    task: str = ""
    met: MetCriteria = MetCriteria()
    run: str = ""
    own: frozenset[str] = frozenset()
    brought: bool = False


def _unit_lanes(
    runs_dir: Path,
    *,
    exclude_run: str | None = None,
    carried: dict[str, dict[str, MetCriteria]] | None = None,
    _cache: _RunCache | None = None,
) -> dict[str, dict[str, MetCriteria]]:
    """Per unit, the passes on its lane that have not reached the base, each task with the criteria
    of its latest one, replayed from all run journals in the order of their events.

    A landing reaches the base at once for a run outside a wave, and for a unit run only when its
    wave run brought it there (`_reached_base`). A lane the engine released holds nothing. A closed
    unit run's passes stay like any other's: the lane carries their commits.

    A lane somebody removed holds none of the `tasks` and `done` its `kept_lane_gone` names. Those it names
    `on_wave_lane`, also the `done` ones among them, are off it as long as the wave run that
    journaled it brought them to the base or still can (`awaits_resume`); once that run is given up,
    a lane cut anew from its wave lane carries them again.

    `carried` collects, per unit run, the tasks of earlier unit runs its landed passes took along,
    each with the criteria its latest pass had met then."""
    cache = _cache if _cache is not None else _RunCache(runs_dir)
    changes: list[_LaneChange] = []
    for journal in cache.journals():
        if journal.run_id == exclude_run:
            continue
        events = cache.events(journal)
        state = cache.state(journal)
        unit = state.only_task if state.wave_run is not None else None
        brought = state.wave_run is None or cache.reached_base(state.wave_run) is not None
        passed: set[str] = set()  # a resumed run journals an ended pass again, which is no new one
        own = frozenset([*(state.unit_tasks or []), *(ev.task_id for ev in events if isinstance(ev, PassEndedEvent))])
        landed_own = set(_landed_passes(events)) - lost_passes(runs_dir, journal, _cache=cache)
        for ev in events:
            at = datetime.fromisoformat(ev.ts)
            if isinstance(ev, PassEndedEvent) and unit is not None and ev.task_id not in passed:
                passed.add(ev.task_id)
                task_landed = ev.landed or ev.task_id in landed_own
                if ev.landed:
                    changes.append(_LaneChange(at, "carry", unit, run=journal.run_id, own=own, brought=brought))
                if task_landed and brought:
                    changes.append(_LaneChange(at, "base", task=ev.task_id))
                else:
                    met = MetCriteria(ac=list(ev.met_ac), dod=list(ev.met_dod))
                    changes.append(_LaneChange(at, "pass", unit, ev.task_id, met))
            elif isinstance(ev, RunCompletedEvent) and brought:
                changes.extend(_LaneChange(at, "base", task=t) for t in ev.landed_tasks)
            elif isinstance(ev, LaneReleaseEvent) and ev.released and unit is not None:
                changes.append(_LaneChange(at, "release", unit))
            elif isinstance(ev, KeptLaneGoneEvent):
                holds = cache.reached_base(journal.run_id) is not None or awaits_resume(state)
                lost = [t for t in ev.done if t not in ev.on_wave_lane]
                off = [*ev.tasks, *lost, *(ev.on_wave_lane if holds else [])]
                changes.extend(_LaneChange(at, "gone", ev.unit, t) for t in off)
    lanes: dict[str, dict[str, MetCriteria]] = {}
    for change in sorted(changes, key=lambda c: c.at):
        if change.kind == "pass":
            lanes.setdefault(change.unit, {})[change.task] = change.met
        elif change.kind == "base":
            for passes in lanes.values():
                passes.pop(change.task, None)
        elif change.kind == "gone":
            lanes.get(change.unit, {}).pop(change.task, None)
        elif change.kind == "carry":
            on_lane = lanes.get(change.unit, {})
            mates = [t for t in on_lane if t not in change.own]
            if carried is not None:
                carried.setdefault(change.run, {}).update({t: on_lane[t] for t in mates})
            if change.brought:
                for passes in lanes.values():
                    for task in mates:
                        passes.pop(task, None)
        else:
            lanes.pop(change.unit, None)
    return lanes


def _completed_at(events: Sequence[JournalEvent]) -> datetime | None:
    """When the run of `events` completed: the time of its last `run_completed`, None without one."""
    ended = (ev for ev in reversed(events) if isinstance(ev, RunCompletedEvent))
    return next((datetime.fromisoformat(ev.ts) for ev in ended), None)


def _reached_base(runs_dir: Path, wave_run: str, *, _cache: _RunCache | None = None) -> datetime | None:
    """When the wave run `wave_run` brought its wave lane to the base: the time it completed, or, for
    one that has not, the time its land flow moved the base (`_moved_base_at`). None when it did
    neither, or when its latest start skipped its land flow (`land_skipped`)."""
    journal = EventJournal(runs_dir / wave_run)
    events = _cache.events(journal) if _cache is not None else journal.read_events()
    state = _cache.state(journal) if _cache is not None else reconstruct_state(events)
    last_start = max((i for i, ev in enumerate(events) if isinstance(ev, RunStartedEvent)), default=0)
    if any(isinstance(ev, LandSkippedEvent) for ev in events[last_start:]):
        return None
    return _completed_at(events) if state.status == "completed" else _moved_base_at(journal.run_dir, events)


def _moved_base_at(run_dir: Path, events: list[JournalEvent]) -> datetime | None:
    """When a `base-write` node of the land flow last moved the base in the latest pass of the run of
    `events`: a step after it, such as a publish, can fail or park the run though the base has the
    work. None when none did, or when the workflow the run journaled cannot be read."""
    flows: dict[str, str] = {}  # the flow of each `base-write` node
    moved: list[tuple[str, str]] = []  # flow and time
    for ev in latest_pass(events):
        if isinstance(ev, NodeStartedEvent) and ev.access == "base-write":
            flows[ev.node_id] = ev.flow
        elif isinstance(ev, NodeCompletedEvent) and ev.base_head is not None and ev.node_id in flows:
            moved.append((flows[ev.node_id], ev.ts))
    land = _land_flows(run_dir, events) if moved else set()
    return next((datetime.fromisoformat(ts) for flow, ts in reversed(moved) if flow in land), None)


def _land_flows(run_dir: Path, events: list[JournalEvent]) -> set[str]:
    """The flows the land flow walks in the workflow the run of `events` journaled at its latest
    start; none without a copy that still reads."""
    started = [ev for ev in events if isinstance(ev, RunStartedEvent) and ev.workflow_file]
    if not started or (source := started[-1].workflow_file) is None:
        return set()
    copy = (run_dir / source.copy_path).resolve()
    if not copy.is_relative_to(run_dir.resolve()):
        return set()
    try:
        spec = journaled_workflow_spec(
            copy.read_bytes(), source.extends or [], context={UNCHECKED_PLUGINS: True}
        )
    except (OSError, ValueError, yaml.YAMLError):
        return set()
    return set(spec.flows_of(spec.scheduler.land)) if spec.scheduler.land else set()


def unended_landed_tasks(
    runs_dir: Path, journal: EventJournal, state: RunState, *, _cache: _RunCache | None = None
) -> list[str]:
    """The tasks that the unit run of `journal`, in state `state`, landed without naming them in a
    `run_completed`: a person closed it, or its wave left it open (`unit_finish`). What it landed
    (`landed_on_wave_lane`) counts once its wave run brought it to the base (`_reached_base`). Empty
    for every other run."""
    if state.wave_run is None or state.status not in ("closed", "interrupted"):
        return []
    events = _cache.events(journal) if _cache is not None else journal.read_events()
    if not _landed_passes(events):
        return []
    reached = _cache.reached_base(state.wave_run) if _cache is not None else _reached_base(runs_dir, state.wave_run)
    if not reached:
        return []
    return landed_on_wave_lane(runs_dir, journal, _cache=_cache)


def wave_lane_heads(runs_dir: Path, unit_id: str, *, exclude_run: str | None = None) -> tuple[list[str], list[str]]:
    """The commits journaled as the head of a wave lane by the waves in which a unit run of
    `unit_id` ran, as `(others, own)`: `own` holds the heads the unit's own landings left, `others`
    every other one. `exclude_run` does not count."""
    journals = [
        (journal.run_id, events, next((e for e in events if isinstance(e, RunStartedEvent)), None))
        for journal in list_run_journals(runs_dir)
        if journal.run_id != exclude_run
        for events in (journal.read_events(),)
    ]
    waves = {start.wave_run for _, _, start in journals if start and start.wave_run and start.only_task == unit_id}
    others: dict[str, None] = {}
    own: dict[str, None] = {}
    for run_id, events, start in journals:
        if run_id in waves:  # the wave's own steps move its lane
            for ev in events:
                if isinstance(ev, NodeStartedEvent | NodeCompletedEvent) and ev.head:
                    others[ev.head] = None
        elif start is not None and start.wave_run in waves:
            for ev in events:
                if isinstance(ev, RunStartedEvent) and ev.base_commit:  # cut from the wave lane's head
                    others[ev.base_commit] = None
                elif isinstance(ev, NodeCompletedEvent) and ev.base_head:  # landed on the wave lane
                    (own if start.only_task == unit_id else others)[ev.base_head] = None
    return list(others), list(own)


def list_run_journals(runs_dir: Path) -> list[EventJournal]:
    """Run journals under `runs_dir`, oldest first: ordered by the UTC start time parsed from the
    run id (`run_order_key`), so old and new id forms interleave by time; runs of the same minute
    by the time their first event was journaled, then by id."""
    if not runs_dir.is_dir():
        return []
    dirs = [p for p in runs_dir.iterdir() if p.is_dir() and (p / "events.jsonl").is_file()]
    dirs.sort(key=journal_order_key)
    return [EventJournal(p) for p in dirs]


def _ts_ms(ts: str) -> int:
    return int(datetime.fromisoformat(ts).timestamp() * 1000)


def run_segments_ms(events: list[JournalEvent]) -> list[int]:
    """Duration of each segment of a run: a segment runs from a `run_started` (the first or a
    resume) to the segment's `run_completed`, or else to the last event journaled before the next
    `run_started`, a `run_closed` or the journal's end (an interruption leaves no event of its own,
    and closing a run is no work of it)."""
    segments: list[int] = []
    start: str | None = None
    end: str | None = None
    ended = False
    for ev in events:
        if isinstance(ev, RunStartedEvent):
            if start is not None and end is not None:
                segments.append(max(0, _ts_ms(end) - _ts_ms(start)))
            start, end, ended = ev.ts, ev.ts, False
        elif start is not None and not ended:
            if isinstance(ev, RunClosedEvent):
                ended = True
            else:
                end = ev.ts
                ended = isinstance(ev, RunCompletedEvent)
    if start is not None and end is not None:
        segments.append(max(0, _ts_ms(end) - _ts_ms(start)))
    return segments


def run_wall_clock_ms(events: list[JournalEvent]) -> int:
    """Wall-clock from the run's first `run_started` to the `run_completed` of its latest segment,
    or else, while that segment runs or after it was interrupted, to the last event before its
    `run_closed`, if it has one."""
    starts = [ev.ts for ev in events if isinstance(ev, RunStartedEvent)]
    if not starts:
        return 0
    latest = next(ev for ev in reversed(events) if isinstance(ev, RunStartedEvent | RunCompletedEvent))
    if isinstance(latest, RunCompletedEvent):
        end = latest.ts
    else:
        close = next((i for i, ev in enumerate(events) if isinstance(ev, RunClosedEvent)), len(events))
        end = events[close - 1].ts
    return max(0, _ts_ms(end) - _ts_ms(starts[0]))


def _first_event_ts(events_path: Path) -> str:
    """`ts` of the first journal event (the run's first `run_started`), "" when unreadable."""
    try:
        with events_path.open(encoding="utf-8") as fh:
            return str(json.loads(fh.readline()).get("ts") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def journal_order_key(run_dir: Path) -> tuple[datetime, str, str]:
    """`run_order_key` with runs whose ids name the same time (new ids name only the minute)
    ordered by the time their journal's first event was written, before the id string. A run
    directory without a journal sorts before every journaled run of its minute."""
    time, run_id = run_order_key(run_dir.name)
    return (time, _first_event_ts(run_dir / "events.jsonl"), run_id)


def bound_order_key(option: str, run_id: str, runs_dirs: list[Path]) -> tuple[datetime, str, str]:
    """`journal_order_key` of the run `run_id` that bounds a selection of runs by start time, from
    the first of `runs_dirs` that holds its journal with a first event. Raises `ValueError` when
    `run_id` is no run id or none of them does: the id alone names only the minute."""
    check_run_id(run_id, option)
    for directory in runs_dirs:
        if _first_event_ts(directory / run_id / "events.jsonl"):
            return journal_order_key(directory / run_id)
    searched = ", ".join(str(d) for d in runs_dirs)
    raise ValueError(f"{option} {run_id}: no journal of this run under {searched}")


def find_latest_run(runs_dir: Path) -> EventJournal | None:
    """The journal of the run that started last (`list_run_journals` order)."""
    journals = list_run_journals(runs_dir)
    return journals[-1] if journals else None


STATE_FILE = "scheduler.json"


def read_state(runs_dir: Path) -> dict[str, Any] | None:
    """The scheduler state file under `runs_dir`, or None when absent or unreadable."""
    path = runs_dir / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def scheduler_alive(state: dict[str, Any]) -> bool:
    """Whether the scheduler of `state` still runs: not stopped, its pid alive and that process the
    one `state` records (`process_identity`). A state without an identity, or a process whose
    identity cannot be read, is judged by the pid alone."""
    pid = state.get("pid")
    if state.get("stopped_at") is not None or not isinstance(pid, int) or not _pid_alive(pid):
        return False
    recorded = state.get("process")
    return not recorded or process_identity(pid) in (recorded, None)


def find_unfinished_runs(runs_dir: Path) -> list[tuple[EventJournal, RunState]]:
    """Runs without `run_completed` (interrupted or closed), oldest first, each with its state."""
    found: list[tuple[EventJournal, RunState]] = []
    for journal in list_run_journals(runs_dir):
        state = journal.reconstruct()
        if state.status not in ("completed", "failed", "parked"):
            found.append((journal, state))
    return found


def find_open_runs(runs_dir: Path) -> list[tuple[EventJournal, RunState]]:
    """Runs without `run_completed` or `run_closed` that may still be running, oldest first, each with its state.

    A run without `run_completed` or `run_closed` is running or interrupted; the journal alone does
    not tell which. While a scheduler is live (`scheduler_alive` on `<runs-dir>/scheduler.json`),
    only the runs it names (`units.<task>.run_id`, and the wave run under `wave`) count; otherwise
    every unclosed unfinished run does.
    """
    owned: set[str] | None = None
    sched = read_state(runs_dir)
    if sched is not None and scheduler_alive(sched):
        units = sched.get("units")
        owned = {
            str(u["run_id"])
            for u in (units.values() if isinstance(units, dict) else [])
            if isinstance(u, dict) and u.get("run_id")
        }
        if sched.get("wave"):
            owned.add(str(sched["wave"]))
    found: list[tuple[EventJournal, RunState]] = []
    for journal in list_run_journals(runs_dir):
        if owned is not None and journal.run_id not in owned:
            continue
        state = journal.reconstruct()
        if state.status not in ("completed", "failed", "parked", "closed"):
            found.append((journal, state))
    return found


class RunCloseError(RuntimeError):
    """A run cannot be closed (missing, already finished, or currently running)."""


def close_run(
    runs_dir: Path, run_id: str, *, reason: str | None = None, repo: Path | None = None
) -> tuple[RunState, bool]:
    """Mark an unfinished run closed by appending `run_closed` to its journal.

    Returns `(state, changed)`, where `changed` is False when the run was already closed.
    Closing a wave run also closes its open unit runs (`open_unit_runs`); a failed wave run can be
    closed, any other failed run cannot.
    A run that journaled an actor at its start records the closer's too, from git config in `repo`
    (default: the working directory); a missing key raises `ActorMissing` and closes nothing.
    Raises `RunCloseError` when the run does not exist, already ended (completed, parked, or failed
    unless it is a wave run), or is in progress: a process owns it or one of the unit runs that would
    close with it (`run_lock`), or a live scheduler names it. Nothing is closed then. Leaves the
    lane, keep refs and journal in place.
    """
    if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        raise RunCloseError(f"invalid run id: {run_id!r}")
    run_dir = runs_dir / run_id
    journal = EventJournal(run_dir)
    if not journal.events_path.is_file():
        raise RunCloseError(f"no run {run_id} in {runs_dir}")

    sched = read_state(runs_dir)
    if sched is not None and scheduler_alive(sched):
        if sched.get("wave") == run_id:
            raise RunCloseError(f"wave run {run_id} is currently running (pid {sched.get('pid')})")
        units = sched.get("units")
        if isinstance(units, dict):
            for info in units.values():
                if (
                    isinstance(info, dict)
                    and info.get("run_id") == run_id
                    and info.get("status") == "running"
                ):
                    raise RunCloseError(
                        f"run {run_id} is currently running in scheduler (pid {sched.get('pid')})"
                    )

    with contextlib.ExitStack() as owned:

        def own(owned_run: str) -> None:
            try:
                owned.enter_context(run_lock(runs_dir, owned_run))
            except OwnedElsewhere as exc:
                raise RunCloseError(str(exc)) from exc

        own(run_id)  # held while closing, so no process takes the run up meanwhile
        state = journal.reconstruct()
        # a failed wave run stays open to `dop resume` until it lands or a person closes it
        if state.status in ("completed", "parked") or (state.status == "failed" and state.wave_units is None):
            raise RunCloseError(f"run {run_id} already ended ({state.status})")
        changed = state.status != "closed"
        actor = (
            git_actor(repo or Path.cwd())
            if changed and any(isinstance(e, RunStartedEvent) and e.actor for e in journal.read_events())
            else None
        )
        # a wave run's open unit runs end with it: no wave resumes them
        units = open_unit_runs(runs_dir, run_id) if state.wave_units is not None else []
        for unit_journal, _ in units:
            own(unit_journal.run_id)
        if changed:
            journal.append(RunClosedEvent(run_id=run_id, reason=reason, actor=actor))
        for unit_journal, _ in units:
            unit_journal.append(RunClosedEvent(run_id=unit_journal.run_id, reason=f"its wave run {run_id} was closed", actor=actor))
    return journal.reconstruct(), changed


def open_unit_runs(runs_dir: Path, wave_run: str) -> list[tuple[EventJournal, RunState]]:
    """The unit runs the wave run `wave_run` started that neither ended nor were closed, oldest
    first, each with its state."""
    return [
        (journal, state)
        for journal, state in find_unfinished_runs(runs_dir)
        if state.wave_run == wave_run and state.status != "closed"
    ]


def find_run_to_follow(
    runs_dir: Path,
) -> tuple[EventJournal | None, list[tuple[EventJournal, RunState]]]:
    """The run to follow when no run id is given, or the open runs when there is no single choice.

    One open run (`find_open_runs`): that run. Two or more: no run, and the open runs. None open:
    the run that started last (`find_latest_run`), or no run when the runs directory holds none.
    """
    open_runs = find_open_runs(runs_dir)
    # a wave run is followed with its unit runs: they are not a choice beside it
    waves = {j.run_id for j, st in open_runs if st.wave_units is not None}
    open_runs = [(j, st) for j, st in open_runs if st.wave_run not in waves]
    if len(open_runs) == 1:
        return open_runs[0][0], open_runs
    if open_runs:
        return None, open_runs
    latest = find_latest_run(runs_dir)
    if latest is not None:
        # the last run after a wave is its last unit run: follow the wave with its units
        wave_run = latest.reconstruct().wave_run
        if wave_run and (runs_dir / wave_run / "events.jsonl").is_file():
            latest = EventJournal(runs_dir / wave_run)
    return latest, []


def current_record(state: RunState) -> NodeRecord | None:
    """The record of the node a run is at: the last started node not yet completed or failed, else
    the last node started; None before any node started. A node a loop back left behind has no
    record and does not count."""
    records = [state.nodes[key] for key in state.node_order if key in state.nodes]
    for rec in reversed(records):
        if rec.status not in ("completed", "failed"):
            return rec
    return records[-1] if records else None


class MemberNow(BaseModel):
    """What a member of the `parallel` step a run is at does now: it runs, or waits for `waiting`.
    The runner fields are those of its attempt, None before one started."""

    node_id: str
    status: Literal["running", "waiting"]
    waiting: str | None = None
    account: str | None = None
    harness: str | None = None
    model: str | None = None
    effort: str | None = None


def members_now(state: RunState) -> list[MemberNow]:
    """The members of the `parallel` step a run is at that have not ended, in the order they started,
    then those that wait to start; empty when the run is at no such step."""
    at = current_record(state)
    if at is None or at.status in ("completed", "failed"):
        at = None
    beside = [
        rec
        for key in state.node_order
        if (rec := state.nodes.get(key)) is not None
        and at is not None
        and at.parallel is not None
        and (rec.flow, rec.task_id, rec.parallel) == (at.flow, at.task_id, at.parallel)
        and rec.status not in ("completed", "failed")
    ]
    waits = {n: w.reason for n, w in state.quota_waits.items()} | {n: w.text for n, w in state.lock_waits.items()}
    # nodes wait beside each other only as members of one step
    if not beside and len(waits) < 2:
        return []
    members = []
    for rec in beside:
        waiting = waits.pop(rec.node_id, None) or (waiting_text(rec) if rec.status == "waiting" else None)
        members.append(
            MemberNow(
                node_id=rec.node_id,
                status="waiting" if waiting else "running",
                waiting=waiting,
                account=rec.account,
                harness=rec.harness,
                model=rec.actual_model or rec.model,
                effort=rec.effort,
            )
        )
    return members + [MemberNow(node_id=n, status="waiting", waiting=text) for n, text in waits.items()]


def members_text(members: Sequence[MemberNow]) -> str:
    """The running members by module, then each waiting one with what it waits for."""
    running = [m.node_id.rpartition("/")[2] for m in members if m.status == "running"]
    parts = [f"{', '.join(running)} running"] if running else []
    parts += [f"{m.node_id.rpartition('/')[2]} {m.waiting}" for m in members if m.status == "waiting"]
    return " · ".join(parts)


def current_node(state: RunState) -> str | None:
    """The node id of `current_record`."""
    rec = current_record(state)
    return rec.node_id if rec else None


def extends_run_file(events: Sequence[JournalEvent]) -> str | None:
    """The path of the workflow file the run of `events` started from, when that file had `extends`;
    None for a run of a single-file workflow."""
    first = next((ev for ev in events if isinstance(ev, RunStartedEvent)), None)
    source = first.workflow_file if first is not None else None
    return source.path if source is not None and source.extends is not None else None


def run_of_workflow(
    journal: EventJournal, state: RunState, *, workflow: str, path: Path | None, any_name: bool = False
) -> bool:
    """Whether the run of `journal` is one of the workflow named `workflow` in the file at `path`.

    A run started with `extends` belongs to the file it started from, any other to its workflow
    name. With `any_name`, as for `dop resume`, a run of the file counts whatever name it started
    under; else it must have that name too. Without a `path`, the name alone decides."""
    started_from = extends_run_file(journal.read_events()) if path is not None else None
    if path is None or started_from is None:
        return state.workflow == workflow
    return started_from == str(path.resolve()) and (any_name or state.workflow == workflow)


def awaits_resume(state: RunState) -> bool:
    """Whether `dop resume` has something left to do on the run: it is interrupted, or a failed wave run."""
    return state.status == "interrupted" or (state.status == "failed" and state.wave_units is not None)


def overtaking_run(runs_dir: Path, journal: EventJournal, *, _cache: _RunCache | None = None) -> str | None:
    """The id of a run of the same workflow file that completed the task of the run of `journal`
    after that run started (`finished_since_start`), so that `dop resume` does not continue it;
    None when there is none."""
    state = _cache.state(journal) if _cache is not None else journal.reconstruct()
    task = state.only_task
    if task is None:
        return None
    return finished_since_start(runs_dir, journal, [task], _cache=_cache).get(task)


def finished_since_start(
    runs_dir: Path,
    journal: EventJournal,
    tasks: Collection[str],
    *,
    since: str | None = None,
    _cache: _RunCache | None = None,
) -> dict[str, str]:
    """For each of `tasks` that another run of the same workflow file completed after the run of
    `journal` started, and after the time `since` when given, the id of the run that did so first.

    When that other run started does not matter: what counts is when it brought the task to the
    base. A completion before the run of `journal` started does not count, so it does not overtake a
    run of a reopened task, and for a task whose pass that run ended ok itself, only a completion
    after that pass does; of a closed run, which lands nothing more, only a landed pass counts
    here. Each pass of a run outside a wave (`run_passes`) counts on its own: one that completed has
    completed its task, at the time it completed, unless it skipped its land flow
    (`land_skipped`), whatever the other passes did. A unit run completes tasks,
    whatever the id of its unit: those it landed, also from a kept lane and also
    when it failed or parked afterwards, and once it completed those whose pass ended ok, so never a
    task its `split` left out nor one it lost with its lane (`lost_passes`). A unit run its wave
    ended without, one a person closed or one left open, completes what `unended_landed_tasks`
    names. What a unit run completes counts at the time its wave run completed (`_reached_base`), so
    nothing does of a wave run that has not, or that skipped its land flow. Runs of a single-file
    workflow finish nothing."""
    cache = _cache if _cache is not None else _RunCache(runs_dir)
    events = cache.events(journal)
    path = extends_run_file(events)
    if path is None:
        return {}
    after = datetime.fromisoformat(events[0].ts)
    if since is not None:
        after = max(after, datetime.fromisoformat(since))
    wanted = set(tasks)
    closed = cache.state(journal).status == "closed"  # lands nothing more
    landed_own = set(_landed_passes(events)) - lost_passes(runs_dir, journal, _cache=cache) if closed else set()
    passed_at: dict[str, datetime] = {}  # its own passes, each at its first journaling
    for ev in events:
        if isinstance(ev, PassEndedEvent) and (not closed or ev.task_id in landed_own):
            passed_at.setdefault(ev.task_id, datetime.fromisoformat(ev.ts))
    completions: list[tuple[datetime, str, list[str]]] = []
    for other in cache.journals():
        if other.run_id == journal.run_id:
            continue
        other_events = cache.events(other)
        unit_run = cache.state(other).wave_run is not None
        # a unit run counts as a whole, any other run pass by pass
        passes = [other_events] if unit_run else run_passes(other_events)
        for pass_events in passes:
            if extends_run_file(pass_events) != path:
                continue
            state = cache.state(other) if len(passes) == 1 else reconstruct_state(pass_events)
            at = _completed_at(pass_events)
            if state.wave_run is not None:
                brought = cache.reached_base(state.wave_run)
                at = None if brought is None else max(brought, at or brought)
            elif state.status != "completed" or (
                # a later start without `--no-land` may have landed what an earlier one skipped
                not state.landed_tasks and any(isinstance(ev, LandSkippedEvent) for ev in pass_events)
            ):
                continue
            if at is None or at <= after:
                continue
            if state.wave_run is None:
                completed = [state.only_task]
            else:
                passed = state.passed_tasks if state.status == "completed" else []
                if passed:
                    lost = lost_passes(runs_dir, other, _cache=cache)
                    passed = [t for t in passed if t not in lost]
                completed = [*state.landed_tasks, *passed, *unended_landed_tasks(runs_dir, other, state, _cache=cache)]
            if done := [t for t in completed if t is not None and t in wanted]:
                completions.append((at, other.run_id, done))
    found: dict[str, str] = {}
    for at, run_id, done in sorted(completions, key=lambda c: c[0]):
        for task in done:
            if task not in passed_at or at > passed_at[task]:
                found.setdefault(task, run_id)
    return found


def finished_note(finished: dict[str, str]) -> str:
    """Which run completed which task, from `finished_since_start`, as a sentence part."""
    by_run: dict[str, list[str]] = {}
    for task, run_id in finished.items():
        by_run.setdefault(run_id, []).append(task)
    return " and ".join(f"run {run_id} completed {', '.join(tasks)}" for run_id, tasks in by_run.items())


class UnitFinish(NamedTuple):
    """What other runs completed of a wave unit: `by` names per task the run that did, and `left`
    lists the tasks nothing completed, neither those runs nor the unit itself by landing them."""

    by: dict[str, str]
    left: list[str]

    @property
    def overtaken(self) -> bool:
        """Whether other runs completed all the unit still had to do, so it is not run again."""
        return bool(self.by) and not self.left


def unit_finish(
    runs_dir: Path,
    journal: EventJournal,
    tasks: Collection[str],
    *,
    landed: Collection[str] = (),
    since: str | None = None,
    unit_id: str = "",
    kept: Collection[str] = (),
    _cache: _RunCache | None = None,
) -> UnitFinish:
    """What other runs completed, after the run of `journal` started (and after `since`), of the
    unit of `tasks`, of which `landed` reached the wave lane already (`finished_since_start`).

    `kept` are the tasks on the kept lane of the unit `unit_id`, the unit's to land as well. For
    one not among `tasks`, what completed it after the pass that put it on the lane counts."""
    cache = _cache if _cache is not None else _RunCache(runs_dir)
    by = finished_since_start(runs_dir, journal, tasks, since=since, _cache=cache)
    mates = [t for t in kept if t not in tasks]
    for mate in mates:
        passing = _passing_unit_run(runs_dir, unit_id, mate, _cache=cache)
        if passing is not None:
            passed = _passed_at(cache.events(passing))[mate].isoformat()  # a closed run's own start does not count
            by.update(finished_since_start(runs_dir, passing, [mate], since=passed, _cache=cache))
    return UnitFinish(by, [t for t in [*tasks, *mates] if t not in by and t not in landed])


def _passing_unit_run(
    runs_dir: Path, unit_id: str, task_id: str, *, _cache: _RunCache | None = None
) -> EventJournal | None:
    """The newest unit run of the unit `unit_id` whose pass of `task_id` its kept lane carries
    (`kept_lane_tasks`)."""
    journals = _cache.journals() if _cache is not None else list_run_journals(runs_dir)
    for journal in reversed(journals):
        state = _cache.state(journal) if _cache is not None else journal.reconstruct()
        if state.wave_run is None or state.only_task != unit_id:
            continue
        if task_id in state.passed_tasks:
            return journal
    return None


def unit_run_finish(
    runs_dir: Path,
    journal: EventJournal,
    wave_events: list[JournalEvent],
    *,
    kept: Callable[[], dict[str, list[str]]] | None = None,
    _cache: _RunCache | None = None,
) -> UnitFinish:
    """`unit_finish` for the interrupted or closed unit run of `journal` of the wave of
    `wave_events`, an interrupted one staying open until `dop close`: of the tasks of its unit,
    without those its `split` left out, since it started. While its wave can still continue it
    (the wave run `awaits_resume` and has not ended the unit run), it also has to land the tasks
    its unit's kept lane carries, which `kept` (`kept_lane_tasks`, read here by default) lists."""
    cache = _cache if _cache is not None else _RunCache(runs_dir)
    state = cache.state(journal)
    events = cache.events(journal)
    out = {entry.task for entry in state.left_out}
    tasks = [t for t in _unit_run_tasks(wave_events, journal, state, events=events) if t not in out]
    mates: list[str] = []
    if (
        state.status == "interrupted"  # a closed one lands nothing more
        and state.wave_run is not None
        and not any(isinstance(ev, UnitRunEndedEvent) and ev.run_id == journal.run_id for ev in wave_events)
        and awaits_resume(cache.state(EventJournal(runs_dir / state.wave_run)))
    ):
        lanes = kept() if kept is not None else kept_lane_tasks(runs_dir, _cache=cache)
        # what this wave's lane holds already is not the unit run's to land
        ended = {t for ev in wave_events if isinstance(ev, UnitRunEndedEvent) for t in ev.landed_tasks}
        mates = [t for t in lanes.get(state.only_task or "", []) if t not in out and t not in ended]
    return unit_finish(
        runs_dir,
        journal,
        tasks,
        landed=[t for t in _landed_passes(events) if t not in lost_passes(runs_dir, journal, _cache=cache)],
        unit_id=state.only_task or "",
        kept=mates,
        _cache=cache,
    )


def _unit_run_tasks(
    wave_events: list[JournalEvent],
    journal: EventJournal,
    unit: RunState,
    *,
    events: Sequence[JournalEvent] | None = None,
) -> list[str]:
    """The tasks of the unit run of `journal`, in state `unit`, of the wave of `wave_events`."""
    if unit.unit_tasks:
        return list(unit.unit_tasks)
    # a unit run of one task names it as its run's task, whatever its unit holds by now
    ev_list = events if events is not None else journal.read_events()
    first = next((ev for ev in ev_list if isinstance(ev, RunStartedEvent)), None)
    if first is not None and first.task is not None:
        return [first.task.id]
    # a journal without that: its pool names the task, when the unit has another id
    unit_id = unit.only_task or ""
    pools = dict.fromkeys(ev.node_id for ev in wave_events if isinstance(ev, PoolStartedEvent))
    named = [t for nid in pools for p in pool_passes(wave_events, nid) for t in p.unit_tasks.get(unit_id, [])]
    return list(dict.fromkeys(named)) or [unit_id]


def _landed_passes(events: Sequence[JournalEvent]) -> list[str]:
    """The tasks whose pass the run of `events` landed, also when it wrote no `run_completed`:
    every ended pass up to and including the last one that landed, since a landing carries the
    lane's earlier passes."""
    passes = [ev for ev in events if isinstance(ev, PassEndedEvent)]
    last = max((i for i, ev in enumerate(passes) if ev.landed), default=-1)
    if last < 0:
        return []
    return list(dict.fromkeys(ev.task_id for ev in passes[: last + 1]))


def landed_passes(journal: EventJournal) -> list[str]:
    """The tasks whose pass the run of `journal` landed, also when it wrote no `run_completed`."""
    return _landed_passes(journal.read_events())


def lost_passes(runs_dir: Path, journal: EventJournal, *, _cache: _RunCache | None = None) -> set[str]:
    """The tasks whose pass the unit run of `journal` ended ok and lost with its removed lane before
    it reached the wave lane, as `kept_lane_gone` of its wave run says. The unit run neither names
    them as landed nor completes them, also when a later pass lands: a landing carries only the
    passes the lane still holds."""
    state = _cache.state(journal) if _cache is not None else journal.reconstruct()
    if state.wave_run is None or not state.passed_tasks:
        return set()
    events = _cache.events(journal) if _cache is not None else journal.read_events()
    passed_at = _passed_at(events)
    lost: set[str] = set()
    for ev in _gone_since_start(runs_dir, journal, state, _cache=_cache):
        at = datetime.fromisoformat(ev.ts)
        gone = {*ev.tasks, *ev.done} - set(ev.on_wave_lane)
        carried = _landed_passes([e for e in events if datetime.fromisoformat(e.ts) < at])
        # a pass that ended after the event is on the lane cut since
        lost |= {t for t in gone if t in passed_at and passed_at[t] < at} - set(carried)
    return lost - {ev.task_id for ev in events if isinstance(ev, PassEndedEvent) and ev.landed}


def pass_under_way(journal: EventJournal) -> list[str]:
    """The tasks of the pass the unit run of `journal` is on, lead first, when its lane holds work of
    that pass that a resume does not make again: a step that writes the lane ended, so a resume
    replays it. Empty otherwise: a resume then runs all the pass did to the lane again, a node that
    had not ended from the new lane's state in a new session (`start_dropped`)."""
    events = journal.read_events()
    state = reconstruct_state(events)
    planning = {ev.node_id for ev in events if isinstance(ev, UnitPlannedEvent)}  # no task's work
    writes = {
        node_key(ev.node_id, ev.task_id)
        for ev in events
        if isinstance(ev, NodeStartedEvent) and ev.access not in (None, "read-only") and ev.node_id not in planning
    }
    for key, executions in build_replay_log(events).executions.items():
        for rec in executions:
            if (
                key in writes
                and rec.task_id is not None
                and rec.task_id not in state.passed_tasks
                and not rec.superseded
                and rec.terminal is not None
            ):
                return next((list(p) for p in state.packages or [] if rec.task_id in p), [rec.task_id])
    return []


def lost_under_way(runs_dir: Path, journal: EventJournal) -> list[str]:
    """The tasks of the pass under way whose work the unit run of `journal` lost with its removed
    lane, as `kept_lane_gone` of its wave run says; empty when it lost none."""
    state = journal.reconstruct()
    if state.wave_run is None:
        return []
    return list(dict.fromkeys(t for ev in _gone_since_start(runs_dir, journal, state) for t in ev.under_way))


def _gone_since_start(
    runs_dir: Path, journal: EventJournal, state: RunState, *, _cache: _RunCache | None = None
) -> list[KeptLaneGoneEvent]:
    """The `kept_lane_gone` events the wave run of the unit run of `journal`, in state `state`,
    journaled for its unit since that unit run started."""
    assert state.wave_run is not None
    events = _cache.events(journal) if _cache is not None else journal.read_events()
    started = datetime.fromisoformat(events[0].ts)
    wave = EventJournal(runs_dir / state.wave_run)
    return [
        ev
        for ev in (_cache.events(wave) if _cache is not None else wave.read_events())
        if isinstance(ev, KeptLaneGoneEvent) and ev.unit == state.only_task
        if datetime.fromisoformat(ev.ts) > started
    ]


def _passed_at(events: Sequence[JournalEvent]) -> dict[str, datetime]:
    """When each pass of the run of `events` ended ok: its first journaling, as a resumed run
    journals an ended pass again."""
    passed: dict[str, datetime] = {}
    for ev in events:
        if isinstance(ev, PassEndedEvent):
            passed.setdefault(ev.task_id, datetime.fromisoformat(ev.ts))
    return passed


def landed_on_wave_lane(
    runs_dir: Path, journal: EventJournal, *, _cache: _RunCache | None = None
) -> list[str]:
    """The tasks the landings of the unit run of `journal` brought to the wave lane, read from the
    journals, also when it wrote no `run_completed`: those whose pass it landed (`landed_passes`),
    then those of earlier unit runs its unit's kept lane carried along (`carried_to_wave_lane`)."""
    events = _cache.events(journal) if _cache is not None else journal.read_events()
    lost = lost_passes(runs_dir, journal, _cache=_cache)
    own = [t for t in _landed_passes(events) if t not in lost]
    if not own:
        return []
    return [*own, *carried_to_wave_lane(runs_dir, journal, _cache=_cache)]


def carried_to_wave_lane(
    runs_dir: Path, journal: EventJournal, *, _cache: _RunCache | None = None
) -> dict[str, MetCriteria]:
    """The tasks of earlier unit runs that the landings of the unit run of `journal` took along from
    its unit's kept lane, each with the agent criteria its latest pass had met. They are read as of
    each landing, so they stay when that lane is released or removed afterwards."""
    events = _cache.events(journal) if _cache is not None else journal.read_events()
    if not _landed_passes(events):
        return {}
    if _cache is not None:
        return _cache.carried().get(journal.run_id, {})
    carried: dict[str, dict[str, MetCriteria]] = {}
    _unit_lanes(runs_dir, carried=carried)
    return carried.get(journal.run_id, {})


class RunHold(NamedTuple):
    """Why an unfinished run is not continued: the run `run_id` completed its task after it started
    (`overtaken`), or `run_id` is the unfinished wave run it waits for. `note` says which run
    completed which task, for an overtaken run."""

    run_id: str
    overtaken: bool
    note: str = ""


def run_hold(runs_dir: Path, journal: EventJournal, *, resume: bool) -> RunHold | None:
    """Which unfinished run may be continued: why the run of `journal` may not, None when it may.

    A run that another one overtook (`overtaking_run`) is never continued. With `resume`, as for
    `dop resume`, which continues wave runs and runs outside a wave in one go, a run outside a wave
    also waits while an unfinished wave run of the same workflow file has a unit run that holds its
    task (`_held_by_unit_run`): that unit run may yet complete it. A unit run is overtaken once
    other runs completed all its unit had left to do (`unit_run_finish`), and never waits. Wave runs
    and runs of a single-file workflow are never held."""
    cache = _RunCache(runs_dir)
    events = cache.events(journal)
    state = cache.state(journal)
    task = state.only_task
    path = extends_run_file(events)
    if task is None or path is None:
        return None
    if state.wave_run is not None:
        own_wave_events = cache.events(EventJournal(runs_dir / state.wave_run))
        finish = unit_run_finish(runs_dir, journal, own_wave_events, _cache=cache)
        if not finish.overtaken:
            return None
        return RunHold(next(iter(finish.by.values())), overtaken=True, note=finished_note(finish.by))
    later = overtaking_run(runs_dir, journal, _cache=cache)
    if later is not None:
        return RunHold(later, overtaken=True, note=finished_note({task: later}))
    if not resume:
        return None
    # each reads many journals, so once per call and only when asked for
    kept = functools.cache(lambda: kept_lane_tasks(runs_dir, _cache=cache))

    @functools.cache
    def unfinished_wave(run_id: str) -> list[JournalEvent] | None:
        wave = EventJournal(runs_dir / run_id)
        wave_state = cache.state(wave)
        if wave_state.wave_units is None or not awaits_resume(wave_state):
            return None
        wave_ev = cache.events(wave)
        return wave_ev if extends_run_file(wave_ev) == path else None

    for other in reversed(cache.journals()):
        unit = cache.state(other)
        if unit.wave_run is None:
            continue
        wave_events = unfinished_wave(unit.wave_run)
        if wave_events is None or not _held_by_unit_run(task, wave_events, other, unit, kept, _cache=cache):
            continue
        # a unit run its wave does not continue holds only what it landed
        if (
            unit.status == "interrupted"
            and task not in landed_on_wave_lane(runs_dir, other, _cache=cache)
            and unit_run_finish(runs_dir, other, wave_events, kept=kept, _cache=cache).overtaken
        ):
            continue
        return RunHold(unit.wave_run, overtaken=False)
    return None


def _held_by_unit_run(
    task: str,
    wave_events: list[JournalEvent],
    journal: EventJournal,
    unit: RunState,
    kept: Callable[[], dict[str, list[str]]],
    *,
    _cache: _RunCache | None = None,
) -> bool:
    """Whether the unit run of `journal`, in state `unit`, of the wave of `wave_events` holds `task`.

    Open or completed, it holds the tasks of its unit without those its `split` left out, the ones
    its unit's kept lane carries, which `kept` (`kept_lane_tasks`) lists, and what its landings
    brought to the wave lane. Failed or parked
    (`task.park`), it holds what it landed; closed, what its landings brought to the wave lane."""
    unit_id = unit.only_task
    if unit_id is None:
        return False
    if unit.status == "closed":
        return task in landed_on_wave_lane(journal.run_dir.parent, journal, _cache=_cache)
    if unit.status in ("failed", "parked"):
        return task in unit.landed_tasks
    if unit.status not in ("interrupted", "completed"):
        return False
    if task in unit.passed_tasks or task in unit.landed_tasks:
        return True
    events = _cache.events(journal) if _cache is not None else None
    if task in _unit_run_tasks(wave_events, journal, unit, events=events) and task not in {
        entry.task for entry in unit.left_out
    }:
        return True
    return task in kept().get(unit_id, []) or task in landed_on_wave_lane(
        journal.run_dir.parent, journal, _cache=_cache
    )


def resumable_runs(
    runs_dir: Path,
    *,
    workflow: str,
    workflow_path: Path | None = None,
    resume: bool = False,
    in_wave: bool = False,
    tasks: Container[str | None] | None = None,
    waiting: bool = False,
) -> Iterator[tuple[EventJournal, RunState]]:
    """The interrupted runs of the workflow (`run_of_workflow`) that may be continued (`run_hold`),
    newest first, each with its state; with `tasks`, those of these tasks alone. With `resume`, as
    for `dop resume`, a run may have started under another name of its file. They are runs outside
    a wave, or with `in_wave`, for the preview of a workflow with a pool, wave runs and unit runs,
    which only their wave run continues. With `waiting`, a run that waits for a wave run counts
    too."""
    for journal in reversed(list_run_journals(runs_dir)):
        state = journal.reconstruct()
        if (
            state.status == "interrupted"
            and (state.wave_run is not None or state.wave_units is not None) == in_wave
            and (tasks is None or state.only_task in tasks)
            and run_of_workflow(journal, state, workflow=workflow, path=workflow_path, any_name=resume)
            and ((hold := run_hold(runs_dir, journal, resume=resume)) is None or (waiting and not hold.overtaken))
        ):
            yield journal, state


def find_resumable_run(
    runs_dir: Path,
    *,
    workflow: str,
    only_task: str | None,
    workflow_path: Path | None = None,
    resume: bool = False,
    in_wave: bool = False,
) -> EventJournal | None:
    """The newest run of `only_task` that may be continued (`resumable_runs`); with `in_wave` and no
    task, the wave run."""
    runs = resumable_runs(
        runs_dir,
        workflow=workflow,
        workflow_path=workflow_path,
        resume=resume,
        in_wave=in_wave,
        tasks=(only_task,),
    )
    return next((journal for journal, _ in runs), None)
