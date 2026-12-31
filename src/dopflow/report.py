"""Read-only summary of runs: outcome, cost, tokens, time, review rounds, loop state, commit.

A run's outcome is its status: `completed`, `failed`, `parked` (a node delivered `task.park`) or
`interrupted`; the total row counts failed and parked runs apart. A task's outcome comes from its
own events (`_task_outcome`), and a parked task carries its park reason and kind.

A wave run's own steps (journaled under the wave's run id) form an entry marked `wave`: its cost,
time and review rounds count, but it is no task. Task counts (`sum`, the total row, feedback) hold
unit tasks only, each once: a task a wave run's journal names and a unit run of the wave ran counts
in that unit run.

Several runs add a total row. Review rounds are numbered per findings key; the loop state is, per
node, the state after that node's last round, so a loop that ran again and ended clean shows no
open findings, and a node without findings keys (a gate) that passed after an edge has no loop
state.

The commit is the HEAD the commit node's last completion journaled and, for a landed run, the base HEAD the merge
journaled; a journal without them falls back to searching `git log` in the commit node's time window.

Built from the run's journal (`events.jsonl`) alone; no session log is read, so the report knows no
runner's log format. Nothing here writes to the run directory, the board or the repo.

A session's cost is the sum of the per-attempt costs its node events journaled. Estimated costs
(`cost_usd_estimated`: a runner without a dollar cost whose model has a price in the policy, or any
session of a `billing: subscription` account) are listed per node under `cost_usd.estimated` and summed
into `cost_usd_estimated`, apart from the measured total, and shown as `~$… est.`; a session with
both parts counts in both. A session with neither,
or that was cut off before any attempt of it ended, has an unknown cost: its node is listed under
`cost_usd.unknown` and counted in `cost_unknown_nodes`, never as $0.

Runner cost is what the commands of `exec` nodes reported (`dopflow.engine.exec_meta`). It is part
of the totals above, its estimated part among the estimated costs, and `runners` shows it apart
from the agent cost (`agent_cost_usd`), with the remote runs of each target.

A resumed attempt that an adapter older than its `resumed_usage_since` ran holds the session's totals
as its own figures; such attempts are listed per task under `overcounted` and counted in
`overcounted_attempts`, and their figures stay as journaled.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from dopflow.feedback import FeedbackFile, summarize
from dopflow.git_read import read_only_git
from dopflow.harnesses import harness_resumed_usage_since
from dopflow.journal import (
    BoardTransitionEvent,
    EdgeTakenEvent,
    EventJournal,
    JournalEvent,
    LoopEndedEvent,
    NodeCancelledEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    OpenHumanCriteriaEvent,
    PassEndedEvent,
    RemoteRun,
    RunCompletedEvent,
    RunStartedEvent,
    RunState,
    SessionBoundEvent,
    WorkDiscardedEvent,
    agent_route_text,
    board_task,
    cost_parts,
    estimate_text,
    format_duration,
    head_state_text,
    node_key,
    one_line,
    run_segments_ms,
    run_wall_clock_ms,
    session_costs,
    session_estimates,
    without_stale_loop_ends,
)
from dopflow.outputs import PARK_KEY, is_findings_key, is_verdicts_key
from dopflow.plugins import contract_older
from dopflow.protocols import TaskPark
from dopflow.schema import EXPERIMENT_PREFIX
from dopflow.terminal import printable
from dopflow.wave_view import unit_run_journals

SEVERITIES = ("high", "medium", "low")


def _severity_counts(findings: list[Any]) -> dict[str, int]:
    counts = dict.fromkeys(SEVERITIES, 0)
    for f in findings:
        sev = str(f.get("severity", "medium")) if isinstance(f, dict) else "medium"
        counts[sev] = counts.get(sev, 0) + 1
    return counts


def findings_result(outputs: dict[str, Any]) -> str:
    """`findings: 1 high, 2 medium` for the findings outputs among `outputs` (`findings: none` when
    they hold no finding); empty when `outputs` has no findings output."""
    lists = [v for k, v in outputs.items() if is_findings_key(k) and isinstance(v, list)]
    if not lists:
        return ""
    counts = _severity_counts([f for found in lists for f in found])
    parts = [f"{n} {sev}" for sev, n in counts.items() if n]
    return "findings: " + (", ".join(parts) or "none")


_RUNNER_SUMS = ("runs", "duration_ms", "cost_usd", "cost_usd_estimated", "runs_without_cost", "runs_without_duration")
_COSTS = ("cost_usd", "cost_usd_estimated")
_UNKNOWN = (("runs_without_cost", "cost"), ("runs_without_duration", "duration"))


def _runner_row(run: RemoteRun) -> dict[str, Any]:
    """The figures of one remote run."""
    cost = run.cost_usd or 0.0
    estimated = run.cost_source == "estimated"
    return {
        "runs": 1,
        "duration_ms": run.duration_ms or 0,
        "cost_usd": 0.0 if estimated else cost,
        "cost_usd_estimated": cost if estimated else 0.0,
        "runs_without_cost": int(run.cost_usd is None),
        "runs_without_duration": int(run.duration_ms is None),
    }


def _totalled(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The sum of runner figures, with `duration_ms` in minutes as well."""
    total: dict[str, Any] = {k: sum(r[k] for r in rows) for k in _RUNNER_SUMS}
    total.update({k: round(float(total[k]), 6) for k in _COSTS})
    total["minutes"] = round(total["duration_ms"] / 60_000, 1)
    return total


def _sum_runners(figures: list[dict[str, Any]]) -> dict[str, Any]:
    """The `runners` item over `figures`: the runner cost and remote runs, in total and per target,
    and the cost no remote run accounts for (`untargeted`)."""
    targets: dict[str, list[dict[str, Any]]] = {}
    for figure in figures:
        for target, row in figure["by_target"].items():
            targets.setdefault(target, []).append(row)
    return {
        **_totalled(figures),
        "untargeted": {k: round(float(sum(f["untargeted"][k] for f in figures)), 6) for k in _COSTS},
        "by_target": {
            target: {"backend": next((r["backend"] for r in rows if r["backend"]), None), **_totalled(rows)}
            for target, rows in sorted(targets.items())
        },
    }


def _event_runners(measured: float | None, estimated: float | None, runs: list[RemoteRun]) -> dict[str, Any]:
    """The `runners` item of one `exec` node event: its cost is the runner cost, which its remote
    runs split by target."""
    by_target: dict[str, list[RemoteRun]] = {}
    for run in runs:
        by_target.setdefault(printable(run.target), []).append(run)
    targets = {
        target: {
            "backend": next((printable(r.backend) for r in rows if r.backend), None),
            **_totalled([_runner_row(r) for r in rows]),
        }
        for target, rows in by_target.items()
    }
    cost = {"cost_usd": measured or 0.0, "cost_usd_estimated": estimated or 0.0}
    return {
        **_totalled([_runner_row(r) for r in runs]),
        **cost,
        "untargeted": {k: max(0.0, round(cost[k] - sum(t[k] for t in targets.values()), 6)) for k in _COSTS},
        "by_target": targets,
    }


def _overcounted_attempts(events: list[JournalEvent]) -> dict[str, list[int]]:
    """Node key -> the attempts whose tokens and cost count their session's earlier attempts again:
    they continue a session that already booked tokens, and the adapter that ran them is older than
    its `resumed_usage_since`. Each pass of the run numbers its attempts anew, so a number appears
    once for every pass that has such an attempt."""
    started: dict[str, NodeStartedEvent] = {}
    session: dict[str, str] = {}
    booked: set[str] = set()
    found: dict[str, list[int]] = {}
    counted: set[tuple[str, int, int]] = set()  # node key, pass, attempt
    passes = 0
    for ev in events:
        if isinstance(ev, RunStartedEvent) and not ev.resumed:
            passes += 1
        elif isinstance(ev, NodeStartedEvent):
            started[node_key(ev.node_id, ev.task_id)] = ev
        elif isinstance(ev, SessionBoundEvent):
            session[node_key(ev.node_id, ev.task_id)] = ev.session_id
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent) and ev.tokens > 0:
            key = node_key(ev.node_id, ev.task_id)
            sid, start = session.get(key), started.get(key)
            if sid is None or start is None or not start.harness:
                continue
            if sid in booked:
                since = harness_resumed_usage_since(start.harness)
                if since is not None and contract_older(start.adapter_contract, since):
                    execution = (key, passes, start.attempt)
                    if execution not in counted:
                        counted.add(execution)
                        found.setdefault(key, []).append(start.attempt)
            booked.add(sid)
    return found


def overcounted_text(count: int) -> str:
    """The mark behind figures that hold `count` resumed attempts counted too high; empty for none."""
    if not count:
        return ""
    return f" · counted too high: {count} resumed attempt{'s' if count > 1 else ''}"


def _ts(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _git_out(repo: Path, args: list[str]) -> str:
    """The output of a reading git command in `repo`, or "" when it fails."""
    try:
        proc = read_only_git(args, repo, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else ""


def _commit_of(repo: Path, task_id: str, start: str, end: str | None) -> dict[str, str] | None:
    """The commit the run's commit node made: the oldest commit naming `task_id` in the node's window.

    The window runs from one second before the node started to one second after it ended (commit
    times have second resolution). Without an end (an interrupted node) the oldest match since the
    start counts. Reads with `git log` only.
    """
    since = (_ts(start) - timedelta(seconds=1)).isoformat()
    cmd = ["log", "--all", "--reverse", "--fixed-strings", f"--grep={task_id}"]
    cmd += [f"--since={since}", "--format=%H%x00%s"]
    if end is not None:
        cmd.append(f"--until={(_ts(end) + timedelta(seconds=1)).isoformat()}")
    out = _git_out(repo, cmd)
    if not out:
        return None
    sha, _, subject = out.splitlines()[0].partition("\0")
    return {"sha": sha, "subject": subject}


def _subject_of(repo: Path | None, sha: str) -> str:
    """The subject of commit `sha` (reachable or not), or "" when git cannot read it."""
    if repo is None:
        return ""
    return _git_out(repo, ["log", "-1", "--format=%s", sha, "--"])


def _commit(
    repo: Path | None,
    task_id: str | None,
    *,
    lane_sha: str | None,
    landed_sha: str | None,
    start: str | None,
    end: str | None,
) -> dict[str, str | None] | None:
    """The run's commit: the HEAD its commit node journaled, with the base HEAD its merge journaled
    as `landed_sha`. A journal without a commit node HEAD falls back to the time-window search, and
    then to `landed_sha` when the lane landed without a `commit*` exec module."""
    if lane_sha is not None:
        return {"sha": lane_sha, "subject": _subject_of(repo, lane_sha), "landed_sha": landed_sha}
    found = _commit_of(repo, task_id, start, end) if repo and task_id and start else None
    if found is not None:
        return {**found, "landed_sha": landed_sha}
    if landed_sha is not None:
        return {"sha": landed_sha, "subject": _subject_of(repo, landed_sha), "landed_sha": landed_sha}
    return None


def _task_outcome(events: list[JournalEvent], state: RunState, task_id: str | None) -> tuple[str, dict[str, Any] | None]:
    """The outcome of `task_id` in the run, and its park.

    `completed`: its pass ended ok or the run landed it. `parked`: a node of its own delivered
    `task.park`, or the unit plan left it out. `not_run`: the run stopped on another task before a
    node of this one started. Otherwise the run's status, such as `failed` for the task the run
    failed on. A wave run's own entry has the run's status."""
    passed = task_id in state.landed_tasks
    parks: dict[str, Any] = {}  # node -> the park its latest attempt delivered
    ran: set[str | None] = set()
    for ev in events:
        if isinstance(ev, NodeStartedEvent):
            ran.add(ev.task_id)
        if getattr(ev, "task_id", None) != task_id:
            continue
        if isinstance(ev, PassEndedEvent):
            passed = True
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
            parks[ev.node_id] = ev.outputs.get(PARK_KEY)
    if passed:
        return "completed", None
    park = next((p for p in parks.values() if p is not None), None)
    if park is not None:
        return "parked", TaskPark.model_validate(park).model_dump()
    for entry in state.left_out:
        if entry.task == task_id:
            return "parked", {"reason": entry.reason, "kind": entry.kind}
    stopped = state.status in ("failed", "parked")
    if stopped and state.wave_units is None and task_id is not None and ran and task_id not in ran:
        return "not_run", None
    return state.status, None


def build_report(
    journal: EventJournal, *, repo: Path | None = None, feedback: FeedbackFile | None = None
) -> dict[str, Any]:
    """The run's data, JSON-serialisable: `{run_id, workflow, status, …, tasks: [...]}`.

    With `feedback` (a feedback file that exists), each task carries its current verdicts under
    `feedback` and the run its aggregates under `feedback` (a wave run's `sum` over its unit runs)."""
    events = without_stale_loop_ends(journal.read_events())
    state = journal.reconstruct()

    # session -> node it first ran in
    session_node: dict[str, str] = {}
    for ev in events:
        if isinstance(ev, SessionBoundEvent):
            session_node.setdefault(ev.session_id, node_key(ev.node_id, ev.task_id))
    # a session's measured and estimated parts; a session with neither has an unknown cost, not $0
    session_cost = session_costs(events)
    session_estimate = session_estimates(events)
    overcounted = _overcounted_attempts(events)

    task_ids: list[str | None] = []
    for ev in events:
        # pool lifecycle events have a node and no `task_id` field: they belong to no task
        if "task_id" not in type(ev).model_fields:
            continue
        uid = getattr(ev, "task_id", None)
        if (hasattr(ev, "node_id") or isinstance(ev, BoardTransitionEvent)) and uid not in task_ids:
            task_ids.append(uid)

    # the tasks of a package of several tasks share one pass: its nodes, cost and commit are its lead's
    packages = [p for p in (state.packages or []) if len(p) > 1]
    for package in packages:
        task_ids += [t for t in package if t not in task_ids]

    completed = next((e for e in reversed(events) if isinstance(e, RunCompletedEvent)), None)
    run_id = state.run_id or journal.run_id
    # the outputs declared with `record: true`, by every start of the run (a resume may add some)
    recorded = list(
        dict.fromkeys(k for ev in events if isinstance(ev, RunStartedEvent) for k in ev.recorded_outputs or [])
    )
    tasks: list[dict[str, Any]] = []
    for task_id in task_ids:
        attempts: list[dict[str, Any]] = []
        open_attempt: dict[str, dict[str, Any]] = {}
        rounds: list[dict[str, Any]] = []
        loop: dict[str, dict[str, Any]] = {}  # node -> loop state after its last round
        nodes: dict[str, dict[str, Any]] = {}
        discarded: list[dict[str, Any]] = []
        # node -> attempt -> the route its latest start ran with (a resume may switch it)
        agent_attempts: dict[str, dict[int, tuple[str, str | None, str | None, str | None]]] = {}
        met: dict[tuple[str, int], bool] = {}
        human: list[str] = []
        commit_start: str | None = None
        commit_end: str | None = None
        commit_node: str | None = None
        lane_sha: str | None = None
        landed_sha: str | None = None
        modules: dict[str, str | None] = {}
        node_types: dict[str, str] = {}
        exec_costs: dict[str, float] = {}
        exec_estimates: dict[str, float] = {}
        runners: list[dict[str, Any]] = []
        board: dict[str, Any] | None = None
        records: dict[str, Any] = dict.fromkeys(recorded)
        # per review node and findings key, each round's findings with its place in the journal
        review_rounds: dict[tuple[str, str], list[tuple[int, list[dict[str, Any]]]]] = {}
        verdicts: dict[str, tuple[int, dict[str, Any]]] = {}  # finding id -> latest verdict
        experiments: dict[str, Any] = {}
        commit_sizes: dict[str, dict[str, int]] = {}  # HEAD -> size of the commits that made it
        for seq, ev in enumerate(events):
            if isinstance(ev, OpenHumanCriteriaEvent) and ev.task_id == task_id:
                human += ev.items
            if getattr(ev, "task_id", None) != task_id:
                continue
            if (
                isinstance(ev, NodeWaitingEvent | NodeCompletedEvent | NodeFailedEvent | NodeCancelledEvent)
                and node_types.get(ev.node_id) == "exec"
            ):
                measured, estimated = cost_parts(ev)
                if measured is not None:
                    exec_costs[ev.node_id] = exec_costs.get(ev.node_id, 0.0) + measured
                if estimated is not None:
                    exec_estimates[ev.node_id] = exec_estimates.get(ev.node_id, 0.0) + estimated
                runners.append(_event_runners(measured, estimated, ev.runs or []))
            if isinstance(ev, NodeStartedEvent):
                if ev.experiment and ev.arm:
                    experiments[ev.experiment] = ev.arm  # the arm policy.yaml assigned
                modules[ev.node_id] = ev.module
                node_types[ev.node_id] = ev.node_type
                node = nodes.setdefault(ev.node_id, _node_entry())
                if ev.harness:
                    node.update(harness=ev.harness, requested_model=ev.model, account=ev.account)
                    route = (ev.harness, ev.model, ev.effort, ev.account)
                    agent_attempts.setdefault(ev.node_id, {})[ev.attempt] = route
                entry: dict[str, Any] = {
                    "run_id": run_id,
                    "node": ev.node_id,
                    "attempt": ev.attempt,
                    "duration_ms": 0,
                    "status": "running",
                    "head": ev.head,
                    "dirty": ev.dirty,
                    "cmd": None,
                    "exit_code": None,
                    "prompt_path": ev.prompt_path,
                    "log_path": _in_run(ev.log_path, journal.run_dir),
                }
                attempts.append(entry)
                open_attempt[ev.node_id] = entry
                if commit_start is None and ev.node_type == "exec" and (ev.module or "").startswith("commit"):
                    commit_start, commit_node = ev.ts, ev.node_id
            elif isinstance(ev, NodeWaitingEvent | NodeCompletedEvent | NodeFailedEvent):
                open_entry = open_attempt.get(ev.node_id)
                node = nodes.setdefault(ev.node_id, _node_entry())
                node["tokens"] += ev.tokens
                node["cached_tokens"] += ev.cached_tokens
                if not isinstance(ev, NodeWaitingEvent) and ev.model:
                    node["model"] = ev.model
                if open_entry is not None:
                    open_entry["duration_ms"] += ev.duration_ms
                    if ev.cmd is not None:
                        open_entry["cmd"] = ev.cmd
                    if ev.exit_code is not None:
                        open_entry["exit_code"] = ev.exit_code
                    if not isinstance(ev, NodeWaitingEvent):
                        open_entry["status"] = "completed" if isinstance(ev, NodeCompletedEvent) else "failed"
                if isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
                    for key, value in ev.outputs.items():
                        if is_findings_key(key) and isinstance(value, list):
                            found = [f for f in value if isinstance(f, dict)]
                            review_rounds.setdefault((ev.node_id, key), []).append((seq, found))
                        elif is_verdicts_key(key) and isinstance(value, list):
                            for v in value:
                                if isinstance(v, dict) and v.get("id"):
                                    verdicts[str(v["id"])] = (seq, {**v, "node": ev.node_id})
                if isinstance(ev, NodeCompletedEvent):
                    for key, value in ev.outputs.items():
                        if key in records:
                            records[key] = value
                        if key.startswith(EXPERIMENT_PREFIX) and len(key) > len(EXPERIMENT_PREFIX):
                            experiments[key.removeprefix(EXPERIMENT_PREFIX)] = value
                    if ev.head is not None and ev.commit_size is not None:
                        commit_sizes[ev.head] = ev.commit_size.model_dump()
                if isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
                    if ev.node_id == commit_node:
                        # the last attempt counts: an earlier one may have failed before committing
                        commit_end = ev.ts
                        if isinstance(ev, NodeCompletedEvent):
                            lane_sha = ev.head
                    if isinstance(ev, NodeCompletedEvent) and ev.base_head is not None:
                        landed_sha = ev.base_head
                    node_rounds: dict[str, int] = {}
                    open_count = 0
                    for key, findings in ev.outputs.items():
                        if not is_findings_key(key) or not isinstance(findings, list):
                            continue
                        number = sum(1 for r in rounds if r["key"] == key) + 1
                        rounds.append(
                            {
                                "run_id": run_id,
                                "round": number,
                                "node": ev.node_id,
                                "key": key,
                                "attempt": entry["attempt"] if entry else 1,
                                "findings": len(findings),
                                "by_severity": _severity_counts(findings),
                            }
                        )
                        node_rounds[key] = number
                        open_count += len(findings)
                    if node_rounds:
                        loop[ev.node_id] = {
                            "node": ev.node_id,
                            "rounds": node_rounds,
                            "decision": "clean" if open_count == 0 else "none",
                            "open_findings": open_count,
                        }
                    elif isinstance(ev, NodeCompletedEvent):
                        # a node without findings keys that passed has left its loop (e.g. a gate's on_fail)
                        loop.pop(ev.node_id, None)
                    criteria = ev.outputs.get("review.criteria")
                    if isinstance(criteria, list):
                        met = {
                            (str(c["kind"]), int(c["index"])): bool(c.get("met"))
                            for c in criteria
                            if isinstance(c, dict) and "kind" in c and "index" in c
                        }
            elif isinstance(ev, EdgeTakenEvent):
                prev = loop.get(ev.node_id, {"node": ev.node_id, "rounds": {}, "open_findings": 0})
                loop[ev.node_id] = {
                    "run_id": run_id,
                    "node": ev.node_id,
                    "rounds": prev["rounds"],
                    "decision": "edge",
                    "edge": ev.edge,
                    "target": ev.target,
                    "count": ev.count,
                    "open_findings": prev["open_findings"],
                }
            elif isinstance(ev, WorkDiscardedEvent):
                discarded.append(
                    {
                        "discarded_run": ev.discarded_run,
                        "commit": ev.commit,
                        "prior_edge_counts": dict(ev.prior_edge_counts),
                    }
                )
            elif isinstance(ev, BoardTransitionEvent):
                board = {
                    "event": ev.task_event,
                    "status": ev.status,
                    "labels_added": ev.labels_added,
                    "labels_removed": ev.labels_removed,
                    "ok": ev.ok,
                    "error": ev.error,
                }
            elif isinstance(ev, LoopEndedEvent):
                prev = loop.get(ev.node_id, {"rounds": {}})
                loop[ev.node_id] = {
                    "run_id": run_id,
                    "node": ev.node_id,
                    "rounds": prev["rounds"],
                    "decision": "loop_ended",
                    "attempt": ev.attempt,
                    "reason": ev.reason,
                    "outcome": ev.outcome,
                    "open_findings": len(ev.open_findings),
                }

        node_costs: dict[str, float] = {}
        node_estimates: dict[str, float] = {}
        unknown: list[str] = []
        for sid, nkey in session_node.items():
            if (task_id is None and "::" not in nkey) or (task_id is not None and nkey.startswith(f"{task_id}::")):
                node_id = nkey.split("::", 1)[-1] if task_id is not None else nkey
                if sid in session_cost:
                    node_costs[node_id] = node_costs.get(node_id, 0.0) + session_cost[sid]
                if sid in session_estimate:
                    node_estimates[node_id] = node_estimates.get(node_id, 0.0) + session_estimate[sid]
                if sid not in session_cost and sid not in session_estimate and node_id not in unknown:
                    unknown.append(node_id)
        # what the sessions cost, before the runners' cost joins it
        agent_cost, agent_estimate = sum(node_costs.values()), sum(node_estimates.values())
        for exec_node_id, exec_cost in exec_costs.items():
            node_costs[exec_node_id] = node_costs.get(exec_node_id, 0.0) + exec_cost
        for exec_node_id, exec_estimate in exec_estimates.items():
            node_estimates[exec_node_id] = node_estimates.get(exec_node_id, 0.0) + exec_estimate
        outcome, park = _task_outcome(events, state, task_id)
        too_high = [
            {"node": node_id, "attempts": attempt_numbers}
            for nkey, attempt_numbers in overcounted.items()
            for node_id in nodes
            if nkey == node_key(node_id, task_id)
        ]
        # the engine checks criteria on the board only for a task that ended ok
        checked = sorted(
            f"{kind} #{n}"
            for (kind, n), ok in met.items()
            if ok and outcome == "completed" and not any(h.startswith(f"{kind} #{n} ") for h in human)
        )
        task: dict[str, Any] = {
            "task": task_id,
            "outcome": outcome,
            # the run's error, on the task whose outcome is the run's
            "error": state.error if outcome == state.status else None,
            "park": park,
            "cost_usd": {
                "nodes": {n: round(c, 6) for n, c in node_costs.items()},
                "total": round(sum(node_costs.values()), 6),
                "estimated": {n: round(c, 6) for n, c in node_estimates.items()},
                "estimated_total": round(sum(node_estimates.values()), 6),
                "unknown": unknown,
            },
            "agent_cost_usd": round(agent_cost, 6),
            "agent_cost_usd_estimated": round(agent_estimate, 6),
            "runners": _sum_runners(runners),
            "tokens": _tokens(
                sum(n["tokens"] for n in nodes.values()), sum(n["cached_tokens"] for n in nodes.values())
            ),
            # resumed attempts whose tokens and cost hold their session's earlier attempts again
            "overcounted": too_high,
            "nodes": nodes,
            "agents": _agent_ranges(agent_attempts, run_id=run_id),
            "duration_ms": {"attempts": attempts, "total": sum(a["duration_ms"] for a in attempts)},
            "review_rounds": rounds,
            "loop_decisions": list(loop.values()),
            "open_findings": sum(d["open_findings"] for d in loop.values()),
            "work_discarded": discarded,
            "criteria_checked": checked,
            "last_transition": board,
            "commit": _commit(
                repo, task_id, lane_sha=lane_sha, landed_sha=landed_sha, start=commit_start, end=commit_end
            ),
            "records": records,
            "experiments": experiments,
            "reviews": _reviews(review_rounds, verdicts, node_costs, node_estimates, unknown),
            # the latest verdict per finding id, as the node that gave it claims it
            "verdicts": {fid: v for fid, (_, v) in sorted(verdicts.items(), key=lambda item: item[1][0])},
        }
        if state.wave_units is not None and board_task(task_id, run_id) is None:
            task["wave"] = True
        if task["commit"] is not None:
            # journaled when the commit was made: a later rebase replaces that commit
            task["commit"]["size"] = commit_sizes.get(task["commit"]["sha"] or "")
        tasks.append(task)

    for package in packages:
        by_task = {t["task"]: t for t in tasks}
        lead = by_task[package[0]]
        for task_id in package:
            entry = by_task[task_id]
            entry["package"] = {"lead": package[0], "tasks": list(package)}
            entry["criteria_checked"] = _package_checked(events, lead["outcome"], package[0], task_id)
            if task_id != package[0]:
                entry["commit"] = lead["commit"]
                entry["outcome"] = lead["outcome"]
                entry["error"] = lead["error"]
                entry["park"] = lead["park"]

    report: dict[str, Any] = {
        "run_id": state.run_id or journal.run_id,
        "workflow": state.workflow,
        "outcome": state.status,
        "error": state.error,
        # the sum of the run's segments, each from a (first or resumed) start to its interruption or
        # end; journals whose run_completed counts only the last segment take the journaled sum
        "duration_ms": max(completed.duration_ms if completed else state.duration_ms, sum(run_segments_ms(events))),
        "wall_clock_ms": run_wall_clock_ms(events),
        "cost_usd": round(sum(t["cost_usd"]["total"] for t in tasks), 6),
        "cost_usd_estimated": round(sum(t["cost_usd"]["estimated_total"] for t in tasks), 6),
        "cost_unknown_nodes": sum(len(t["cost_usd"]["unknown"]) for t in tasks),
        "agent_cost_usd": round(sum(t["agent_cost_usd"] for t in tasks), 6),
        "agent_cost_usd_estimated": round(sum(t["agent_cost_usd_estimated"] for t in tasks), 6),
        "runners": _sum_runners([t["runners"] for t in tasks]),
        "tokens": _tokens(sum(t["tokens"]["total"] for t in tasks), sum(t["tokens"]["cached"] for t in tasks)),
        "overcounted_attempts": sum(len(o["attempts"]) for t in tasks for o in t["overcounted"]),
        # warnings the run journaled, such as a workflow or policy file that changed under it
        "warnings": list(state.warnings),
        "tasks": tasks,
    }
    if state.packages is not None:
        # the unit run's split: its packages in pass order, and the tasks it left out (each parked)
        report["packages"] = [list(p) for p in state.packages]
        report["left_out"] = [e.model_dump() for e in state.left_out]
    if state.wave_units is not None:
        # a wave run groups the unit runs it started and sums them with itself
        unit_runs = [
            build_report(j, repo=repo, feedback=feedback)
            for j in unit_run_journals(journal.run_dir.parent, journal.run_id)
        ]
        report["unit_runs"] = unit_runs
        report["sum"] = _sum_of([report, *unit_runs])
        if feedback is not None:
            report["sum"]["feedback"] = summarize(_run_tasks([report, *unit_runs]), feedback)
    if feedback is not None:
        _with_feedback(report, feedback)
    return report


def _package_checked(events: list[JournalEvent], outcome: str, lead: str, task_id: str) -> list[str]:
    """The criteria of `task_id`, a task of the package `lead` leads, that the package's last review
    reported met and the run checked on the board: only the items that name `task_id` count, and only
    with the package's `outcome` `completed`."""
    criteria: list[Any] = []
    for ev in events:
        if isinstance(ev, NodeCompletedEvent | NodeFailedEvent) and ev.task_id == lead:
            found = ev.outputs.get("review.criteria")
            if isinstance(found, list):
                criteria = found
    human = [item for ev in events if isinstance(ev, OpenHumanCriteriaEvent) and ev.task_id == task_id for item in ev.items]
    met = {
        (str(c["kind"]), int(c["index"])): bool(c.get("met"))
        for c in criteria
        if isinstance(c, dict) and "kind" in c and "index" in c and c.get("task") == task_id
    }
    return sorted(
        f"{kind} #{n}"
        for (kind, n), ok in met.items()
        if ok and outcome == "completed" and not any(h.startswith(f"{kind} #{n} ") for h in human)
    )


def unit_tasks(report: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries of one run's report that count as tasks: not the wave run's own steps, and not
    a task that a unit run listed under the report's `unit_runs` ran."""
    nested = {t["task"] for u in report.get("unit_runs", []) for t in u["tasks"]}
    return [t for t in report["tasks"] if not t.get("wave") and t["task"] not in nested]


def _run_tasks(runs: list[dict[str, Any]]) -> list[tuple[str | None, dict[str, Any]]]:
    """Every task of `runs` with the run it ran in."""
    return [(r["run_id"], t) for r in runs for t in unit_tasks(r)]


def _with_feedback(report: dict[str, Any], feedback: FeedbackFile) -> None:
    """Each task's current verdicts, and the run's aggregates over its own tasks."""
    for task in report["tasks"]:
        lines = feedback.for_task(task["task"], report["run_id"]) if task["task"] else []
        task["feedback"] = [line.model_dump(mode="json", exclude_none=True) for line in lines]
    report["feedback"] = summarize(_run_tasks([report]), feedback)


def _reviews(
    rounds: dict[tuple[str, str], list[tuple[int, list[dict[str, Any]]]]],
    verdicts: dict[str, tuple[int, dict[str, Any]]],
    node_costs: dict[str, float],
    node_estimates: dict[str, float],
    unknown: list[str],
) -> list[dict[str, Any]]:
    """Per review node and findings key, its distinct findings and what became of them.

    Findings of different rounds with the same id count once, at their latest severity; a finding
    without id (a journal from before ids) counts on its own. `fixed` and `rejected` count the
    latest verdict the fixing node gave per id, a claim, beside `came_back`: fixed findings a later
    round delivered again. `unanswered` count no verdict, and `left_open` the findings of the last
    round. The cost is the review node's: measured, estimated, null when it has none."""
    out: list[dict[str, Any]] = []
    for (node, key), node_rounds in rounds.items():
        distinct: dict[str, dict[str, Any]] = {}
        seen_at: dict[str, list[int]] = {}
        for seq, found in node_rounds:
            for n, f in enumerate(found):
                fid = str(f["id"]) if f.get("id") else f"\0{seq}:{n}"
                distinct[fid] = f
                seen_at.setdefault(fid, []).append(seq)
        last = {str(f["id"]) if f.get("id") else f"\0{node_rounds[-1][0]}:{n}" for n, f in enumerate(node_rounds[-1][1])}
        answered = {fid: verdicts[fid] for fid in distinct if fid in verdicts}
        fixed = [fid for fid, (_, v) in answered.items() if v.get("verdict") == "fixed"]
        out.append(
            {
                "node": node,
                "key": key,
                "rounds": len(node_rounds),
                "findings": len(distinct),
                "by_severity": _severity_counts(list(distinct.values())),
                "fixed": len(fixed),
                "came_back": sum(1 for fid in fixed if any(s > answered[fid][0] for s in seen_at[fid])),
                "rejected": sum(1 for _, v in answered.values() if v.get("verdict") == "rejected"),
                "unanswered": len(distinct) - len(answered),
                "left_open": len(last),
                "cost_usd": round(node_costs[node], 6) if node in node_costs else None,
                "cost_usd_estimated": round(node_estimates[node], 6) if node in node_estimates else None,
                "cost_unknown": node in unknown,
            }
        )
    return out


def _sum_of(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The totals of `runs`: a wave run counts as itself, not with its unit runs again."""
    tasks = [t for r in runs for t in r["tasks"]]
    return {
        "runs": len(runs),
        "tasks": sum(len(unit_tasks(r)) for r in runs),
        "cost_usd": round(sum(r["cost_usd"] for r in runs), 6),
        "cost_usd_estimated": round(sum(r["cost_usd_estimated"] for r in runs), 6),
        "cost_unknown_nodes": sum(r["cost_unknown_nodes"] for r in runs),
        "agent_cost_usd": round(sum(r["agent_cost_usd"] for r in runs), 6),
        "agent_cost_usd_estimated": round(sum(r["agent_cost_usd_estimated"] for r in runs), 6),
        "runners": _sum_runners([r["runners"] for r in runs]),
        "overcounted_attempts": sum(r["overcounted_attempts"] for r in runs),
        "duration_ms": sum(r["duration_ms"] for r in runs),
        "review_rounds": sum(len(t["review_rounds"]) for t in tasks),
        "open_findings": sum(t["open_findings"] for t in tasks),
        "tokens": _tokens(sum(r["tokens"]["total"] for r in runs), sum(r["tokens"]["cached"] for r in runs)),
    }


def build_reports(
    journals: list[EventJournal], *, repo: Path | None = None, feedback: FeedbackFile | None = None
) -> dict[str, Any]:
    """Several runs and their total row: `{runs: [...], total: {...}}`; with `feedback` the total
    row carries the aggregates over every task under `feedback`."""
    reports = [build_report(j, repo=repo, feedback=feedback) for j in journals]
    # a unit run listed with its wave run is reported under the wave run, not twice
    waves = {r["run_id"] for r in reports if "unit_runs" in r}
    nested = {u["run_id"] for r in reports for u in r.get("unit_runs", [])}
    runs = [r for r in reports if r["run_id"] not in nested or r["run_id"] in waves]
    flat = [x for r in runs for x in ([r, *r["unit_runs"]] if "unit_runs" in r else [r])]
    total = {
        **_sum_of(flat),
        "runs": len(flat),
        "failed": sum(1 for r in flat if r["outcome"] == "failed"),
        "parked": sum(1 for r in flat if r["outcome"] == "parked"),
    }
    if feedback is not None:
        total["feedback"] = summarize(_run_tasks(flat), feedback)
    return {"runs": runs, "total": total}


def _in_run(path: str | None, run_dir: Path) -> str | None:
    """`path` relative to the run directory when it lies inside it."""
    if not path:
        return None
    try:
        return Path(path).resolve().relative_to(run_dir.resolve()).as_posix()
    except ValueError:
        return path


def _agent_ranges(
    attempts: dict[str, dict[int, tuple[str, str | None, str | None, str | None]]],
    *,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """One entry per agent node and run of consecutive attempts with the same harness, model,
    effort and account: `{run_id, node, attempts: [first, last], harness, model, effort, account}`."""
    ranges: list[dict[str, Any]] = []
    for node, by_attempt in attempts.items():
        last: dict[str, Any] | None = None
        for attempt in sorted(by_attempt):
            harness, model, effort, account = by_attempt[attempt]
            route = {"harness": harness, "model": model, "effort": effort, "account": account}
            if last is not None and last["attempts"][1] == attempt - 1 and all(last[k] == v for k, v in route.items()):
                last["attempts"][1] = attempt
                continue
            last = {"node": node, "attempts": [attempt, attempt], **route}
            if run_id is not None:
                last["run_id"] = run_id
            ranges.append(last)
    return ranges


def _agent_text(a: dict[str, Any], *, run_id: str | None = None) -> str:
    """`build/implement attempts 1-2 (run <id>): claude/sonnet-medium via claude-sub`."""
    first, last = a["attempts"]
    span = f"attempt {first}" if first == last else f"attempts {first}-{last}"
    rid = a.get("run_id") or run_id
    run_part = f" (run {rid})" if rid else ""
    return f"{a['node']} {span}{run_part}: {agent_route_text(a['harness'], a['model'], a['effort'], a['account'])}"


def _node_entry() -> dict[str, Any]:
    return {"harness": None, "model": None, "requested_model": None, "account": None, "tokens": 0, "cached_tokens": 0}


def _tokens(total: int, cached: int) -> dict[str, Any]:
    """Tokens with their cached part and the cache share (cached / total, 3 decimals)."""
    return {"total": total, "cached": cached, "cache_share": round(cached / total, 3) if total else None}


def _cost_text(cost: float, unknown: int, estimated: float | None = None) -> str:
    """The measured cost, with the estimated cost (marked as such) and the count of nodes of unknown
    cost kept apart from it; a cost that is estimated as a whole shows as the estimate alone."""
    text = f"${cost:.4f}"
    if estimated:
        text = f"{text} + {estimate_text(estimated)}" if cost else estimate_text(estimated)
    return text + (f" (+{unknown} nodes of unknown cost)" if unknown else "")


def _count_text(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _runner_lines(figures: dict[str, Any]) -> list[str]:
    """The agent cost beside the runner cost, then the runner cost per target; nothing without a
    runner. `figures` is a run's report, a wave's sum or a total row."""
    runners = figures["runners"]
    if not runners["runs"] and not any(runners[k] for k in _COSTS):
        return []
    agents = _cost_text(figures["agent_cost_usd"], figures["cost_unknown_nodes"], figures["agent_cost_usd_estimated"])
    head = f"agents {agents} · runners {_cost_text(runners['cost_usd'], 0, runners['cost_usd_estimated'])}"
    if runners["runs"]:
        head += f" · {_count_text(runners['runs'], 'remote run')} · {runners['minutes']:.1f} min"
    lines = [head]
    for target, t in runners["by_target"].items():
        unknown = ", ".join(f"{t[key]} of unknown {what}" for key, what in _UNKNOWN if t[key])
        lines.append(
            f"  {target}: {_count_text(t['runs'], 'run')}{f' ({unknown})' if unknown else ''}"
            f" · {t['minutes']:.1f} min · {_cost_text(t['cost_usd'], 0, t['cost_usd_estimated'])}"
        )
    rest = runners["untargeted"]
    if runners["by_target"] and any(rest[k] >= 0.00005 for k in _COSTS):
        lines.append(f"  not split by target: {_cost_text(rest['cost_usd'], 0, rest['cost_usd_estimated'])}")
    return lines


def _tokens_text(tok: dict[str, Any]) -> str:
    share = f", {tok['cache_share']:.1%}" if tok["cache_share"] is not None else ""
    return f"tokens {tok['total']} (cached {tok['cached']}{share})"


def _route_text(node: dict[str, Any]) -> str:
    """`account:model` as `dop status` shows it; the requested model when none was reported."""
    shown = node["model"] or (f"{node['requested_model']} (requested)" if node["requested_model"] else None)
    return f"{node['account'] or node['harness']}:{shown}"


def _loop_text(d: dict[str, Any]) -> str:
    after = ", ".join(f"{k} #{n}" for k, n in d["rounds"].items())
    head = f"{d['node']}" + (f" after {after}" if after else "")
    if d["decision"] == "edge":
        body = f"{d['edge']} -> {d['target']} (#{d['count']})"
    elif d["decision"] == "loop_ended":
        body = f"loop ended: {d['reason']} -> {d['outcome']}"
    else:
        body = "clean" if d["decision"] == "clean" else "no loop decision"
    return f"{head}: {body} ({d['open_findings']} open findings)"


def _transition_text(tr: dict[str, Any] | None) -> str:
    if tr is None:
        return "—"
    text = f"{tr['event']} -> {tr['status']}"
    labels = [f"+{x}" for x in tr["labels_added"]] + [f"-{x}" for x in tr["labels_removed"]]
    if labels:
        text += f" (labels {' '.join(labels)})"
    return text + (" · written" if tr["ok"] else f" · write failed: {tr['error']}")


def render_report(report: dict[str, Any]) -> str:
    """The report as plain text."""
    head = f"Run {report['run_id']} · workflow={report['workflow']} · {report['outcome']}"
    lines = [head + f" · {format_duration(report['duration_ms'])} · {_cost_text(report['cost_usd'], report['cost_unknown_nodes'], report.get('cost_usd_estimated'))} · {_tokens_text(report['tokens'])}{overcounted_text(report['overcounted_attempts'])}"]
    lines += _runner_lines(report)
    if report["error"]:
        lines.append(f"error: {report['error']}")
    lines += [f"warning: {w}" for w in report.get("warnings", [])]
    if "sum" in report:
        s = report["sum"]
        lines.append(
            f"Wave sum · {s['runs'] - 1} unit runs · {s['tasks']} tasks · {format_duration(s['duration_ms'])}"
            f" · {_cost_text(s['cost_usd'], s['cost_unknown_nodes'], s.get('cost_usd_estimated'))}"
            f" · {_tokens_text(s['tokens'])} · {s['review_rounds']} review rounds · {s['open_findings']} open findings"
            f"{overcounted_text(s['overcounted_attempts'])}"
        )
        lines += _runner_lines(s)
    if "feedback" in report.get("sum", {}):
        lines.append(_feedback_text(report["sum"]["feedback"]))
    elif "feedback" in report:
        lines.append(_feedback_text(report["feedback"]))
    if report.get("packages") is not None:
        lines.append(f"Packages: {' | '.join(' + '.join(p) for p in report['packages'])}")
        lines += [f"  left out, parked: {e['task']} ({e['kind']}): {e['reason']}" for e in report.get("left_out", [])]
    lines += _task_lines(report)
    for unit in report.get("unit_runs", []):
        lines.append("")
        lines.append(f"Unit run of wave {report['run_id']}:")
        lines += [f"  {ln}" if ln else ln for ln in render_report(unit).splitlines()]
    return "\n".join(lines)


def _attempt_line(a: dict[str, Any], *, run_id: str) -> str:
    """One attempt line in the plain-text report: duration, status, HEAD/dirty, exec exit/cmd, paths."""
    line = (
        f"    {a['node']} attempt {a['attempt']} (run {a.get('run_id') or run_id}): "
        f"{format_duration(a['duration_ms'])} {a['status']}"
    )
    if state := head_state_text(a.get("head"), a.get("dirty")):
        line += f" · {state}"
    if a.get("exit_code") is not None:
        line += f" · exit {a['exit_code']}"
    if a.get("cmd") is not None:
        line += f" · cmd {one_line(a['cmd'])}"
    if a.get("prompt_path"):
        line += f" · {a['prompt_path']}"
    if a.get("log_path"):
        line += f" · {a['log_path']}"
    return line


def _task_lines(report: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for t in report["tasks"]:
        lines.append("")
        label = "Wave steps" if t.get("wave") else "Task"
        lines.append(f"{label} {t['task'] or '—'} · outcome {t['outcome']}")
        if t.get("package"):
            pkg = t["package"]
            where = "leads the package" if pkg["lead"] == t["task"] else f"in the package of {pkg['lead']}"
            lines.append(f"  package: {' + '.join(pkg['tasks'])} ({where}; nodes, cost and commit are the lead's)")
        if t.get("park"):
            lines.append(f"  park: {t['park']['kind']} · {t['park']['reason']}")
        cost = t["cost_usd"]
        lines.append(f"  cost {_cost_text(cost['total'], len(cost['unknown']), cost.get('estimated_total'))}")
        lines += [f"    {n}: ${c:.4f}" for n, c in cost["nodes"].items()]
        lines += [f"    {n}: {estimate_text(c)}" for n, c in cost.get("estimated", {}).items()]
        lines += [f"    {n}: unknown" for n in cost["unknown"]]
        lines.append(f"  {_tokens_text(t['tokens'])}")
        lines += [
            f"  counted too high (tokens and cost): {o['node']} attempt {', '.join(map(str, o['attempts']))}"
            " booked its resumed session's earlier attempts again"
            for o in t["overcounted"]
        ]
        lines += [
            f"    {n}: {nd['harness']} · {_route_text(nd)} · {_tokens_text(_tokens(nd['tokens'], nd['cached_tokens']))}"
            for n, nd in t["nodes"].items()
            if nd["harness"]
        ]
        dur = t["duration_ms"]
        run_id = report["run_id"]
        lines.append(f"  time {format_duration(dur['total'])}")
        lines += [_attempt_line(a, run_id=run_id) for a in dur["attempts"]]
        lines.append("  review rounds")
        for r in t["review_rounds"]:
            sev = " ".join(f"{k}={v}" for k, v in r["by_severity"].items())
            lines.append(
                f"    {r['key']} #{r['round']} {r['node']} attempt {r['attempt']} (run {r.get('run_id') or run_id}): {r['findings']} findings ({sev})"
            )
        if t.get("reviews"):
            lines.append("  findings per review node")
            lines += [f"    {_review_text(r)}" for r in t["reviews"]]
        lines.append(f"  loop state ({t['open_findings']} open findings)")
        lines += [f"    {_loop_text(d)}" for d in t["loop_decisions"]]
        lines.append(f"  criteria checked: {', '.join(t['criteria_checked']) or '—'}")
        lines.append(f"  last transition: {_transition_text(t.get('last_transition'))}")
        c = t["commit"]
        text = f"{c['sha'][:12]} {c['subject']}".rstrip() if c else "—"
        if c and c.get("landed_sha"):
            text += f" · landed {c['landed_sha'][:12]}"
        if c and c.get("size"):
            size = c["size"]
            text += f" · {size['files']} files +{size['added']} -{size['deleted']}"
        lines.append(f"  commit: {text}")
        if t.get("experiments"):
            lines.append(f"  experiments: {', '.join(f'{k}={v}' for k, v in t['experiments'].items())}")
        if t.get("records"):
            lines.append(f"  records: {', '.join(f'{k}={_record_text(v)}' for k, v in t['records'].items())}")
        if "feedback" in t:
            lines.append("  feedback:" if t["feedback"] else "  feedback: none")
            lines += [f"    {_verdict_text(v)}" for v in t["feedback"]]
    return lines


def _verdict_text(v: dict[str, Any]) -> str:
    """`defect D1 · cause agent · found by machine walk · seen by unit/review attempt 2 (low, left open)`."""
    parts = [v["outcome"] + (f" {v['defect']}" if v.get("defect") else "")]
    if v.get("cause"):
        parts.append(f"cause {v['cause']}")
    if v.get("found_by"):
        parts.append(f"found by {v['found_by']}")
    for seen in v.get("seen_by") or []:
        where = " ".join(str(x) for x in (seen.get("node"), seen.get("finding")) if x)
        attempt = f" attempt {seen['attempt']}" if seen.get("attempt") else ""
        how = ", ".join(x for x in (seen.get("severity"), "left open" if seen.get("left_open") else None) if x)
        parts.append(f"seen by {where or '?'}{attempt}" + (f" ({how})" if how else ""))
    if v.get("should_have_seen"):
        parts.append(f"should have seen: {v['should_have_seen']}")
    parts.append(f"human {_unknown_or(v.get('human_minutes'), '{:g} min')}")
    rework = [f"${v['rework_cost_usd']:.4f}"] if v.get("rework_cost_usd") is not None else []
    if v.get("rework_cost_usd_estimated") is not None:
        rework.append(estimate_text(v["rework_cost_usd_estimated"]))
    parts.append(f"rework {' + '.join(rework) or 'unknown'}")
    if v.get("follow_up_task"):
        parts.append(f"follow-up {v['follow_up_task']}")
    return " · ".join(parts)


def _unknown_or(value: float | None, fmt: str) -> str:
    return "unknown" if value is None else fmt.format(value)


def _feedback_text(f: dict[str, Any]) -> str:
    """The aggregates of a feedback summary on one line, unknown values named as unknown."""
    rate = "—" if f["escaped_defect_rate"] is None else f"{f['escaped_defect_rate']:.0%}"
    true_cost = f["true_cost_per_clean_task"]
    if true_cost is None:
        cost = "—"
    elif true_cost["cost_usd"] is None:
        estimated = true_cost["cost_usd_estimated"]
        cost = "unknown" if estimated is None else f"unknown measured + {estimate_text(estimated)}"
    else:
        cost = _cost_text(true_cost["cost_usd"], true_cost["cost_unknown_nodes"], true_cost["cost_usd_estimated"])
    return (
        f"Feedback · escaped defect rate {rate} ({f['defect_tasks']} of {f['judged']} judged tasks,"
        f" {f['unjudged']} without verdict) · human rework {_unknown_or(f['human_rework_minutes'], '{:g} min')}"
        f" ({f['human_minutes_unknown']} unknown) · true cost per clean task {cost}"
        f" ({f['clean_tasks']} clean, {f['rework_cost_unknown']} rework costs unknown)"
    )


def _review_text(r: dict[str, Any]) -> str:
    """`build/review review.findings: 5 distinct (high=1 medium=2 low=2) · fixed 3 (1 came back) ·
    rejected 1 · unanswered 1 · left open 2 · $0.4000`."""
    sev = " ".join(f"{k}={v}" for k, v in r["by_severity"].items())
    cost = []
    if r["cost_usd"] is not None:
        cost.append(f"${r['cost_usd']:.4f}")
    if r["cost_usd_estimated"] is not None:
        cost.append(estimate_text(r["cost_usd_estimated"]))
    if r["cost_unknown"]:
        cost.append("cost unknown")
    return (
        f"{r['node']} {r['key']}: {r['findings']} distinct ({sev}) · fixed {r['fixed']} "
        f"({r['came_back']} came back) · rejected {r['rejected']} · unanswered {r['unanswered']} · "
        f"left open {r['left_open']}" + "".join(f" · {c}" for c in cost)
    )


def _record_text(value: Any) -> str:
    """A recorded value on one line: `—` when the task never delivered it."""
    if value is None:
        return "—"
    return one_line(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def run_summary_note(report: dict[str, Any], task_id: str | None) -> str:
    """The board note summarizing a run for task `task_id`: run id, outcome, duration, measured cost
    (with the nodes of unknown cost), the harness, model, effort and account of each agent node per
    range of attempts, review rounds with their findings per severity, checked
    criteria, and the commit the run made or landed."""
    t = next((x for x in report["tasks"] if x["task"] == task_id), None)
    lines = [
        f"dopflow run {report['run_id']} {report['outcome']} · {format_duration(report['duration_ms'])}",
    ]
    if t is not None and t.get("park"):
        lines.append(f"parked ({t['park']['kind']}): {t['park']['reason']}")
    if t is None:
        lines.append(f"cost {_cost_text(report['cost_usd'], report['cost_unknown_nodes'], report.get('cost_usd_estimated'))}")
        return "\n".join(lines)
    cost = t["cost_usd"]
    text = f"cost {_cost_text(cost['total'], len(cost['unknown']), cost.get('estimated_total'))}"
    if cost["unknown"]:
        text += f"; unknown cost: {', '.join(cost['unknown'])}"
    too_high = sum(len(o["attempts"]) for o in t["overcounted"])
    lines.append(text + overcounted_text(too_high))
    agents = t.get("agents", [])
    run_id = report["run_id"]
    lines.append("agents:" if agents else "agents: none")
    lines += [f"- {_agent_text(a, run_id=run_id)}" for a in agents]
    rounds = t["review_rounds"]
    lines.append(f"review rounds: {len(rounds) or 'none'}")
    for r in rounds:
        sev = " ".join(f"{k}={v}" for k, v in r["by_severity"].items())
        lines.append(
            f"- {r['key']} #{r['round']} ({r['node']} attempt {r['attempt']}, run {r.get('run_id') or run_id}): {r['findings']} findings ({sev})"
        )
    lines.append(f"criteria checked: {', '.join(t['criteria_checked']) or 'none'}")
    c = t["commit"]
    if c is None:
        lines.append("commit: none")
    else:
        lines.append(f"commit: {c['sha'][:12]} {c['subject']}".rstrip())
        if c.get("landed_sha"):
            lines.append(f"landed: {c['landed_sha'][:12]}")
    return "\n".join(lines)


def render_reports(reports: dict[str, Any]) -> str:
    """Several runs as plain text: one block per run, then the total row."""
    blocks = [render_report(r) for r in reports["runs"]]
    t = reports["total"]
    total = (
        f"Total · {t['runs']} runs · {t['tasks']} tasks · {t['failed']} failed · {t['parked']} parked"
        f" · {format_duration(t['duration_ms'])} · {_cost_text(t['cost_usd'], t['cost_unknown_nodes'], t.get('cost_usd_estimated'))}"
        f" · {_tokens_text(t['tokens'])} · {t['review_rounds']} review rounds · {t['open_findings']} open findings"
        f"{overcounted_text(t['overcounted_attempts'])}"
    )
    blocks.append("\n".join([total, *_runner_lines(t)]))
    if "feedback" in t:
        blocks.append(_feedback_text(t["feedback"]))
    return "\n\n".join(blocks)
