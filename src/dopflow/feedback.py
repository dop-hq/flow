"""Human verdicts on runs after they ended: `feedback.jsonl`, one verdict per line, append-only.

A line links a run and a task to an outcome (`ok`, `defect`, `rework`, `reverted`), a cause, the
human minutes and the rework cost and tokens it took, and for a defect where the process could have
caught it. A later line for the same task and defect replaces the earlier one when read. An unknown
value is null, never 0, and a measured cost stays apart from an estimated one.

The file lives apart from the run directory: a verdict comes after the run ended, and the run
directory is gitignored and pruned. Its path is a setting (`--feedback`, else `$DOP_FEEDBACK`, else
`paths.feedback` of the policy, default `{repo}/docs/evaluations/feedback.jsonl`), so a project may
keep it in another repository than its code. Nothing creates the file but its first write.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dopflow.actor import Actor
from dopflow.choices import Outcome
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    RunStartedEvent,
    RunState,
    list_run_journals,
)
from dopflow.outputs import is_findings_key
from dopflow.paths import resolve_feedback_path
from dopflow.wave_view import unit_run_journals

FEEDBACK_VERSION = 1
"""The version `dop feedback` writes; a line without `v` is version 1."""

FEEDBACK_ENV = "DOP_FEEDBACK"

DEFECT_OUTCOMES = ("defect", "reverted")
"""Outcomes that count as a defect that got past the run."""


class SeenBy(BaseModel):
    """A finding that had named the defect: where a review saw it and how it ended there."""

    model_config = ConfigDict(extra="allow")

    run_id: str | None = None
    node: str | None = None
    attempt: int | None = None
    finding: str | None = None  # the finding's id in its run (`F7`); absent in lines written before ids
    severity: str | None = None
    file: str | None = None
    line: int | None = None
    left_open: bool | None = None


class SessionStatsRef(BaseModel):
    """What `--from-session` read from a session log, once: the log's path and its figures."""

    model_config = ConfigDict(extra="allow")

    path: str
    harness: str | None = None
    duration_ms: int | None = None
    tokens: int | None = None
    cost_usd: float | None = None


class FeedbackLine(BaseModel):
    """One line of `feedback.jsonl`. Fields a reader does not know are kept as they are."""

    model_config = ConfigDict(extra="allow")

    v: int = FEEDBACK_VERSION
    ts: str  # when the verdict was given: an ISO time, or a bare date in hand-written lines
    run_id: str | None = None
    task_id: str
    wave: str | None = None
    outcome: Outcome
    cause: str | None = None
    defect: str | None = None  # the defect's own short id (`D1`), so a task can have several
    found_by: str | None = None
    seen_by: list[SeenBy] = Field(default_factory=list)
    should_have_seen: str | None = None  # the node that should have caught it; null while not judged
    human_minutes: float | None = None
    rework_cost_usd: float | None = None  # measured
    rework_cost_usd_estimated: float | None = None
    rework_tokens: int | None = None
    session: SessionStatsRef | None = None
    fix_commits: list[str] = Field(default_factory=list)
    follow_up_task: str | None = None
    note: str | None = None
    actor: Actor | None = None

    @property
    def key(self) -> tuple[str, str | None]:
        """The task and defect a later line replaces this one for."""
        return self.task_id, self.defect


class FeedbackFile(BaseModel):
    """The lines of a feedback file as read: `lines` in file order, `skipped` the lines that are
    no verdict (no JSON object, or a field of the wrong type), by line number."""

    path: Path
    lines: list[FeedbackLine] = Field(default_factory=list)
    skipped: list[int] = Field(default_factory=list)

    def current(self) -> list[FeedbackLine]:
        """The verdicts that hold: per task and defect the latest line, in the order they were given."""
        latest: dict[tuple[str, str | None], FeedbackLine] = {}
        for line in self.lines:
            latest.pop(line.key, None)
            latest[line.key] = line
        return list(latest.values())

    def for_task(self, task_id: str, run_id: str | None = None) -> list[FeedbackLine]:
        """The current verdicts on `task_id`: those naming `run_id`, or no run, when one is given."""
        return [
            line
            for line in self.current()
            if line.task_id == task_id and (run_id is None or line.run_id in (None, run_id))
        ]


def feedback_path(
    flag: Path | None,
    *,
    repo: Path | None = None,
    policy_path: Path | None = None,
    project: str | None = None,
) -> Path:
    """The feedback file: `--feedback`, else `$DOP_FEEDBACK`, else the project entry's feedback file,
    else `paths.feedback` of the policy file at `policy_path` (default `{repo}/docs/evaluations/feedback.jsonl`)
    for `repo` (the current directory without one)."""
    if flag is not None:
        return flag
    env = os.environ.get(FEEDBACK_ENV)
    if env:
        return Path(env)
    return resolve_feedback_path(repo if repo is not None else Path.cwd(), policy_path, project=project)


def read_feedback(path: Path) -> FeedbackFile | None:
    """The file's verdicts, or None when it does not exist (no feedback, not an empty one)."""
    if not path.is_file():
        return None
    result = FeedbackFile(path=path)
    for number, raw in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if not raw.strip():
            continue
        try:
            result.lines.append(FeedbackLine.model_validate(json.loads(raw)))
        except (json.JSONDecodeError, ValidationError):
            result.skipped.append(number)
    return result


def append_feedback(path: Path, line: FeedbackLine) -> None:
    """Append `line`; the file and its directory are created on the first write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line.model_dump_json(exclude_none=True) + "\n")


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def summarize(tasks: list[tuple[str | None, dict[str, Any]]], feedback: FeedbackFile) -> dict[str, Any]:
    """Escaped Defect Rate, Human Rework Effort and True Cost per Clean Task over `tasks`, each a
    `(run_id, task report)` pair; a task that ran in several of the runs counts once, with the cost
    of all its runs.

    A task is judged when a current verdict names it and one of its runs (or no run), clean when all
    its current verdicts are `ok`, and a defect task when one is `defect` or `reverted`; a task
    without verdict is unjudged, never clean. Each rate comes with the counts it is built from, and
    is null when they are 0. Minutes and rework costs sum the known values, null when none is known,
    and count the unknown ones apart. The true cost per clean task is the run cost of every judged
    task plus its rework, divided by the clean tasks, measured and estimated apart, each null when
    no node and no rework had such a value.
    """
    runs: dict[str, set[str | None]] = {}
    costs: dict[str, list[dict[str, Any]]] = {}
    for run_id, task in tasks:
        task_id = task.get("task")
        if task_id is None:
            continue
        runs.setdefault(task_id, set()).add(run_id)
        costs.setdefault(task_id, []).append(task["cost_usd"])
    judged = defect = clean = 0
    minutes: list[float] = []
    minutes_unknown = 0
    rework: list[float] = []
    rework_est: list[float] = []
    rework_unknown = 0
    run_cost = run_est = 0.0
    run_unknown = run_measured = run_estimated = 0
    for task_id, task_runs in runs.items():
        verdicts = [v for v in feedback.for_task(task_id) if v.run_id is None or v.run_id in task_runs]
        if not verdicts:
            continue
        judged += 1
        outcomes = {v.outcome for v in verdicts}
        defect += bool(outcomes & set(DEFECT_OUTCOMES))
        clean += outcomes == {"ok"}
        for cost in costs[task_id]:
            run_cost += cost["total"]
            run_est += cost["estimated_total"]
            run_unknown += len(cost["unknown"])
            run_measured += len(cost["nodes"])
            run_estimated += len(cost["estimated"])
        for v in verdicts:
            if v.outcome == "ok":
                continue
            if v.human_minutes is None:
                minutes_unknown += 1
            else:
                minutes.append(v.human_minutes)
            if v.rework_cost_usd is None and v.rework_cost_usd_estimated is None:
                rework_unknown += 1
            if v.rework_cost_usd is not None:
                rework.append(v.rework_cost_usd)
            if v.rework_cost_usd_estimated is not None:
                rework_est.append(v.rework_cost_usd_estimated)
    return {
        "tasks": len(runs),
        "judged": judged,
        "unjudged": len(runs) - judged,
        "defect_tasks": defect,
        "clean_tasks": clean,
        "escaped_defect_rate": round(defect / judged, 4) if judged else None,
        "human_rework_minutes": sum(minutes) if minutes else None,
        "human_minutes_unknown": minutes_unknown,
        "rework_cost_usd": round(sum(rework), 6) if rework else None,
        "rework_cost_usd_estimated": round(sum(rework_est), 6) if rework_est else None,
        "rework_cost_unknown": rework_unknown,
        "true_cost_per_clean_task": (
            {
                "cost_usd": round((run_cost + sum(rework)) / clean, 6) if run_measured or rework else None,
                "cost_usd_estimated": (
                    round((run_est + sum(rework_est)) / clean, 6) if run_estimated or rework_est else None
                ),
                "cost_unknown_nodes": run_unknown,
                "rework_cost_unknown": rework_unknown,
            }
            if clean
            else None
        ),
    }


class FeedbackError(Exception):
    """`dop feedback` cannot name the run, task or finding it was given."""


class FeedbackTarget(BaseModel):
    """The run and task a verdict is about, and the wave run the run belongs to."""

    run_id: str
    task_id: str
    wave: str | None = None
    actor_journaled: bool = False


def _tasks_of(state: RunState) -> list[str]:
    return [*(state.unit_tasks or []), *([state.only_task] if state.only_task else [])]


def resolve_target(runs_dir: Path, ref: str, task: str | None = None) -> FeedbackTarget:
    """The run and task `ref` names: a run id (with `task` for a run of several tasks, and for a
    wave run the unit run of the wave that ran `task`), else a task id, whose latest run counts.

    Raises:
        FeedbackError: no run under `runs_dir` matches.
    """
    journals = list_run_journals(runs_dir)
    by_id = {j.run_id: j for j in journals}
    if ref in by_id:
        state = by_id[ref].reconstruct()
        if state.wave_units is not None:
            if task is None:
                raise FeedbackError(f"run {ref} is a wave run: name the task with --task <id>")
            units = [j for j in unit_run_journals(runs_dir, ref) if task in _tasks_of(j.reconstruct())]
            if not units:
                raise FeedbackError(f"no unit run of wave run {ref} ran task {task}")
            return _target(units[-1], task)
        tasks = _tasks_of(state)
        chosen = task or (tasks[0] if len(tasks) == 1 else None)
        if chosen is None:
            raise FeedbackError(f"run {ref} ran {', '.join(tasks) or 'no task'}: name one with --task <id>")
        if chosen not in tasks:
            raise FeedbackError(f"run {ref} did not run task {chosen}")
        return _target(by_id[ref], chosen)
    if task is not None and task != ref:
        raise FeedbackError(f"no run {ref} in {runs_dir}")
    for journal in reversed(journals):
        state = journal.reconstruct()
        if state.wave_units is None and ref in _tasks_of(state):
            return _target(journal, ref)
    raise FeedbackError(f"no run {ref} in {runs_dir}, and no run there ran a task {ref}")


def _target(journal: EventJournal, task_id: str) -> FeedbackTarget:
    events = journal.read_events()
    actor = any(isinstance(ev, RunStartedEvent) and ev.actor is not None for ev in events)
    return FeedbackTarget(
        run_id=journal.run_id, task_id=task_id, wave=journal.reconstruct().wave_run, actor_journaled=actor
    )


def seen_by(runs_dir: Path, target: FeedbackTarget, ref: str) -> SeenBy:
    """Where a review of the target's run (or of `<run-id>:<finding id>`) saw finding `ref`: its
    node, attempt, severity, file and line, and whether that node's last round still held it.

    Raises:
        FeedbackError: the run or the finding id is unknown.
    """
    run_id, _, finding = ref.rpartition(":")
    run_id = run_id or target.run_id
    journal = EventJournal(runs_dir / run_id)
    if not journal.events_path.is_file():
        raise FeedbackError(f"no run {run_id} in {runs_dir}")
    attempts: dict[str, int] = {}
    found: SeenBy | None = None
    last_rounds: dict[tuple[str, str], set[str]] = {}
    for ev in journal.read_events():
        if getattr(ev, "task_id", None) != target.task_id:
            continue
        if isinstance(ev, NodeStartedEvent):
            attempts[ev.node_id] = ev.attempt
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
            for key, value in ev.outputs.items():
                if not is_findings_key(key) or not isinstance(value, list):
                    continue
                ids = {str(f.get("id")) for f in value if isinstance(f, dict) and f.get("id")}
                last_rounds[(ev.node_id, key)] = ids
                for f in value:
                    if isinstance(f, dict) and f.get("id") == finding:
                        found = SeenBy(
                            run_id=run_id,
                            node=ev.node_id,
                            attempt=attempts.get(ev.node_id),
                            finding=finding,
                            severity=f.get("severity"),
                            file=f.get("file"),
                            line=f.get("line"),
                        )
                        found_key = (ev.node_id, key)
    if found is None:
        raise FeedbackError(f"run {run_id} holds no finding {finding} of task {target.task_id}")
    found.left_open = finding in last_rounds[found_key]
    return found
