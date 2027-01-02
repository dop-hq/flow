"""Residual findings collector and triage JSONL store (`dop findings`).

Collects residual review findings directly from dopflow run journals (`events.jsonl`) into one
idempotent, atomically written JSONL file for periodic triage.

Loop-backed review nodes supply their residual set through `LoopEndedEvent.open_findings` (cleared
whenever the node starts again on resume). Non-loop review nodes and aborted runs that never
reached `loop_ended` fall back to the node's latest `*.findings` output across completed and failed
attempts, excluding entries that a later `*.verdicts` output answered with `verdict: "fixed"`.

A collect also brings the records of the file up to date with their journals: the latest verdict,
and `resolved` once no run that saw a finding leaves it open. It never changes `triage`, and it
takes turns with a triage update to write the file.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dopflow.choices import FINDINGS_ENV, TriageStatus
from dopflow.journal import (
    EventJournal,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    journal_order_key,
    list_run_journals,
    run_id_time,
    without_stale_loop_ends,
)
from dopflow.outputs import is_findings_key, is_verdicts_key
from dopflow.paths import resolve_findings_path
from dopflow.wave_view import unit_run_journals

TRIAGE_STATUSES: tuple[TriageStatus, ...] = ("new", "skipped", "task", "rejected")

_WHITESPACE_RE = re.compile(r"\s+")


class FindingSource(BaseModel):
    """Where a collected finding was first observed."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    task: str | None = None
    node: str
    finding_id: str | None = None
    found_at: str


class FindingOccurrence(BaseModel):
    """One recorded sighting of a finding in a run journal."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    found_at: str


class FindingLastSeen(BaseModel):
    """Latest sighting metadata and total distinct sightings."""

    model_config = ConfigDict(extra="allow")

    run_id: str
    found_at: str
    count: int = 1


class FindingVerdict(BaseModel):
    """Optional fixing-agent verdict attached from a run's `*.verdicts` output."""

    model_config = ConfigDict(extra="allow")

    status: str
    reason: str | None = None
    node: str
    log_path: str | None = None


class TriageState(BaseModel):
    """Human triage decision kept across collector re-syncs."""

    model_config = ConfigDict(extra="allow")

    status: TriageStatus = "new"
    task: str | None = None
    reason: str | None = None
    updated_at: str | None = None


class CollectedFinding(BaseModel):
    """One line in the findings triage JSONL file."""

    model_config = ConfigDict(extra="allow")

    id: str
    dedup_key: str
    severity: str
    actionable: bool = True
    file: str = ""
    line: int | None = None
    body: str
    source: FindingSource
    last_seen: FindingLastSeen
    occurrences: list[FindingOccurrence] = Field(default_factory=list)
    verdict: FindingVerdict | None = None
    triage: TriageState = Field(default_factory=TriageState)
    resolved: bool = False
    """No run that saw the finding leaves it open."""

    @property
    def withdrawn(self) -> bool:
        """Resolved before a person triaged it, so it is not offered as new."""
        return self.resolved and self.triage.status == "new" and self.triage.updated_at is None


class CollectResult(BaseModel):
    """Outcome summary of one `dop findings collect` run."""

    added: int
    merged: int
    updated: int
    """Records already in the file whose verdict or `resolved` changed."""
    existing: int
    total: int
    runs_scanned: int
    output: str
    dry_run: bool
    warnings: list[str] = Field(default_factory=list)


def findings_path(
    explicit: Path | None,
    *,
    repo: Path | None = None,
    policy_path: Path | None = None,
    project: str | None = None,
) -> Path:
    """The findings JSONL path: `explicit`, else `$DOP_FINDINGS`, else the project entry's findings file,
    else `paths.findings` of policy."""
    if explicit is not None:
        return explicit.expanduser()
    env_value = os.environ.get(FINDINGS_ENV)
    if env_value:
        return Path(env_value).expanduser()
    return resolve_findings_path(repo if repo is not None else Path.cwd(), policy_path, project=project)


def normalize_file(file: str | None) -> str:
    """Normalize a repo-relative file path for stable deduplication."""
    if not file:
        return ""
    cleaned = file.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def normalize_body(body: str) -> str:
    """Normalize finding prose for case- and whitespace-insensitive deduplication."""
    return _WHITESPACE_RE.sub(" ", body.strip()).lower()


def make_dedup_key(file: str | None, line: int | None, body: str) -> str:
    """Deterministic SHA-256 deduplication key for `(file, line, body)`."""
    line_part = line if line is not None else 0
    payload = f"{normalize_file(file)}:{line_part}:{normalize_body(body)}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def make_finding_id(dedup_key: str, *, length: int = 8) -> str:
    """Short deterministic finding ID derived from `dedup_key`."""
    digest = dedup_key.split(":", 1)[1] if ":" in dedup_key else dedup_key
    return f"f_{digest[:length]}"


def short_node(node_id: str) -> str:
    """Last path segment of a workflow node ID (`build/review` -> `review`)."""
    return node_id.rsplit("/", 1)[-1]


def parse_severities(raw: str | None) -> set[str] | None:
    """Parse `--severity` (`all` -> None; comma-separated list -> lowercase set)."""
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned or cleaned == "all":
        return None
    parts = {part.strip() for part in cleaned.split(",") if part.strip()}
    return parts or None


def _parse_since_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 date or timestamp into a UTC `datetime`, or None if invalid."""
    raw = value.strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def select_run_journals(
    runs_dir: Path,
    run_ids: Sequence[str] | None = None,
    since: str | None = None,
) -> list[EventJournal]:
    """Select run journals to scan, oldest first.

    Args:
        runs_dir: Directory containing run subdirectories with `events.jsonl`.
        run_ids: Explicit run IDs to scan (wave runs expand to include their unit runs).
        since: Run ID or ISO-8601 timestamp lower bound (inclusive).

    Returns:
        Deduplicated list of `EventJournal` instances in chronological order.

    Raises:
        ValueError: Both `run_ids` and `since` were provided, or `since` is neither a run ID nor
            an ISO-8601 timestamp.
        FileNotFoundError: An explicit run ID does not exist under `runs_dir`.
    """
    if since is not None and run_ids:
        raise ValueError("pass run ids or --since, not both")

    if run_ids:
        selected: list[EventJournal] = []
        seen: set[str] = set()
        for rid in dict.fromkeys(run_ids):
            run_dir = runs_dir / rid
            if not (run_dir / "events.jsonl").is_file():
                raise FileNotFoundError(f"no run {rid} in {runs_dir}")
            if rid not in seen:
                seen.add(rid)
                selected.append(EventJournal(run_dir))
            for unit_journal in unit_run_journals(runs_dir, rid):
                if unit_journal.run_id not in seen:
                    seen.add(unit_journal.run_id)
                    selected.append(unit_journal)
        return selected

    journals = list_run_journals(runs_dir)
    if since is None:
        return journals

    if run_id_time(since) is not None:
        since_key = journal_order_key(runs_dir / since)
        return [j for j in journals if journal_order_key(j.run_dir) >= since_key]

    since_dt = _parse_since_timestamp(since)
    if since_dt is None:
        raise ValueError(
            f"--since {since!r} is neither a run id (e.g. 20261209-1429-9fda) nor an ISO timestamp"
        )
    filtered: list[EventJournal] = []
    for journal in journals:
        started_at, first_ts, _ = journal_order_key(journal.run_dir)
        ev_dt = _parse_since_timestamp(first_ts) if first_ts else None
        cmp_dt = ev_dt if ev_dt is not None else started_at
        if cmp_dt >= since_dt:
            filtered.append(journal)
    return filtered


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


@dataclass
class _RunFindings:
    """What one run journal says about findings."""

    open: list[tuple[str, CollectedFinding]]
    """`(node_id, finding)` for every finding the run leaves open."""
    verdicts: dict[str, FindingVerdict]
    """The latest verdict by `dedup_key`, also for findings the run no longer leaves open."""


def _dedup_key_of(finding: dict[str, Any]) -> str:
    return make_dedup_key(
        str(finding.get("file") or ""), _optional_int(finding.get("line")), str(finding.get("body") or "")
    )


def _read_run_findings(journal: EventJournal) -> _RunFindings | None:
    """The findings of one run journal, or None when it holds no event.

    Mirrors `journal.reconstruct_state` for loop state: a new `NodeStartedEvent` clears any
    earlier `LoopEndedEvent` for that `(task_id, node_id)`, and a stale `LoopEndedEvent` of an
    older attempt is left out (`without_stale_loop_ends`). Findings in `LoopEndedEvent.open_findings`
    are authoritative residual findings and are never suppressed by an earlier `verdict: "fixed"`
    claim. Fallback `*.findings` outputs (non-loop review nodes or aborted runs) exclude findings
    answered with `verdict: "fixed"` in a later event.
    """
    events = without_stale_loop_ends(journal.read_events())
    if not events:
        return None

    run_id = journal.run_id
    latest_log_path: dict[tuple[str | None, str], str] = {}
    latest_verdict: dict[tuple[str | None, str], tuple[int, FindingVerdict]] = {}
    open_loop_by_node: dict[tuple[str | None, str], tuple[int, str, list[dict[str, Any]]]] = {}
    fallback_by_node: dict[tuple[str | None, str], tuple[int, str, list[dict[str, Any]]]] = {}
    delivered: list[tuple[str | None, dict[str, Any]]] = []

    for seq, ev in enumerate(events):
        if isinstance(ev, NodeStartedEvent):
            key = (ev.task_id, ev.node_id)
            if ev.log_path and ev.node_id:
                latest_log_path[key] = str(ev.log_path)
            open_loop_by_node.pop(key, None)

        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
            key = (ev.task_id, ev.node_id)
            log_path = latest_log_path.get(key)
            for out_key, value in ev.outputs.items():
                if not isinstance(value, list):
                    continue
                if is_verdicts_key(out_key):
                    for entry in value:
                        if not isinstance(entry, dict) or "id" not in entry:
                            continue
                        fid = str(entry["id"])
                        status = str(entry.get("verdict") or "")
                        reason_raw = entry.get("reason")
                        latest_verdict[(ev.task_id, fid)] = (
                            seq,
                            FindingVerdict(
                                status=status,
                                reason=str(reason_raw) if reason_raw is not None else None,
                                node=short_node(ev.node_id),
                                log_path=log_path,
                            ),
                        )
                elif is_findings_key(out_key):
                    items = [item for item in value if isinstance(item, dict)]
                    delivered += [(ev.task_id, item) for item in items]
                    fallback_by_node[key] = (seq, ev.ts, items)

        elif isinstance(ev, LoopEndedEvent):
            key = (ev.task_id, ev.node_id)
            items = [item for item in ev.open_findings if isinstance(item, dict)]
            delivered += [(ev.task_id, item) for item in items]
            open_loop_by_node[key] = (seq, ev.ts, items)

    candidates: list[tuple[str | None, str, int, str, dict[str, Any], bool]] = []
    for (task_id, node_id), (seq, ts, items) in open_loop_by_node.items():
        for finding in items:
            candidates.append((task_id, node_id, seq, ts, finding, True))
    for (task_id, node_id), (seq, ts, items) in fallback_by_node.items():
        if (task_id, node_id) in open_loop_by_node:
            continue
        for finding in items:
            candidates.append((task_id, node_id, seq, ts, finding, False))

    collected: list[tuple[str, CollectedFinding]] = []
    for task_id, node_id, finding_seq, ts, finding, from_loop_ended in candidates:
        fid_raw = finding.get("id")
        finding_id: str | None = str(fid_raw) if fid_raw is not None else None
        verdict_entry = latest_verdict.get((task_id, finding_id)) if finding_id is not None else None
        verdict: FindingVerdict | None = None
        if verdict_entry is not None:
            v_seq, v_obj = verdict_entry
            if not from_loop_ended and v_seq > finding_seq and v_obj.status == "fixed":
                continue
            verdict = v_obj

        body = str(finding.get("body") or "")
        if not body.strip():
            continue

        file_path = normalize_file(str(finding.get("file") or ""))
        line_no = _optional_int(finding.get("line"))
        actionable = finding.get("actionable", True) is not False
        severity = str(finding.get("severity") or "").lower()
        dedup_key = _dedup_key_of(finding)
        occ = FindingOccurrence(run_id=run_id, found_at=ts)

        record = CollectedFinding(
            id=make_finding_id(dedup_key),
            dedup_key=dedup_key,
            severity=severity or "unknown",
            actionable=actionable,
            file=file_path,
            line=line_no,
            body=body,
            source=FindingSource(
                run_id=run_id,
                task=task_id,
                node=short_node(node_id),
                finding_id=finding_id,
                found_at=ts,
            ),
            last_seen=FindingLastSeen(run_id=run_id, found_at=ts, count=1),
            occurrences=[occ],
            verdict=verdict,
            triage=TriageState(),
        )
        collected.append((node_id, record))

    verdicts: dict[str, tuple[int, FindingVerdict]] = {}
    for task_id, finding in delivered:
        answer = latest_verdict.get((task_id, str(finding.get("id"))))
        dedup = _dedup_key_of(finding)
        if answer is not None and (dedup not in verdicts or answer[0] > verdicts[dedup][0]):
            verdicts[dedup] = answer
    return _RunFindings(open=collected, verdicts={k: v for k, (_, v) in verdicts.items()})


def _select_open(
    run: _RunFindings,
    *,
    severities: set[str] | None,
    nodes: set[str] | None,
) -> list[CollectedFinding]:
    """The open findings of `run` that pass the severity and node filters."""
    return [
        finding
        for node_id, finding in run.open
        if (not nodes or finding.source.node in nodes or node_id in nodes)
        and (severities is None or finding.severity in severities)
    ]


def collect_from_journal(
    journal: EventJournal,
    *,
    severities: set[str] | None,
    nodes: set[str] | None,
) -> list[CollectedFinding]:
    """Collect the findings one run journal leaves open, filtered by severity and node."""
    run = _read_run_findings(journal)
    return _select_open(run, severities=severities, nodes=nodes) if run else []


def _record_occurrences(record: CollectedFinding) -> dict[tuple[str, str], FindingOccurrence]:
    """Distinct `(run_id, found_at)` sightings for a record, seeding from source/last_seen if absent."""
    seen: dict[tuple[str, str], FindingOccurrence] = {}
    if record.occurrences:
        for occ in record.occurrences:
            seen[(occ.run_id, occ.found_at)] = occ
    else:
        for run_id, found_at in (
            (record.source.run_id, record.source.found_at),
            (record.last_seen.run_id, record.last_seen.found_at),
        ):
            if run_id or found_at:
                seen[(run_id, found_at)] = FindingOccurrence(run_id=run_id, found_at=found_at)
    return seen


def _allocate_id(dedup_key: str, used_ids: dict[str, str]) -> str:
    """Return a short ID for `dedup_key`, widening on prefix collision with a different key."""
    for length in (8, 12, 16, 64):
        candidate = make_finding_id(dedup_key, length=length)
        owner = used_ids.get(candidate)
        if owner is None or owner == dedup_key:
            used_ids[candidate] = dedup_key
            return candidate
    return make_finding_id(dedup_key, length=64)


def load_findings(path: Path) -> list[CollectedFinding]:
    """Load collected findings from a JSONL file; returns an empty list if the file does not exist."""
    if not path.is_file():
        return []
    records: list[CollectedFinding] = []
    for idx, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
            records.append(CollectedFinding.model_validate(payload))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ValueError(f"{path}:{idx}: invalid finding record: {exc}") from exc
    return records


def write_findings_atomic(path: Path, records: Sequence[CollectedFinding]) -> None:
    """Write findings JSONL atomically via same-directory temp file, fsync, and rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(rec.model_dump_json() + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Make the writers of the findings file `path` take turns, across processes and threads.

    The lock is on the directory: each write replaces the file, the directory stays, and no lock
    file is left beside it.
    """
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # released when the descriptor closes
        yield
    finally:
        os.close(fd)


def _collected_fields(records: Sequence[CollectedFinding]) -> list[dict[str, object]]:
    """What `collect` writes of each record: everything but the triage a person entered."""
    return [rec.model_dump(exclude={"triage"}) for rec in records]


def merge_collected(
    existing: Sequence[CollectedFinding],
    incoming: Iterable[CollectedFinding],
) -> tuple[list[CollectedFinding], int, int]:
    """Merge incoming findings into `existing`, preserving all triage state.

    Returns:
        `(merged_records, added_count, merged_count)` where `merged_count` counts newly recorded
        occurrences on already-existing findings.
    """
    records = [rec.model_copy(deep=True) for rec in existing]
    by_key: dict[str, CollectedFinding] = {rec.dedup_key: rec for rec in records}
    used_ids: dict[str, str] = {rec.id: rec.dedup_key for rec in records}
    occs_by_key: dict[str, dict[tuple[str, str], FindingOccurrence]] = {
        rec.dedup_key: _record_occurrences(rec) for rec in records
    }

    added = 0
    merged = 0

    for item in incoming:
        key = item.dedup_key
        occ_tuple = (item.source.run_id, item.source.found_at)
        occ_obj = FindingOccurrence(run_id=item.source.run_id, found_at=item.source.found_at)

        if key not in by_key:
            fresh = item.model_copy(deep=True)
            fresh.id = _allocate_id(key, used_ids)
            fresh.occurrences = [occ_obj]
            fresh.last_seen.count = 1
            records.append(fresh)
            by_key[key] = fresh
            occs_by_key[key] = {occ_tuple: occ_obj}
            added += 1
            continue

        target = by_key[key]
        seen = occs_by_key.setdefault(key, _record_occurrences(target))
        if occ_tuple not in seen:
            seen[occ_tuple] = occ_obj
            target.occurrences = list(seen.values())
            if item.last_seen.found_at >= target.last_seen.found_at:
                target.last_seen.run_id = item.last_seen.run_id
                target.last_seen.found_at = item.last_seen.found_at
            target.last_seen.count = max(len(seen), target.last_seen.count + 1)
            merged += 1
        elif not target.occurrences:
            target.occurrences = list(seen.values())

        if target.verdict is None and item.verdict is not None:
            target.verdict = item.verdict.model_copy(deep=True)

    return records, added, merged


def _refresh_records(
    records: Sequence[CollectedFinding],
    runs_dir: Path,
    scanned: dict[str, _RunFindings],
) -> None:
    """Set verdict and `resolved` of every record that a scanned run saw, from the runs that saw it.

    A record stays unresolved while one of those runs leaves it open. A run whose journal cannot be
    read may leave it open, so it does not resolve the record either.
    """
    runs: dict[str, _RunFindings | None] = dict(scanned)
    open_keys: dict[str, set[str]] = {}

    for record in records:
        sightings = sorted(_record_occurrences(record), key=lambda sighting: sighting[1])
        sighted = list(dict.fromkeys(run_id for run_id, _ in sightings))
        if not any(run_id in scanned for run_id in sighted):
            continue
        held = unknown = False
        latest: FindingVerdict | None = None
        for run_id in sighted:
            if run_id not in runs:
                try:
                    runs[run_id] = _read_run_findings(EventJournal(runs_dir / run_id))
                except (OSError, ValueError):
                    runs[run_id] = None
            run = runs[run_id]
            if run is None:
                unknown = True
                continue
            if run_id not in open_keys:
                open_keys[run_id] = {finding.dedup_key for _, finding in run.open}
            held = held or record.dedup_key in open_keys[run_id]
            latest = run.verdicts.get(record.dedup_key, latest)
        # The same answer given again keeps the node and log that first gave it.
        if latest is not None and (
            record.verdict is None or (record.verdict.status, record.verdict.reason) != (latest.status, latest.reason)
        ):
            record.verdict = latest.model_copy(deep=True)
        if held:
            record.resolved = False
        elif not unknown:
            record.resolved = True


def collect_into_file(
    runs_dir: Path,
    output_path: Path,
    *,
    run_ids: Sequence[str] | None = None,
    since: str | None = None,
    severities: set[str] | None = None,
    nodes: set[str] | None = None,
    dry_run: bool = False,
) -> CollectResult:
    """Scan selected journals under `runs_dir`, merge into `output_path`, and write atomically.

    The file is written when a record was added or changed, or does not exist yet. `triage` is
    written as the file holds it at that moment, so it can be updated while the journals are
    scanned. A scan during which another collect changes the file is repeated.
    """
    while True:
        journals = select_run_journals(runs_dir, run_ids=run_ids, since=since)
        existing = load_findings(output_path)
        existing_count = len(existing)

        incoming: list[CollectedFinding] = []
        warnings: list[str] = []
        scanned = 0
        read: dict[str, _RunFindings] = {}
        for journal in journals:
            try:
                run = _read_run_findings(journal)
                if run is not None:
                    read[journal.run_id] = run
                    incoming.extend(_select_open(run, severities=severities, nodes=nodes))
                scanned += 1
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                if run_ids:
                    raise
                warnings.append(f"skipped {journal.run_id}: {exc}")

        records, added, merged = merge_collected(existing, incoming)
        _refresh_records(records, runs_dir, read)
        updated = sum(
            (before.verdict, before.resolved) != (after.verdict, after.resolved)
            for before, after in zip(existing, records, strict=False)
        )
        if dry_run or (records == existing and output_path.exists()):
            break

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(output_path):
            current = load_findings(output_path)
            if _collected_fields(current) != _collected_fields(existing):
                continue
            triage = {rec.dedup_key: rec.triage for rec in current}
            for rec in records:
                rec.triage = triage.get(rec.dedup_key, rec.triage)
            write_findings_atomic(output_path, records)
        break

    return CollectResult(
        added=added,
        merged=merged,
        updated=updated,
        existing=existing_count,
        total=len(records),
        runs_scanned=scanned,
        output=str(output_path),
        dry_run=dry_run,
        warnings=warnings,
    )


def utc_now_iso() -> str:
    """Current UTC timestamp in RFC-3339 `Z` notation."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def update_triage_atomic(
    path: Path,
    identifier: str,
    *,
    status: TriageStatus,
    task: str | None = None,
    reason: str | None = None,
) -> tuple[list[CollectedFinding], CollectedFinding]:
    """Reload `path`, patch one finding's triage state, and write atomically.

    Reload and write happen under the lock `collect_into_file` writes under, so neither loses what
    the other wrote.

    Args:
        path: Path to the findings JSONL file.
        identifier: Finding `id` (e.g. `f_9a1c3e2b`) or full `dedup_key`.
        status: New triage status (`new`, `skipped`, `task`, `rejected`).
        task: Linked task ID (required when `status == "task"`).
        reason: Optional rationale (e.g. rejection reason).

    Returns:
        `(all_records, updated_record)` after writing.

    Raises:
        FileNotFoundError: `path` does not exist.
        KeyError: No finding matches `identifier`.
        ValueError: `status == "task"` without a non-empty `task`.
    """
    if status == "task" and not (task or "").strip():
        raise ValueError("triage status 'task' requires a task id")
    if not path.is_file():
        raise FileNotFoundError(f"findings file not found: {path}")

    with _locked(path):
        records = load_findings(path)
        target = next(
            (rec for rec in records if rec.dedup_key == identifier or rec.id == identifier),
            None,
        )
        if target is None:
            raise KeyError(f"finding not found: {identifier}")

        target.triage = TriageState(
            status=status,
            task=task.strip() if task and task.strip() else None,
            reason=reason.strip() if reason and reason.strip() else None,
            updated_at=utc_now_iso(),
        )
        write_findings_atomic(path, records)
        return records, target
