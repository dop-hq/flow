"""`LiveRun`: the state of one run that the flow walk hands from step to step; `WaveInfo` and
`UnitLink`: what ties a wave run and its unit runs together."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from dopflow.engine.locks import Hold
from dopflow.journal import (
    EventJournal,
    ExecutionRecord,
    LoopEndedEvent,
    MetCriteria,
    ReplayLog,
    RunBase,
    StickyRoute,
    SwitchTakenEvent,
    WhenEvaluatedEvent,
    when_key,
)
from dopflow.protocols import Task, Workspace
from dopflow.schema import SessionMode


def met_agent_criteria(task: Task, review_criteria: Any, *, package: bool = False) -> MetCriteria:
    """Agent AC and DoD numbers of `task` that `review.criteria` reported `met: true`.

    An item names its task (`task`), because `index` is unique only within one task. In a pass over
    one task an item without `task` is that task's; in a package of several tasks (`package`) only
    an item that names `task` counts for it, so one task's verdict never checks another's criterion."""
    checklists = {"ac": task.criteria, "dod": task.dod}
    agent = {kind: {i.number for i in items if i.verifier == "agent"} for kind, items in checklists.items()}
    met = [
        c
        for c in review_criteria or []
        if isinstance(c, dict)
        and c.get("met") is True
        and (c.get("task") == task.id if package else c.get("task") in (None, task.id))
    ]
    ac_met = [int(c["index"]) for c in met if c.get("kind") == "ac" and c.get("index") in agent["ac"]]
    dod_met = [int(c["index"]) for c in met if c.get("kind") == "dod" and c.get("index") in agent["dod"]]
    return MetCriteria(ac=ac_met, dod=dod_met)


def open_criteria(task: Task, met: MetCriteria | None) -> list[str]:
    """Criteria of `task` that remain open: neither checked on the board (`item.checked`) nor
    verified by an agent (`item.verifier == 'agent'` with `met: true` in `review.criteria`)."""
    met_by_kind = {"ac": set(met.ac) if met else set(), "dod": set(met.dod) if met else set()}
    return [
        f"{kind} #{item.number} {item.text}"
        for kind, items in (("ac", task.criteria), ("dod", task.dod))
        for item in items
        if not item.checked and not (item.verifier == "agent" and item.number in met_by_kind[kind])
    ]


@dataclass
class BoardReplay:
    """How to make up a board write an ended run owes without writing anything twice."""

    owed_from: str  # the `ts` of the `run_completed` that owes it
    applied: set[str]  # the writes its failed attempts made
    last_status: str | None  # the status dopflow last wrote for the task


@dataclass
class WaveInfo:
    """A wave run as its steps and its unit runs see it: `wave.id` (the wave run's id) and
    `wave.units` (its units as the intake admitted them when it started)."""

    id: str
    units: list[str]
    unit_tasks: dict[str, list[str]] = field(default_factory=dict)
    """The task IDs of each unit that holds several tasks, in the order of the unit's passes; a unit
    that is missing here is its own one task."""
    land_branch: str = ""
    """The rendered `scheduler.land_branch` for this wave, or empty when the workflow sets none."""
    landed: list[str] = field(default_factory=list)
    """The units that landed on the wave lane so far, over every pool."""
    landed_tasks: list[str] = field(default_factory=list)
    """The tasks whose change reached the wave lane so far: every task of a landed unit, and with
    `land_per: task` each task that landed before its unit stopped."""
    met_criteria: dict[str, MetCriteria] = field(default_factory=dict)
    """Per task, the agent criteria numbers reported `met: true` in its unit pass."""

    def tasks_of(self, unit_id: str) -> list[str]:
        """The task IDs of the unit `unit_id`."""
        return list(self.unit_tasks.get(unit_id, [unit_id]))

    def task_ids(self) -> list[str]:
        """Every task of the wave's units, in unit order."""
        return [t for unit in self.units for t in self.tasks_of(unit)]

    def context(self) -> dict[str, Any]:
        """The `wave` section of the template context."""
        ctx: dict[str, Any] = {"id": self.id, "units": list(self.units)}
        if self.land_branch:
            ctx["land_branch"] = self.land_branch
        return ctx


@dataclass
class UnitLink:
    """What a wave run's pool hands the unit run it starts: the wave, the flow the unit runs before
    the land flow, the wave lane its lane is cut from and lands on, and the outputs of the wave
    steps that ended before the pool. `tasks` are the unit's task IDs in pass order, and `land_per`
    says whether the land flow runs once after the last pass (`unit`) or after each (`task`)."""

    wave: WaveInfo
    flow: str
    wave_ws: Workspace
    outputs: dict[str, Any]
    tasks: list[str] | None = None
    task_flows: dict[str, str] = field(default_factory=dict)
    """The flow each task's pass walks before landing, where it differs from `flow` (an experiment's arm)."""
    land_per: str = "unit"
    """`unit` lands once after the last pass, `task` after each pass; a pass runs one package."""
    split: str | None = None
    """The module that splits the unit's tasks into packages before the first pass; None makes each task a package."""

    def flow_of(self, task_id: str) -> str:
        """The flow the pass of `task_id` walks before landing."""
        return self.task_flows.get(task_id, self.flow)
    on_start: Callable[[str, str], None] | None = None
    """Called with the unit run's id and lane once its journal exists."""


@dataclass
class LiveRun:
    """The task, its lane, its journal and what the walk builds up while it runs.

    `StepEngine.run` builds one per run; the entry flow, the land flow, their subflows, pools, edges
    and nodes all read and update the same object. It is the seam an execution backend sits behind."""

    task: Task
    """The task of the pass; in a package of several tasks, its lead: the first task, whose ID the
    pass's per-package keys (sessions, edge rounds, history) are held under."""
    ws: Workspace
    journal: EventJournal
    replay: ReplayLog
    """The journaled attempts and edges a resume replays."""
    fresh: bool
    """True for a run that starts, False for one that resumes."""
    cursors: dict[str, int] = field(default_factory=dict)
    """Per node key, which journaled execution the walk is at."""
    taken_parks: set[int] = field(default_factory=set)
    """The parks (indexes in `replay.parks`) whose superseded executions the walk has taken up."""
    switch_cursors: dict[str, int] = field(default_factory=dict)
    """Per switch node key, which journaled `switch_taken` event the walk is at."""
    when_cursors: dict[str, int] = field(default_factory=dict)
    """Per `when_key`, which journaled `when_evaluated` event the walk is at."""
    unpassed: set[str] = field(default_factory=set)
    """Node keys of the module steps whose latest attempt failed. Such a step runs when the walk comes
    to it again, whatever its `when:` says."""
    outputs: dict[str, Any] = field(default_factory=dict)
    land_hold: Hold | None = None
    """The run's turn to land while its land flow runs, which names the node it is at to the runs that wait."""
    edge_sessions: dict[str, SessionMode] = field(default_factory=dict)
    """Per node key, the `session` of the `goto` edge that sent the walk back to it; it wins over the
    module's `session` for the node's next attempt."""
    edge_counts: dict[str, int] = field(default_factory=dict)
    """Cumulative edges taken per `<node key>:<edge kind>`. Counts start from the task's carried
    rounds (seeded on fresh and resumed passes alike), and a resume re-takes the journaled edges on
    top of them so `max` holds across resumes and across runs."""
    walk_ends: dict[str, LoopEndedEvent] = field(default_factory=dict)
    """Per node key, the loop end of the findings attempt the walk passed last, until it is settled
    against the journal; none for an attempt whose findings sent the task back."""
    live_sessions: dict[str, str] = field(default_factory=dict)
    """Per node key, the latest session on the node's route, bound since the node's last start of a new
    session."""
    live_routes: dict[str, StickyRoute] = field(default_factory=dict)
    route_history: list[tuple[str, str | None]] = field(default_factory=list)
    """`(kind, account)` of each agent node that ran or replayed in this run, in execution order."""
    wave: WaveInfo | None = None
    """The wave of a wave run or a unit run; None in scheduler mode."""
    landing_base: RunBase | None = None
    """The base of a run that lands into the base checkout itself; None for a run that lands on a
    branch of dopflow's own (a wave lane, an integration branch)."""
    landing: bool = False
    """True while the walk is in the `scheduler.land` flow."""
    package: list[Task] = field(default_factory=list)
    """Every task of the pass's package, lead first; empty outside a unit run's pass."""
    parallel: str | None = None
    """The id of the `parallel` step this view of the run belongs to (`member_view`)."""
    pool_passes: dict[str, int] = field(default_factory=dict)
    """Per pool step (`<flow>/<step id>`), how many times the walk has run it: the wave journal's
    pass of that number, when it has one, is what a resume continues."""

    def bind_route(self, nkey: str, route: StickyRoute) -> None:
        """Take `route` as the one node `nkey` runs on. A session belongs to its harness and account,
        so a change of either drops the node's session."""
        old = self.live_routes.get(nkey)
        if old is not None and (old.harness, old.account) != (route.harness, route.account):
            self.live_sessions.pop(nkey, None)
        self.live_routes[nkey] = route

    def record_account(self, kind: str, account: str | None) -> None:
        """Record that an agent node of route `kind` ran on `account` (or None without an account)."""
        self.route_history.append((kind, account))

    def after_account(self, kind: str, *, default: str | None = None) -> str | None:
        """The account of the most recent agent node of a different route kind in this pass, or
        `default` when no agent node of another kind has run yet."""
        for prev_kind, account in reversed(self.route_history):
            if prev_kind != kind:
                return account
        return default

    def next_execution(
        self, nkey: str, passed: Callable[[str, int, ExecutionRecord], None] | None = None
    ) -> tuple[int, ExecutionRecord | None]:
        """Advance the walk to the next execution of node `nkey`: its attempt number, and its
        journaled record when the journal holds one. Superseded and retried executions are passed
        by; their attempt numbers stay taken and their edge rounds stay spent.

        The first time a superseded execution is passed, `passed` is called with the node key, attempt
        number and record of every execution its park superseded, of this and other nodes, in start
        order: their routes and sessions stay their nodes'."""
        history = self.replay.executions.get(nkey, [])
        pos = self.cursors.get(nkey, 0)
        while pos < len(history) and (history[pos].superseded or history[pos].retried):
            for key, count in history[pos].spent_rounds.items():
                self.edge_counts[key] = max(self.edge_counts.get(key, 0), count)
            park = history[pos].park
            if passed is not None and park is not None and park not in self.taken_parks:
                self.taken_parks.add(park)
                for key, attempt in self.replay.parks[park]:
                    passed(key, attempt, self.replay.executions[key][attempt - 1])
            pos += 1
        self.cursors[nkey] = pos + 1
        return pos + 1, history[pos] if pos < len(history) else None

    def pending_execution(self, nkey: str) -> ExecutionRecord | None:
        """The journaled execution `next_execution` would hand out, without advancing to it."""
        history = self.replay.executions.get(nkey, [])
        pos = self.cursors.get(nkey, 0)
        while pos < len(history) and (history[pos].superseded or history[pos].retried):
            pos += 1
        return history[pos] if pos < len(history) else None

    def holds_switch(self, nkey: str) -> bool:
        """Whether the journal holds the `switch_taken` the walk would read next."""
        return self.switch_cursors.get(nkey, 0) < len(self.replay.switches.get(nkey, []))

    def next_when(self, nid: str, edge: str | None) -> WhenEvaluatedEvent | None:
        """Advance the walk to the next journaled decision of this `when:` of node `nid`, or None."""
        key = when_key(nid, self.task.id, edge)
        history = self.replay.whens.get(key, [])
        pos = self.when_cursors.get(key, 0)
        self.when_cursors[key] = pos + 1
        return history[pos] if pos < len(history) else None

    def next_switch(self, nkey: str) -> SwitchTakenEvent | None:
        """Advance the walk to the next journaled `switch_taken` of `nkey`, or None."""
        history = self.replay.switches.get(nkey, [])
        pos = self.switch_cursors.get(nkey, 0)
        self.switch_cursors[nkey] = pos + 1
        return history[pos] if pos < len(history) else None

    @property
    def members(self) -> list[Task]:
        """The tasks of this pass: its package, or its one task."""
        return self.package or [self.task]

    @property
    def is_wave_run(self) -> bool:
        """Whether this is a wave run, whose `task` stands for the wave and is no board task."""
        return self.wave is not None and self.wave.id == self.journal.run_id

    def member_view(self, step_id: str) -> LiveRun:
        """The run as a member of the `parallel` step `step_id` sees it: outputs and account history of
        its own, as they are now; every other field is shared."""
        return dataclasses.replace(
            self, parallel=step_id, outputs=dict(self.outputs), route_history=list(self.route_history)
        )

    def with_workspace(self, ws: Workspace) -> LiveRun:
        """The same run in another workspace (a disposable checkout); every other field is shared."""
        return dataclasses.replace(self, ws=ws)
