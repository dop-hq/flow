"""A wave run read from its journals: its step, each pool's units with their unit run, status and
lane, and the units still waiting to start, in start order (`dop status`); and the unit runs a
wave run started (`dop report`, `dop tail`, `dop audit`). Reads only files under the runs directory."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    PoolEndedEvent,
    PoolStartedEvent,
    PoolUnitAddedEvent,
    PoolUnitDroppedEvent,
    PoolUnitMovedEvent,
    RunState,
    UnitRunEndedEvent,
    UnitRunParkedEvent,
    UnitRunStartedEvent,
    board_task,
    current_node,
    find_latest_run,
    read_state,
    scheduler_alive,
)


def wave_of(runs_dir: Path, journal: EventJournal) -> EventJournal | None:
    """The wave run `journal` is, or the wave run that started it when it is a unit run; None for
    any other run or when the wave's journal is not under `runs_dir`."""
    state = journal.reconstruct()
    if state.wave_units is not None:
        return journal
    if state.wave_run and (runs_dir / state.wave_run / "events.jsonl").is_file():
        return EventJournal(runs_dir / state.wave_run)
    return None


def unit_run_journals(runs_dir: Path, wave_run: str) -> list[EventJournal]:
    """The unit runs the wave run `wave_run` started, oldest first."""
    started = [
        ev.run_id
        for ev in EventJournal(runs_dir / wave_run).read_events()
        if isinstance(ev, UnitRunStartedEvent) and ev.run_id
    ]
    # a resumed unit run journals its start again
    return [
        EventJournal(runs_dir / run_id)
        for run_id in dict.fromkeys(started)
        if (runs_dir / run_id / "events.jsonl").is_file()
    ]


def running_or_latest_wave(runs_dir: Path) -> tuple[EventJournal | None, bool]:
    """The wave `dop status` shows and whether a process runs it: the wave the live
    `scheduler.json` names, else the wave of the latest run (that run, or the wave run that
    started it)."""
    sched = read_state(runs_dir)
    if sched is not None and scheduler_alive(sched):
        wave_id = str(sched.get("wave") or "")
        if wave_id and (runs_dir / wave_id / "events.jsonl").is_file():
            return EventJournal(runs_dir / wave_id), True
        return None, False
    latest = find_latest_run(runs_dir)
    return (wave_of(runs_dir, latest) if latest is not None else None), False


def _unit_state(runs_dir: Path, run_id: str | None) -> RunState | None:
    """The state of the unit run `run_id`, or None without one or without its journal."""
    if run_id is None or not (runs_dir / run_id / "events.jsonl").is_file():
        return None
    return EventJournal(runs_dir / run_id).reconstruct()


def unit_title(tasks: list[str], titles: dict[str, str]) -> str | None:
    """What a unit is called: the title of its first task, with the number of its other tasks, as in
    `Move the header (+1)`; None when that title is unknown."""
    title = titles.get(tasks[0])
    return f"{title} (+{len(tasks) - 1})" if title and len(tasks) > 1 else title


def build_wave_view(runs_dir: Path, journal: EventJournal, *, live: bool = False) -> dict[str, Any]:
    """`{run_id, workflow, status, live, step, pools, steps}` for a wave run. `steps` is the chain of the
    wave's pools and its own steps in journal order: `{node_id, kind (pool or step), status (ok, failed,
    running, waiting), attempt, landed, total}`, `landed` and `total` for a pool. Each pool is
    `{node_id, units, waiting}`: its units in start order, each `{id, title, tasks, order, run_id, status, lane,
    error, packages}`, `tasks` being the unit's tasks as `{id, title}`, `packages` the unit run's split of them (or None),
    and `waiting`, the unit ids that have not started, in the order they start. A unit's status is
    `waiting` (not started, or its unit run waits for its account's reset), `running`,
    `interrupted` (held beyond the reset) or the end of its unit run (`ok`, `failed`, `parked`,
    `closed`, `not_started`). A pool the flow ran more than once shows its latest run."""
    events = journal.read_events()
    state = journal.reconstruct()
    pools: dict[str, dict[str, Any]] = {}
    ended: set[str] = set()
    chain: list[tuple[str, str]] = []  # ("pool", pool id) or ("node", entry index), in journal order
    titles: dict[str, str] = {}
    unit_tasks: dict[str, list[str]] = {}
    nodes: list[dict[str, Any]] = []  # one entry per run of a wave step, read from its events
    for ev in events:
        if isinstance(ev, NodeStartedEvent) and not board_task(ev.task_id, journal.run_id):
            last = nodes[int(chain[-1][1])] if chain and chain[-1][0] == "node" else None
            if last is not None and last["key"] == ev.node_id:
                last.update(attempt=ev.attempt, status="running")  # a resume continues the same entry
            else:
                chain.append(("node", str(len(nodes))))
                nodes.append({"key": ev.node_id, "step": ev.step_id, "attempt": ev.attempt, "status": "running"})
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent) and not board_task(ev.task_id, journal.run_id):
            entry = next((n for n in reversed(nodes) if n["key"] == ev.node_id), None)
            if entry is not None:
                entry["status"] = (
                    "ok" if isinstance(ev, NodeCompletedEvent) else "failed" if isinstance(ev, NodeFailedEvent) else "waiting"
                )
        elif isinstance(ev, PoolStartedEvent):
            if ("pool", ev.node_id) not in chain:
                chain.append(("pool", ev.node_id))
            ended.discard(ev.node_id)
            titles.update(ev.titles)
            unit_tasks.update(ev.unit_tasks)
            pools[ev.node_id] = {
                "node_id": ev.node_id,
                "units": [
                    {"id": u, "order": i, "run_id": None, "status": "waiting", "lane": None}
                    for i, u in enumerate(ev.units, 1)
                ],
                "waiting": list(ev.units),
            }
        elif isinstance(ev, PoolEndedEvent):
            ended.add(ev.node_id)
        elif isinstance(ev, PoolUnitAddedEvent) and ev.node_id in pools:
            titles.update(ev.titles)
            unit_tasks[ev.unit] = ev.unit_tasks or [ev.unit]
            pool_units = pools[ev.node_id]["units"]
            if (known := next((u for u in pool_units if u["id"] == ev.unit), None)) is not None:
                known.update(run_id=None, status="waiting", lane=None)
            else:
                pool_units.append(
                    {"id": ev.unit, "order": len(pool_units) + 1, "run_id": None, "status": "waiting", "lane": None}
                )
        elif isinstance(ev, PoolUnitDroppedEvent) and ev.node_id in pools:
            pool_units = [u for u in pools[ev.node_id]["units"] if u["id"] != ev.unit]
            for i, u in enumerate(pool_units, 1):
                u["order"] = i
            pools[ev.node_id]["units"] = pool_units
        elif isinstance(ev, PoolUnitMovedEvent) and ev.node_id in pools:
            pool_units = pools[ev.node_id]["units"]
            by_id = {u["id"]: u for u in pool_units}
            moved_ids = set(ev.order)
            ordered = [u for u in pool_units if u["id"] not in moved_ids]
            ordered.extend(by_id[uid] for uid in ev.order if uid in by_id)
            for i, u in enumerate(ordered, 1):
                u["order"] = i
            pools[ev.node_id]["units"] = ordered
        elif isinstance(ev, UnitRunStartedEvent | UnitRunEndedEvent | UnitRunParkedEvent) and ev.node_id in pools:
            unit = next((u for u in pools[ev.node_id]["units"] if u["id"] == ev.unit), None)
            if unit is None:
                continue
            if isinstance(ev, UnitRunStartedEvent):
                unit.update(run_id=ev.run_id or unit["run_id"], lane=ev.lane, status="running", error=None)
            elif isinstance(ev, UnitRunParkedEvent):
                unit.update(status="waiting" if ev.waits else "interrupted")
            else:
                unit.update(run_id=ev.run_id or unit["run_id"], status=ev.status, error=ev.error)
    for pool in pools.values():
        pool["waiting"] = [u["id"] for u in pool["units"] if u["run_id"] is None and u["status"] == "waiting"]
        for unit in pool["units"]:
            run = _unit_state(runs_dir, unit["run_id"])
            tasks = unit_tasks.get(unit["id"]) or [unit["id"]]
            if run is not None and run.title:
                titles.setdefault(tasks[0], run.title)  # a journal without `titles` names the run's task
            unit["title"] = unit_title(tasks, titles)
            unit["tasks"] = [{"id": t, "title": titles.get(t)} for t in tasks]
            unit.setdefault("error", None)
            unit["packages"] = run.packages if run is not None else None
    steps: list[dict[str, Any]] = []
    for kind, ident in chain:
        if kind == "pool":
            pool_units = pools[ident]["units"]
            landed = sum(1 for u in pool_units if u["status"] == "ok")
            if ident not in ended:
                status = "running"
            else:
                status = "ok" if landed == len(pool_units) else "failed"
            steps.append(
                {"node_id": ident, "kind": "pool", "status": status, "attempt": 1, "landed": landed, "total": len(pool_units)}
            )
        else:
            node = nodes[int(ident)]
            steps.append(
                {
                    "node_id": node["step"],
                    "kind": "step",
                    "status": node["status"],
                    "attempt": node["attempt"],
                    "landed": None,
                    "total": None,
                }
            )
    open_pool = next((n for n in reversed(list(pools)) if n not in ended), None)
    return {
        "run_id": state.run_id or journal.run_id,
        "workflow": state.workflow,
        # the journal of a run that has not ended reads as interrupted, whether or not a process runs it
        "status": "running" if live else state.status,
        "live": live,
        "step": open_pool or current_node(state),
        "pools": list(pools.values()),
        "steps": steps,
    }
