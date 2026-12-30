"""`dop audit <rev>`: the run that made a commit, read from the commit's trailers and the run's journal.

A commit a dopflow workflow made names its task and run in one `Dopflow:` trailer,
`Dopflow: <task id> | <run id> | <anything>`, when the workflow's commit module adds it. A commit
without a `Dopflow` trailer is looked up in the journals instead: the oldest run with a node that moved the lane's HEAD (commit, rebase) or the
base HEAD (merge) to it. Run journals stay on the machine that ran them, so the lookup finds only runs
under the given runs directory. A revision range `a..b` gives the evidence of every commit in it.
Reads with git and from the runs directory only.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from dopflow.diff_command import code_span
from dopflow.feedback import FeedbackFile
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeSkippedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    PolicyChangedEvent,
    ResumeChangesAcceptedEvent,
    ResumeConfigChangedEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SourceFile,
    WorkflowChangedEvent,
    format_event,
    list_run_journals,
    parse_event,
    run_id_time,
)
from dopflow.outputs import is_findings_key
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
    return sha.strip(), _trailers(lines)


def _trailers(lines: list[str]) -> dict[str, str]:
    trailers: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition(":")
        if sep:
            trailers[key.strip()] = value.strip()
    return trailers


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
    return _target(sha, trailers, runs_dir, lambda: _journaled_by(runs_dir, sha))


def _target(
    sha: str, trailers: dict[str, str], runs_dir: Path, lookup: Callable[[], tuple[str, str | None] | None]
) -> AuditTarget:
    """The run that made the commit `sha` with `trailers`; `lookup` searches the journals for it."""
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
    hit = lookup()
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


def is_range(repo: Path, rev: str) -> bool:
    """Whether `rev` is a revision range: it holds `..` and git reads it as no single revision
    (`HEAD^{/fix..this}` is one)."""
    if ".." not in rev:
        return False
    cmd = ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "--end-of-options", rev]
    try:
        return subprocess.run(cmd, capture_output=True, check=False, timeout=30).returncode != 0
    except (OSError, subprocess.SubprocessError) as exc:
        raise AuditError(f"git cannot read range {rev}: {exc}") from None


def _range_commits(repo: Path, rev: str) -> list[tuple[str, str, dict[str, str]]]:
    """The sha, subject and trailers of every commit in the range `rev`, oldest first by commit date, parents
    before children."""
    if "..." in rev:
        raise AuditError(f"{rev}: a...b is not supported, give a range a..b: the commits of b that a does not hold")
    cmd = [
        "git", "-C", str(repo), "log", "--date-order", "--reverse", "--no-show-signature", "--encoding=UTF-8",
        "--format=%H%x00%s%x00%(trailers:only,unfold)%x00", "--end-of-options", rev, "--",
    ]
    try:
        out = subprocess.run(
            cmd, capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=120
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise AuditError(f"git cannot read range {rev}: {exc.stderr.strip() or exc}") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise AuditError(f"git cannot read range {rev}: {exc}") from None
    fields = out.split("\0")
    return [
        (fields[i].strip(), fields[i + 1], _trailers(fields[i + 2].splitlines()))
        for i in range(0, len(fields) - 2, 3)
    ]


def _journal_index(runs_dir: Path) -> tuple[dict[str, tuple[str, str | None]], list[str]]:
    """`_journaled_by` for every commit at once, and the runs whose journal cannot be read."""
    index: dict[str, tuple[str, str | None]] = {}
    unreadable: list[str] = []
    for journal in list_run_journals(runs_dir):
        try:
            events = journal.read_events()
        except (OSError, ValueError):
            unreadable.append(journal.run_id)
            continue
        for ev in events:
            if isinstance(ev, NodeCompletedEvent):
                for head in (ev.head, ev.base_head):
                    if head is not None:
                        index.setdefault(head, (journal.run_id, ev.task_id))
    return index, unreadable


def build_range_audit(
    repo: Path, rev: str, *, runs_dir: Path, feedback: FeedbackFile | None = None
) -> list[dict[str, Any]]:
    """One object per commit of the range `rev`, oldest first: what `build_audit` returns plus
    `subject`, or `{commit, subject, reason}` for a commit whose run journal is not found or read.

    Raises:
        AuditError: git cannot read the range.
    """
    commits = _range_commits(repo, rev)
    cached: tuple[dict[str, tuple[str, str | None]], list[str]] | None = None

    def lookup(sha: str) -> tuple[str, str | None] | None:
        nonlocal cached
        if cached is None:
            cached = _journal_index(runs_dir)
        index, unreadable = cached
        if sha not in index and unreadable:
            raise AuditError(
                f"commit {sha[:12]} has no {TRAILER} trailer, no readable run journaled it, and "
                f"these run journals cannot be read: {', '.join(unreadable)}"
            )
        return index.get(sha)

    audits: list[dict[str, Any]] = []
    for sha, subject, trailers in commits:
        try:
            target = _target(sha, trailers, runs_dir, partial(lookup, sha))
            data = build_audit(target, runs_dir=runs_dir, repo=repo, feedback=feedback)
        except AuditError as exc:
            audits.append({"commit": sha, "subject": subject, "reason": str(exc)})
        except (OSError, ValueError) as exc:
            reason = f"the run journal of commit {sha[:12]} ({trailers.get(TRAILER, 'found by journal')}) cannot be read: {exc}"
            audits.append({"commit": sha, "subject": subject, "reason": reason})
        else:
            audits.append({"commit": sha, "subject": subject, **data})
    return audits


_LINE_BREAKS = re.compile("[\t\n\x0b\x0c\r\x1c-\x1e\x85\u2028\u2029]+")


def _quoted(value: Any) -> str:
    """Outside text as a code span on one line: nothing in it reads as Markdown or steers a terminal."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = _LINE_BREAKS.sub(" ", text.encode("utf-8", "replace").decode("utf-8"))
    return code_span(text) if text.strip() else "—"


def render_range_audit(rev: str, audits: list[dict[str, Any]]) -> str:
    """The range as Markdown, one section per commit."""
    if not audits:
        return f"The range {_quoted(rev)} holds no commit."
    missing = sum("reason" in a for a in audits)
    count = f"{len(audits)} commit{'s' if len(audits) != 1 else ''}, oldest first"
    if missing:
        count += f"; {missing} without a run journal"
    lines = [f"# Audit of {_quoted(rev)}", "", f"{count}."]
    for audit in audits:
        lines += ["", f"## {_quoted(audit['commit'][:12])} {_quoted(audit['subject'])}", ""]
        lines.append(f"- Commit: {_quoted(audit['commit'])}")
        if "reason" in audit:
            lines.append(f"- No run journal: {_quoted(audit['reason'])}")
        else:
            lines += _render_evidence(audit)
    return "\n".join(lines)


def _source(source: SourceFile | None) -> str:
    return f"{_quoted(source.path)}, sha256 {_quoted(source.sha256)}" if source else "none journaled"


def _render_evidence(audit: dict[str, Any]) -> list[str]:
    events = [parse_event(ev) for ev in audit["events"]]
    tasks = audit["tasks"] or ([audit["task"]] if audit["task"] else [])
    wave = f" (unit run of wave run {_quoted(audit['wave_run'])})" if audit["wave_run"] else ""
    lines = [
        f"- Run: {_quoted(audit['run_id'])}{wave}, found by {audit['found_by']} lookup",
        f"- Task: {', '.join(map(_quoted, tasks)) or 'none named'}",
    ]
    starts = [ev for ev in events if isinstance(ev, RunStartedEvent)]
    given = [ev.task for ev in starts if ev.task is not None and (not tasks or ev.task.id in tasks)]
    metas = dict.fromkeys((t.id, json.dumps(t.meta, ensure_ascii=False)) for t in given)
    lines += [f"- Task meta of {_quoted(task_id)}: {_quoted(meta)}" for task_id, meta in metas]
    lines += [f"- Task meta of {_quoted(t)}: not journaled" for t in tasks if t not in {g.id for g in given}]

    lines += ["", "### Run configuration", ""]
    configs: list[str] = []
    for ev in starts:
        code = ""
        if ev.dopflow_commit:
            code = f" (commit {_quoted(ev.dopflow_commit)}{', uncommitted changes' if ev.dopflow_dirty else ''})"
        config = (
            f"workflow {_quoted(ev.workflow)}: {_source(ev.workflow_file)}; policy: {_source(ev.policy_file)}; "
            f"dopflow {_quoted(ev.dopflow_version or 'unknown')}{code}"
        )
        if not configs or configs[-1] != config:
            configs.append(config)
    lines += [f"- {c}" for c in configs] or ["- none journaled"]

    lines += ["", "### Gate and review results", ""]
    lines += _render_results(events) or ["- none journaled"]

    lines += ["", "### Configuration changes and acceptances", ""]
    changes = [
        f"- {_quoted(ev.ts)}: {_quoted(format_event(ev).split(' ', 2)[2].strip())}"
        for ev in events
        if isinstance(
            ev, (WorkflowChangedEvent, PolicyChangedEvent, ResumeConfigChangedEvent, ResumeChangesAcceptedEvent)
        )
    ]
    return lines + (changes or ["- none journaled"])


def _render_results(events: list[JournalEvent]) -> list[str]:
    """Every finished or parked attempt of an `exec` node (a gate), every attempt that delivered
    findings or criteria (a review) or failed, each skipped node and each loop that ran out."""
    started: dict[tuple[str, str | None], NodeStartedEvent] = {}
    lines: list[str] = []
    for ev in events:
        if isinstance(ev, NodeStartedEvent):
            started[(ev.node_id, ev.task_id)] = ev
            continue
        # an exec attempt that parks on its exit code ends in `node_waiting`, not `node_failed`
        if not isinstance(
            ev, (NodeCompletedEvent, NodeFailedEvent, NodeWaitingEvent, NodeSkippedEvent, LoopEndedEvent)
        ) or (isinstance(ev, NodeWaitingEvent) and ev.exit_code is None):
            continue
        task = f" for {_quoted(ev.task_id)}" if ev.task_id else ""
        node = f"- {_quoted(ev.node_id)}"
        if isinstance(ev, NodeSkippedEvent):
            lines.append(f"{node}{task}: skipped: {_quoted(ev.reason)}")
            continue
        if isinstance(ev, LoopEndedEvent):
            lines.append(
                f"{node} attempt {ev.attempt}{task}: loop ended ({_quoted(ev.reason)} -> {_quoted(ev.outcome)}), "
                f"{len(ev.open_findings)} open findings"
            )
            continue
        start = started.get((ev.node_id, ev.task_id))
        attempt = f"{node} attempt {start.attempt if start else '?'}{task}"
        if isinstance(ev, NodeWaitingEvent):
            cmd = f", cmd {_quoted(ev.cmd)}" if ev.cmd is not None else ""
            lines.append(f"{attempt}: parked, exit {ev.exit_code}{cmd}, reason {_quoted(ev.reason)}")
            continue
        failed = isinstance(ev, NodeFailedEvent)
        findings = [(k, v) for k, v in ev.outputs.items() if is_findings_key(k) and isinstance(v, list)]
        criteria = ev.outputs.get("review.criteria")
        gate = start is not None and start.node_type == "exec"
        if not (gate or failed or findings or isinstance(criteria, list)):
            continue
        result = f"{attempt}: {'failed' if failed else 'completed'}"
        if ev.exit_code is not None:
            result += f", exit {ev.exit_code}"
        if ev.cmd is not None:
            result += f", cmd {_quoted(ev.cmd)}"
        if isinstance(ev, NodeFailedEvent):
            result += f", error {_quoted(ev.error)}"
        lines.append(result)
        for key, items in findings:
            lines.append(f"  - {_quoted(key)}: {len(items)} finding{'s' if len(items) != 1 else ''}")
            for f in (f for f in items if isinstance(f, dict)):
                where = f"{f.get('file')}:{f['line']}" if f.get("line") is not None else f.get("file")
                parts = [_quoted(f[k]) for k in ("id", "severity") if f.get(k)]
                parts += [_quoted(where)] if where else []
                lines.append(f"    - {' '.join(parts)}: {_quoted(f.get('body') or '')}")
        for c in criteria if isinstance(criteria, list) else []:
            if isinstance(c, dict):
                of = f" of {_quoted(c['task'])}" if c.get("task") else ""
                evidence = f": {_quoted(c['evidence'])}" if c.get("evidence") else ""
                met = "met" if c.get("met") else "not met"
                item = f"{c.get('kind')} #{c.get('index')}"
                lines.append(f"  - {_quoted(item)} {met}{of}{evidence}")
    return lines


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
