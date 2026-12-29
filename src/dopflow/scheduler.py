"""Scheduler for `dop run` without `--only` on a workflow without a pool: works through the board
in parallel lanes. A workflow whose entry flow reaches a pool runs as one wave run instead
(`dopflow.engine.wave`).

One unit per lane, one run per unit. The scheduler first continues interrupted runs of this
workflow, then picks tasks the intake admits and the start rule lets start, forms units, and runs
each unit's `StepEngine.run` concurrently, at most `lanes()` at once. Every lane shares the
engine's one `PolicyRouter`, so quotas are counted once per process; account concurrency counts
over every `dop` process of the machine (`dopflow.slots`).

A unit lands as part of its run: `StepEngine.run` runs the `scheduler.land` flow after the entry
flow, and a node with `lock: <name>` holds that lock across all lanes. The scheduler stops when the
intake admits nothing more and no unit runs, when an operator stops it softly (`dop stop`, see
`dopflow.stops`) and its running units ended, when every account stays out of quota longer than
`policy.wait_for_reset_up_to_min`, or when it is cancelled (SIGINT, SIGTERM): running sessions then
end interrupted and the next `dop run` or `dop resume` continues them. A unit whose node parks its
task (`task.park`) stops nothing: its run is over, and the scheduler goes on with the others. A unit
whose run parks on quota stops only itself: the scheduler goes on while an account is not blocked,
and its stop reason names every parked run with its account and when it frees up.

A unit the author moves (`dop move`, see `dopflow.moves`) waits for no running unit's paths and
starts on the next free lane once its dependencies are met.

While it runs, the scheduler keeps `<runs-dir>/scheduler.json` current; `dop status` reads it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from dopflow import status_view as _status_view
from dopflow.actor import ActorMissing
from dopflow.engine import SleepFn, StepEngine
from dopflow.engine.context import parse_requires
from dopflow.journal import (
    STATE_FILE,
    BoardTransitionEvent,
    EventJournal,
    JournalEvent,
    LockAcquiredEvent,
    LockWaitingEvent,
    RunStartedEvent,
    RunState,
    current_node,
    current_record,
    find_latest_run,
    find_resumable_run,
    members_now,
    read_state,
    resumable_runs,
    scheduler_alive,
    utc_now_iso,
    waiting_reason,
)
from dopflow.moves import moves_stamp, open_moves, spend_move, stale_moves
from dopflow.ownership import OwnedElsewhere, run_owned, runs_dir_lock
from dopflow.processes import process_identity
from dopflow.protocols import RouteRequest, Task, TaskPark, TaskProvider
from dopflow.routing import PolicyRouter, accounts_cap
from dopflow.rules import select_tasks, start_order
from dopflow.schema import WorkflowSpec
from dopflow.stops import stop_requested
from dopflow.wave_view import build_wave_view, running_or_latest_wave

MOVE_POLL_S = 2.0
"""Seconds between two looks at the moves journal while every unit that may start runs."""


class SchedulerRefused(RuntimeError):
    """The scheduler cannot start (an unsupported units config, another scheduler running)."""


class UnitResult(BaseModel):
    unit_id: str
    run_id: str | None = None
    ok: bool
    resumed: bool = False
    parked: bool = False  # the run ended interrupted on an account limit
    parked_account: str | None = None  # the account the parked run waits for
    parked_until: int | None = None  # when that account frees up, epoch seconds
    task_park: TaskPark | None = None  # a node delivered `task.park`: the task waits for a person
    error: str | None = None
    board_error: str | None = None  # board writes of the run that failed, apart from how it ended

    @property
    def status(self) -> str:
        """`ok`, `parked` (the task parked), `interrupted` (the run parked on quota) or `failed`."""
        if self.ok:
            return "ok"
        if self.task_park is not None:
            return "parked"
        return "interrupted" if self.parked else "failed"


class SchedulerOutcome(BaseModel):
    units: list[UnitResult] = Field(default_factory=list)
    stop_reason: str

    @property
    def ok(self) -> bool:
        """No unit failed: every unit ended ok, or parked its task with the board written."""
        return all(u.ok or (u.task_park is not None and u.error is None) for u in self.units)


def lane_of(unit_id: str) -> str:
    return f"lane-{unit_id}"


def lane_count(
    workflow: WorkflowSpec,
    router: PolicyRouter | None,
    harness_override: str | None = None,
    concurrency: int | None = None,
) -> tuple[int, str]:
    """Units `dop run` without `--only` runs at once in scheduler mode, and its source:
    `--concurrency`, else `scheduler.concurrency`, else 1, capped by the matching accounts'
    combined `max_concurrent`."""
    if concurrency is not None:
        if concurrency < 1:
            raise ValueError(f"concurrency must be at least 1, got {concurrency}")
        n, source = concurrency, "--concurrency"
    else:
        n, source = workflow.lane_count()
    cap = accounts_cap(router, harness_override)
    if cap is not None and cap < n:
        who = f"the {harness_override} accounts'" if harness_override else "the accounts'"
        return max(1, cap), f"{source} {n}, capped by {who} combined max_concurrent {cap}"
    return n, source


def units_refusal(workflow: WorkflowSpec) -> str | None:
    """Why scheduler mode cannot run the units of `workflow`, a workflow without a pool; None when
    it can. A lane of the scheduler runs one task, so `units.by` must be `task`."""
    if workflow.units.by == "task":
        return None
    return (
        f"units.by: {workflow.units.by} groups several tasks into one unit, which scheduler mode "
        "(a workflow without a pool) cannot run: it runs one task per lane (units.by: task)"
    )


class Scheduler:
    """Runs one `StepEngine.run` per unit in its own lane, concurrently."""

    def __init__(
        self,
        engine: StepEngine,
        *,
        tasks: TaskProvider,
        pick_new: bool = True,
        concurrency: int | None = None,
        sleep_fn: SleepFn | None = None,
        move_poll_s: float = MOVE_POLL_S,
    ) -> None:
        self.engine = engine
        self.workflow = engine.workflow
        self.rules = engine.rules
        self.tasks = tasks
        self.router = engine.router
        self.pick_new = pick_new
        if concurrency is not None and concurrency < 1:
            raise ValueError(f"concurrency must be at least 1, got {concurrency}")
        self.concurrency = concurrency
        self.sleep_fn: SleepFn = sleep_fn or asyncio.sleep
        self.move_poll_s = move_poll_s
        self.state_path = engine.runs_dir / STATE_FILE

        self._outer_listener: Callable[[JournalEvent], None] | None = engine.on_journal_event
        engine.on_journal_event = self._on_event

        self._started_at = utc_now_iso()
        self._resumable: list[str] = []
        self._attempted: set[str] = set()
        self._running: dict[str, dict[str, Any]] = {}
        self._units: dict[str, dict[str, Any]] = {}
        self._waiting: list[tuple[Task, str]] = []
        self._moved: set[str] = set()
        # the status each failed board write of this scheduler's runs would have set, by task
        self._board_pending: dict[str, str] = {}
        self._results: list[UnitResult] = []
        self._stop_reason: str | None = None
        self._parked: list[UnitResult] = []
        self._changed = asyncio.Event()
        self._state_lock = threading.Lock()

    # -------------------------------------------------------------- limits

    def lanes(self) -> int:
        """Units run at once; see `lane_count`."""
        return lane_count(self.workflow, self.router, self.engine.harness_override, concurrency=self.concurrency)[0]

    # -------------------------------------------------------------- main loop

    async def run(self) -> SchedulerOutcome:
        """Work through the units until none may start, as the one scheduler of the runs directory.

        Raises `SchedulerRefused` when it cannot start."""
        with contextlib.ExitStack() as owned:
            try:
                owned.enter_context(runs_dir_lock(self.engine.runs_dir))
            except OwnedElsewhere as exc:
                raise SchedulerRefused(str(exc)) from exc
            return await self._run()

    async def _run(self) -> SchedulerOutcome:
        refusal = units_refusal(self.workflow)
        if refusal is not None:
            raise SchedulerRefused(refusal)
        if self.router is None:
            try:
                self.engine.default_harness()
            except ValueError as exc:
                raise SchedulerRefused(str(exc)) from exc
        try:
            self.engine.actor()  # one refusal, not one failed unit per task on the board
        except ActorMissing as exc:
            raise SchedulerRefused(str(exc)) from exc
        self._claim_state()
        if self.engine.reconcile_board():
            self.engine._commit_board("dopflow run: board reconciled with the journals")
        self._resumable = self._interrupted_units()
        sem = asyncio.Semaphore(self.lanes())
        try:
            async with asyncio.TaskGroup() as tg:
                while True:
                    await sem.acquire()
                    self._changed.clear()
                    unit_id = await self._next_unit()
                    if unit_id is None:
                        sem.release()
                        if not self._running:
                            if self._stop_reason is None and self._stopping():
                                self._stop_reason = "stopped by dop stop; waiting tasks keep their board status"
                            break
                        self._write_state()
                        await self._wait_for_change()
                        continue
                    self._attempted.add(unit_id)
                    self._running[unit_id] = {"since": utc_now_iso()}
                    self._units[unit_id] = {
                        **self._units.get(unit_id, {}),
                        "status": "running",
                        "lane": lane_of(unit_id),
                    }
                    tg.create_task(self._lane(unit_id, sem))
                    self._refresh_waiting()
                    self._write_state()
        except asyncio.CancelledError:
            self._stop_reason = "cancelled; running sessions are interrupted, dop run or dop resume continues them"
            raise
        finally:
            if self._stop_reason is None:
                self._stop_reason = "the intake admits no further task" if self.pick_new else "no interrupted run left"
            self._stop_reason += _parked_suffix(self._parked)
            self._write_state(stopped=True)
        return SchedulerOutcome(units=self._results, stop_reason=self._stop_reason)

    def _stopping(self) -> bool:
        """Whether an operator asked this scheduler to start no further unit (`dop stop`)."""
        return stop_requested(self.engine.runs_dir, pid=os.getpid(), started_at=self._started_at)

    async def _wait_for_change(self) -> None:
        """Waits until a lane frees up, the board changes, `dop move` moves a unit or `dop stop`
        requests or undoes a soft stop."""
        stamp = moves_stamp(self.engine.runs_dir)
        stopping = self._stopping()
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), self.move_poll_s)
                return
            if moves_stamp(self.engine.runs_dir) != stamp or self._stopping() != stopping:
                return

    def _interrupted_units(self) -> list[str]:
        """Units with a run of this workflow to continue (`resumable_runs`), oldest run first."""
        runs = resumable_runs(
            self.engine.runs_dir,
            workflow=self.workflow.name,
            workflow_path=self.engine.workflow_path,
            resume=not self.pick_new,
        )
        return list(dict.fromkeys(state.only_task for _, state in reversed(list(runs)) if state.only_task))

    def _still_resumable(self, unit_id: str) -> bool:
        found = find_resumable_run(
            self.engine.runs_dir,
            workflow=self.workflow.name,
            only_task=unit_id,
            workflow_path=self.engine.workflow_path,
            resume=not self.pick_new,
        )
        return found is not None

    async def _next_unit(self) -> str | None:
        """The next unit to start (an interrupted one first), or None when none may start now."""
        if self._stop_reason is not None:
            return None
        if self._stopping() or not await self._quota_allows_start():
            return None
        while self._resumable:
            unit_id = self._resumable.pop(0)
            if unit_id not in self._attempted and unit_id not in self._running and self._still_resumable(unit_id):
                return unit_id
        starting = self._refresh_waiting()
        if not starting:
            return None
        first = starting[0]
        self._units.setdefault(first.id, {})["title"] = first.title
        return first.id

    def _refresh_waiting(self) -> list[Task]:
        """Reads the board and sets the waiting list by `start_order`, as `dop plan` does: every
        admitted task that has not started and is not about to, each with its reason. Returns the
        tasks the free lanes start, in start order."""
        if not self.pick_new:
            self._waiting = []
            return []
        board = [
            t.model_copy(update={"status": self._board_pending[t.id]}) if t.id in self._board_pending else t
            for t in self.tasks.list_tasks()
        ]
        admitted, _ = select_tasks(board, self.rules)
        admitted = [t for t in admitted if t.id not in self._attempted]
        # running: this scheduler's lanes and every task the board shows in progress (as `dop plan`)
        running = [t for t in board if t.id in self._running or t.status == "in_progress"]
        self._moved = self._live_moves(board)
        starting, self._waiting = start_order(
            admitted,
            board,
            running,
            self.rules,
            self.lanes(),
            taken=len(self._running),
            moved=self._moved,
            provider=self.tasks,
        )
        return starting

    def _live_moves(self, board: list[Task]) -> set[str]:
        """Tasks with an open move; a move whose task left the status it was moved in is spent."""
        runs_dir = self.engine.runs_dir
        moves = open_moves(runs_dir)
        for tid, reason in stale_moves(moves, board).items():
            if tid not in self._running:  # a started unit's run spends its move itself
                spend_move(runs_dir, tid, reason=reason)
            moves.pop(tid)
        return set(moves)

    def _usable_accounts(self) -> set[str]:
        """The accounts this workflow's agent nodes can run on: for each agent module's `requires`
        (at the tier of each board task, or none) the route's accounts, which are every account
        when no route matches, and the accounts of the experiment arms that apply to it."""
        assert self.router is not None
        router = self.router
        try:
            tiers: set[str | None] = {None, *(t.tier for t in self.tasks.list_tasks())}
        except Exception:  # noqa: BLE001 - a board that cannot be read leaves the tier open
            tiers = {None}
        usable: set[str] = set()
        for module in self.workflow.modules.values():
            if module.type != "agent":
                continue
            for tier in tiers:
                try:
                    kind, req_tier = parse_requires(module.requires, {}, default_tier=tier)
                except Exception:  # noqa: BLE001 - a templated `requires:` is read as a task
                    kind, req_tier = "task", tier
                req = RouteRequest(kind=kind, tier=req_tier)
                usable.update(router.all_candidates_for(req))
                keys = {req.kind, f"{req.kind}:{req.tier}" if req.tier else req.kind}
                for exp in router.spec.experiments.values():
                    if exp.enabled and exp.applies_to in keys:
                        usable.update(arm.account for arm in exp.arms.values() if arm.account)
        return usable

    async def _quota_allows_start(self) -> bool:
        """False (and the stop reason set) when every account stays out of quota longer than
        `policy.wait_for_reset_up_to_min`; waits for a reset that comes sooner."""
        if self.router is None:
            return True
        override = self.engine.harness_override
        max_wait_s = self.router.spec.policy.wait_for_reset_up_to_min * 60
        last_wait: int | None = None
        routed = self._usable_accounts()
        while True:
            accounts = [
                p
                for p in self.router.account_statuses()
                if (p.harness == override if override else self.router.routes_automatically(self.router.spec.accounts[p.name]))
                and (override or p.name in routed)
            ]
            if not accounts or not all(p.blocked for p in accounts):
                return True
            wait_s = min(p.wait_seconds or 0 for p in accounts)
            if wait_s > max_wait_s or wait_s == last_wait:
                self._stop_reason = (
                    f"every account is out of quota; the next reset is in {wait_s}s, "
                    f"beyond policy.wait_for_reset_up_to_min ({max_wait_s // 60} min)"
                )
                return False
            last_wait = wait_s
            self._write_state()
            if not await self._sleep_unless_stopped(float(wait_s)):
                return False

    async def _sleep_unless_stopped(self, seconds: float) -> bool:
        """Sleep `seconds`; False as soon as an operator stops the scheduler."""
        sleep = asyncio.ensure_future(self.sleep_fn(seconds))
        try:
            while not sleep.done():
                if self._stopping():
                    return False
                await asyncio.wait({sleep}, timeout=self.move_poll_s)
            await sleep
            return True
        finally:
            sleep.cancel()

    async def _lane(self, unit_id: str, sem: asyncio.Semaphore) -> None:
        result: UnitResult | None = None
        try:
            try:
                outcome = await self.engine.run(only_task=unit_id, resume=not self.pick_new)
            except OwnedElsewhere as exc:  # another process runs this unit
                result = UnitResult(unit_id=unit_id, ok=False, error=str(exc))
            except Exception as exc:  # noqa: BLE001 - one failing unit must not stop the others
                result = UnitResult(unit_id=unit_id, ok=False, error=f"{type(exc).__name__}: {exc}")
            else:
                result = UnitResult(
                    unit_id=unit_id,
                    run_id=outcome.run_id,
                    ok=outcome.ok,
                    resumed=outcome.resumed,
                    parked=outcome.parked,
                    parked_account=outcome.parked_account,
                    parked_until=outcome.parked_until,
                    task_park=outcome.task_park,
                    error=outcome.error,
                    board_error=outcome.board_error,
                )
                self._board_pending.update(outcome.board_pending)
            self._results.append(result)
            if result.parked:  # stops this run only; the other lanes go on
                self._parked.append(result)
            self._units[unit_id].update(status=result.status, error=result.error)
            if result.parked:
                if result.parked_account is not None or result.parked_until is not None:
                    self._units[unit_id].update(
                        parked_account=result.parked_account,
                        parked_until=result.parked_until,
                    )
                if result.error:
                    self._units[unit_id]["parked_reason"] = result.error
        finally:
            if result is None:  # cancelled: the run stays interrupted in its journal
                self._units[unit_id]["status"] = "interrupted"
            self._running.pop(unit_id, None)
            sem.release()
            self._changed.set()
            self._write_state()

    # -------------------------------------------------------------- state file

    def _on_event(self, ev: JournalEvent) -> None:
        if isinstance(ev, RunStartedEvent) and ev.only_task in self._units:
            self._units[ev.only_task]["run_id"] = ev.run_id
        if isinstance(ev, BoardTransitionEvent) and ev.ok:
            # the board changed: a started task now runs, a finished one may free its dependants;
            # a board read that fails here keeps the last list and leaves the unit's run alone
            with contextlib.suppress(Exception):
                self._refresh_waiting()
        if self._outer_listener is not None:
            self._outer_listener(ev)
        # a wait is journaled again whenever another process's holders change: no quota probe there,
        # which would block the event loop
        self._write_state(probe=not isinstance(ev, LockWaitingEvent | LockAcquiredEvent))

    def _claim_state(self) -> None:
        other = read_state(self.engine.runs_dir)
        if other is not None and other.get("pid") != os.getpid() and scheduler_alive(other):
            raise SchedulerRefused(f"another scheduler (pid {other.get('pid')}) is running on {self.engine.runs_dir}")
        self._write_state()

    def _write_state(self, *, stopped: bool = False, probe: bool = True) -> None:
        router = self.router
        accounts = [p.model_dump() for p in router.account_statuses(probe=probe)] if router is not None else []
        payload = {
            "pid": os.getpid(),
            "process": process_identity(os.getpid()),
            "workflow": self.workflow.name,
            "started_at": self._started_at,
            "updated_at": utc_now_iso(),
            "stopped_at": utc_now_iso() if stopped else None,
            "stop_reason": self._stop_reason if stopped else None,
            "soft_stop": True,
            "stopping": not stopped and self._stopping(),
            "lanes": self.lanes(),
            "land": self.workflow.scheduler.land if self.engine.land else None,
            "units": self._units,
            "waiting": [
                {
                    "id": t.id,
                    "title": t.title,
                    "reason": r,
                    **({"moved": True} if t.id in self._moved else {}),
                }
                for t, r in self._waiting
            ],
            "accounts": accounts,
        }
        with self._state_lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.state_path)


def _is_quota_park(result: UnitResult) -> bool:
    return result.parked_account is not None or result.parked_until is not None


def _parked_suffix(parked: list[UnitResult]) -> str:
    """The stop reason's tail naming every parked run with its account/reset or parked reason."""
    if not parked:
        return ""
    quota = [r for r in parked if _is_quota_park(r)]
    other = [r for r in parked if not _is_quota_park(r)]
    parts: list[str] = []
    if quota:
        parts.append(f"parked on quota: {'; '.join(_parked_text(r) for r in quota)}")
    if other:
        parts.append(f"parked: {'; '.join(_parked_text(r) for r in other)}")
    return f"; {'; '.join(parts)}; dop run or dop resume continues them"


def _parked_text(result: UnitResult) -> str:
    if _is_quota_park(result):
        account = f"account {result.parked_account}" if result.parked_account else "its account"
        return f"run {result.run_id} of {result.unit_id} ({account} frees up at {_free_at(result.parked_until)})"
    return f"run {result.run_id} of {result.unit_id} ({result.error or 'parked'})"


def _free_at(until: float | None) -> str:
    if until is None:
        return "an unknown time"
    return datetime.fromtimestamp(until, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ read side (`dop status`)
StatusOptions = _status_view.StatusOptions
render_status = _status_view.render_status
render_wave = _status_view.render_wave
unfinished_runs_table = _status_view.unfinished_runs_table


def _unit_json(runs_dir: Path, unit_id: str, info: dict[str, Any]) -> dict[str, Any]:
    run_id = info.get("run_id")
    node = None
    route = _route_json(None)
    waits: dict[str, Any] = {}
    if run_id and (runs_dir / str(run_id) / "events.jsonl").is_file():
        state = EventJournal(runs_dir / str(run_id)).reconstruct()
        node = current_node(state)
        route = _route_json(state)
        waits = _wait_json(runs_dir, str(run_id), state)
    return {
        "id": unit_id,
        "title": info.get("title"),
        "status": info.get("status"),
        "lane": info.get("lane") or lane_of(unit_id),
        "run_id": run_id,
        "current_node": node,
        **route,
        "error": info.get("error"),
        **waits,
    }


def _route_json(state: RunState | None) -> dict[str, Any]:
    """The `account`, `harness`, `model` and `effort` keys of a unit: those of the attempt at its
    current node, `model` as the runner reported it (else the requested one)."""
    rec = current_record(state) if state is not None else None
    return {
        "account": rec.account if rec else None,
        "harness": rec.harness if rec else None,
        "model": (rec.actual_model or rec.model) if rec else None,
        "effort": rec.effort if rec else None,
    }


def _wait_json(runs_dir: Path, run_id: str, state: RunState) -> dict[str, Any]:
    """The `lock_wait` and `quota_wait` keys of a unit whose run waits for a lock or for the quota of
    an account, or in their place the `members` key while it is at a `parallel` step; no key
    otherwise."""
    members = members_now(state)
    if members and run_owned(runs_dir, run_id):
        return {"members": [m.model_dump() for m in members]}
    lock = _status_view.live_lock_wait(runs_dir, run_id, state)
    quota = _status_view.live_quota_wait(runs_dir, run_id, state)
    return {
        **({} if lock is None else {"lock_wait": lock.model_dump()}),
        **({} if quota is None else {"quota_wait": quota.model_dump()}),
    }


def status_json(runs_dir: Path) -> dict[str, Any]:
    """`dop status --json`: the live scheduler, else the latest run in the same shape, else the
    empty shape; `live` tells which. Reads the files under `runs_dir` and of the machine's slots
    directory (`dopflow.slots`); writes nothing.

    Keys: workflow, live, started_at, updated_at, stopped_at, stop_reason, units (id, title,
    status, lane, run_id, current_node, account, harness, model, effort, error, `lock_wait` while its run waits for a lock and
    `quota_wait` (node_id, reason, since, until) while it waits for an account's quota, or `members` (node_id,
    status, waiting and the runner of each) while it runs a parallel step), waiting (id, title, reason) and accounts (`active`
    of a `shared` one counts every dop process of the machine); `slots` while any run on the machine holds
    one (kind, name, in_use, holders); for a
    running or the latest wave also `wave`: run_id, workflow, status, live, step and pools (node_id,
    units with id, title, tasks, order, run_id, status, lane and error, and the waiting unit ids in
    start order). `status_rows.status_document` adds `rows` and `summary` to it.
    """
    sched = read_state(runs_dir)
    wave_journal, wave_live = running_or_latest_wave(runs_dir)
    wave: dict[str, Any] = {}
    if wave_journal is not None:
        wave["wave"] = build_wave_view(runs_dir, wave_journal, live=wave_live)
    if used := _status_view.slots_in_use():
        wave["slots"] = [
            {
                "kind": use.kind,
                "name": use.name,
                "in_use": use.in_use,
                "holders": [holder.model_dump() for holder in use.holders],
            }
            for use in used
        ]
    if sched is not None and scheduler_alive(sched):
        units = sched.get("units")
        if not isinstance(units, dict):
            units = {}
        in_pool = [u for p in wave.get("wave", {}).get("pools", []) for u in p["units"]]
        titles = {u["id"]: u["title"] for u in in_pool}
        waiting = [
            {"id": w.get("id"), "title": w.get("title"), "reason": w.get("reason")}
            for w in sched.get("waiting") or []
            if isinstance(w, dict)
        ]
        # a wave's scheduler names no waiting task: the units its pools have not started wait
        waiting += [
            {"id": u, "title": titles.get(u), "reason": f"waits for a lane, number {n} in the start order"}
            for p in wave.get("wave", {}).get("pools", [])
            for n, u in enumerate(p["waiting"], 1)
        ]
        return {
            "workflow": sched.get("workflow"),
            "live": True,
            "started_at": sched.get("started_at"),
            "updated_at": sched.get("updated_at"),
            "stopped_at": None,
            "stop_reason": None,
            "units": [
                _unit_json(runs_dir, u, {"title": titles.get(u), **info})
                for u, info in units.items()
                if isinstance(info, dict)
            ],
            "waiting": waiting,
            "accounts": _status_view.live_accounts(list(sched.get("accounts") or [])),
            **wave,
        }
    empty: dict[str, Any] = {
        "workflow": None,
        "live": False,
        "started_at": None,
        "updated_at": None,
        "stopped_at": None,
        "stop_reason": None,
        "units": [],
        "waiting": [],
        "accounts": [],
    }
    journal = find_latest_run(runs_dir)
    if journal is None:
        return {**empty, **wave}  # `slots` of other runs directories' runs
    events = journal.read_events()
    state = journal.reconstruct()
    title = next(
        (ev.task.title for ev in reversed(events) if isinstance(ev, RunStartedEvent) and ev.task is not None),
        None,
    )
    stop_reason = (
        state.closed_reason
        or (f"{state.park.kind}: {state.park.reason}" if state.park else None)
        or (waiting_reason(state) if state.status == "interrupted" else None)
    )
    units = []
    if state.only_task:
        units.append(
            {
                "id": state.only_task,
                "title": title,
                "status": state.status,
                "lane": lane_of(state.only_task),
                "run_id": state.run_id or journal.run_id,
                "current_node": current_node(state),
                **_route_json(state),
                "error": state.error,
                **_wait_json(runs_dir, journal.run_id, state),
            }
        )
    return {
        **empty,
        "workflow": state.workflow or None,
        "started_at": state.started_at,
        "updated_at": events[-1].ts if events else None,
        "stopped_at": state.finished_at,
        "stop_reason": stop_reason,
        "units": units,
        **wave,
    }
