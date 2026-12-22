"""`dop audit <rev>`: the run that made a commit, read from the commit's trailers and the run's journal.

A commit a dopflow workflow made names its task and run in one `Dopflow:` trailer,
`Dopflow: <task id> | <run id> | <anything>`, when the workflow's commit module adds it. A commit
without a `Dopflow` trailer is looked up in the journals instead: the oldest run with a node that moved the lane's HEAD (commit, rebase) or the
base HEAD (merge) to it. Run journals stay on the machine that ran them, so the lookup finds only runs
under the given runs directory. Reads with `git log` and from the runs directory only.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dopflow.feedback import FeedbackFile
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    PolicyChangedEvent,
    ResumeChangesAcceptedEvent,
    ResumeConfigChangedEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    WorkflowChangedEvent,
    format_event,
    list_run_journals,
    parse_event,
    run_id_time,
)
from dopflow.report import build_report, render_report

TRAILER = "Dopflow"


class AuditError(Exception):
    """The commit cannot be read, or no run under the runs directory made it."""


@dataclass(frozen=True)
class AuditTarget:
    sha: str
    run_id: str
    task_id: str | None  # the commit's task, or its package's lead
    found_by: str  # "trailer" or "journal"
    task_ids: tuple[str, ...] = ()  # every task the commit names: a package's tasks, else the one task


def _commit(repo: Path, rev: str) -> tuple[str, dict[str, str]]:
    """The full sha of `rev` and its trailers (`key: value`; the last value of a key counts)."""
    cmd = ["git", "-C", str(repo), "log", "-1", "--format=%H%n%(trailers:only,unfold)", "--end-of-options", rev, "--"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30).stdout
    except subprocess.CalledProcessError as exc:
        raise AuditError(f"git cannot read commit {rev}: {exc.stderr.strip() or exc}") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise AuditError(f"git cannot read commit {rev}: {exc}") from None
    sha, *lines = out.splitlines()
    trailers: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition(":")
        if sep:
            trailers[key.strip()] = value.strip()
    return sha.strip(), trailers


def _parse_trailer(value: str) -> tuple[list[str], str]:
    """The task IDs and run id of a `Dopflow:` trailer's value `<task ids> | <run id> | <anything>`.
    The first field holds one task ID, or the IDs of a package's tasks separated by commas or
    spaces, lead first; an empty field is no task."""
    tasks, _, rest = value.partition("|")
    run, _, _ = rest.partition("|")
    return tasks.replace(",", " ").split(), run.strip()


def _package_of(runs_dir: Path, run_id: str, task_id: str | None) -> tuple[str, ...]:
    """The tasks of the package of the run `run_id` that holds `task_id`, lead first; the task alone
    when it is in no package of several tasks."""
    if task_id is None:
        return ()
    packages = EventJournal(runs_dir / run_id).reconstruct().packages or []
    return tuple(next((p for p in packages if task_id in p), [task_id]))


def _journaled_by(runs_dir: Path, sha: str) -> tuple[str, str | None] | None:
    """The run and task that made `sha`: the oldest run with a node that moved the lane's HEAD
    (commit, rebase) or the base HEAD (merge) to it. A node journals `head`/`base_head` only when it
    moved them, so a later run that merely starts from `sha` does not match."""
    for journal in list_run_journals(runs_dir):
        for ev in journal.read_events():
            if isinstance(ev, NodeCompletedEvent) and sha in (ev.head, ev.base_head):
                return journal.run_id, ev.task_id
    return None


def find_audit_target(repo: Path, rev: str, runs_dir: Path) -> AuditTarget:
    """The run that made commit `rev`: by its `Dopflow` trailer, else by the journals."""
    sha, trailers = _commit(repo, rev)
    if TRAILER in trailers:
        named, run_id = _parse_trailer(trailers[TRAILER])
        task_id = named[0] if named else None
        # the trailer comes from whoever wrote the commit: only a run id names a directory to read
        inside = bool(run_id) and (runs_dir / run_id).resolve().is_relative_to(runs_dir.resolve())
        if run_id_time(run_id) is None or not inside:
            raise AuditError(
                f"commit {sha[:12]} has a {TRAILER} trailer whose second field is no run id: {run_id!r}"
            )
        if not (runs_dir / run_id / "events.jsonl").is_file():
            raise AuditError(
                f"commit {sha[:12]} names run {run_id} ({TRAILER} trailer), which is not in {runs_dir}: "
                "run journals stay on the machine that ran them"
            )
        return AuditTarget(sha, run_id, task_id, "trailer", tuple(named) or _package_of(runs_dir, run_id, task_id))
    hit = _journaled_by(runs_dir, sha)
    if hit is None:
        raise AuditError(f"commit {sha[:12]} has no {TRAILER} trailer and no run in {runs_dir} journaled it")
    run_id, task_id = hit
    return AuditTarget(sha, run_id, task_id, "journal", _package_of(runs_dir, run_id, task_id))


def _task_events(events: list[JournalEvent], task_ids: Collection[str] | None) -> list[JournalEvent]:
    """The run's start, end, configuration change and acceptance events, and every event of the
    tasks in `task_ids` (all events without a task)."""
    if not task_ids:
        return events
    run_level = (
        RunStartedEvent,
        RunCompletedEvent,
        RunClosedEvent,
        WorkflowChangedEvent,
        PolicyChangedEvent,
        ResumeConfigChangedEvent,
        ResumeChangesAcceptedEvent,
    )
    return [ev for ev in events if isinstance(ev, run_level) or getattr(ev, "task_id", None) in task_ids]


def build_audit(
    target: AuditTarget, *, runs_dir: Path, repo: Path, feedback: FeedbackFile | None = None
) -> dict[str, Any]:
    """`{commit, run_id, wave_run, task, found_by, report, events}`: the run's report narrowed to the
    commit's task, and the task's journal events in order. `wave_run` is the wave run a unit run
    belongs to, else null."""
    journal = EventJournal(runs_dir / target.run_id)
    report = build_report(journal, repo=repo, feedback=feedback)
    # a commit of a package names all its tasks: they share the lead's nodes, and each keeps its own board entries
    named = set(target.task_ids) | ({target.task_id} if target.task_id is not None else set())
    if target.task_id is not None:
        report = {**report, "tasks": [t for t in report["tasks"] if t["task"] in named]}
    events = _task_events(journal.read_events(), named)
    return {
        "commit": target.sha,
        "run_id": target.run_id,
        "wave_run": journal.reconstruct().wave_run,
        "task": target.task_id,
        "tasks": list(target.task_ids) if len(target.task_ids) > 1 else None,
        "found_by": target.found_by,
        "report": report,
        "events": [ev.model_dump(mode="json", exclude_none=True) for ev in events],
    }


def render_audit(audit: dict[str, Any], *, runs_dir: Path) -> str:
    """The audit as plain text: the commit, the narrowed report, then the task's journal as
    `dop run --log` prints it, with the task's meta as JSON under each `run_started`."""
    task = ", ".join(audit["tasks"]) if audit.get("tasks") else audit["task"] or "—"
    wave = f" (unit run of wave run {audit['wave_run']})" if audit.get("wave_run") else ""
    head = f"Commit {audit['commit']} · run {audit['run_id']}{wave} · task {task} (by {audit['found_by']} lookup)"
    lines: list[str] = []
    for ev in audit["events"]:
        lines.append(format_event(parse_event(ev), runs_dir=runs_dir, run_id=audit["run_id"]))
        given = ev.get("task") if ev["event"] == "run_started" else None
        if given and given.get("meta"):
            lines.append(f"  meta of {given['id']}: {json.dumps(given['meta'], ensure_ascii=False)}")
    return "\n\n".join([head, render_report(audit["report"]), "Journal:\n" + "\n".join(lines)])


@dataclass(frozen=True)
class AttemptRef:
    run_id: str
    task_id: str | None
    node: str
    attempt: int


def parse_attempt_ref(ref: str) -> AttemptRef | None:
    """`<run>/<task>/<node>#<attempt>` or `<run>/<node>#<attempt>` (a task-less run) as an
    `AttemptRef`; None for anything else, such as a commit revision."""
    head, sep, number = ref.rpartition("#")
    parts = head.split("/")
    if not sep or not number.isdigit() or len(parts) not in (2, 3) or not all(parts):
        return None
    if run_id_time(parts[0]) is None:
        return None
    task = parts[1] if len(parts) == 3 else None
    return AttemptRef(parts[0], task, parts[-1], int(number))


def attempt_audit(ref: AttemptRef, runs_dir: Path) -> dict[str, Any]:
    """`{ref, run_id, task, node, attempt, outcome, error, outputs}`: the declared outputs one node
    attempt delivered, as its terminal journal event holds them. A parked, failed or uncommitted run
    answers too. The journal sits under `runs_dir`, outside the worktree the run started from.

    Raises:
        AuditError: no such run, or no finished attempt of that node in it.
    """
    run_dir = runs_dir / ref.run_id
    if not run_dir.resolve().is_relative_to(runs_dir.resolve()) or not (run_dir / "events.jsonl").is_file():
        raise AuditError(f"no run {ref.run_id} in {runs_dir}: run journals stay on the machine that ran them")
    current: dict[tuple[str, str | None], int] = {}
    for ev in EventJournal(run_dir).read_events():
        if isinstance(ev, NodeStartedEvent):
            current[(ev.node_id, ev.task_id)] = ev.attempt
        elif isinstance(ev, (NodeCompletedEvent, NodeFailedEvent)):
            number = current.get((ev.node_id, ev.task_id))
            if ev.task_id == ref.task_id and ev.node_id.rsplit("/", 1)[-1] == ref.node and number == ref.attempt:
                return {
                    "ref": f"{ref.run_id}/{ref.task_id + '/' if ref.task_id else ''}{ref.node}#{ref.attempt}",
                    "run_id": ref.run_id,
                    "task": ref.task_id,
                    "node": ref.node,
                    "attempt": ref.attempt,
                    "outcome": "failed" if isinstance(ev, NodeFailedEvent) else "completed",
                    "error": ev.error if isinstance(ev, NodeFailedEvent) else None,
                    "outputs": ev.outputs,
                }
    raise AuditError(f"run {ref.run_id} has no finished attempt {ref.node}#{ref.attempt} for task {ref.task_id or '-'}")


def render_attempt_audit(data: dict[str, Any]) -> str:
    """The attempt's header and each declared output in full: text as it is, anything else as JSON."""
    lines = [f"Attempt {data['ref']} · {data['outcome']}" + (f": {data['error']}" if data["error"] else "")]
    if not data["outputs"]:
        lines.append("(no declared outputs)")
    for key, value in data["outputs"].items():
        body = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        lines.append(f"\n## {key}\n{body}")
    return "\n".join(lines)
