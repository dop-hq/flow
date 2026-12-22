"""Deterministic stalled-run heartbeat (ADR-0009 Branch D).

Queries `dop status --json` and Class A `events.jsonl` timestamps, waking the PM agent only when
an active run or parked task exceeds its staleness threshold and alerting at most once per stall
state.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dopflow_pm.evidence import read_journal_events


@dataclass(frozen=True)
class StallAlert:
    """One deduplicated stall alert for an active or parked run."""

    run_id: str
    task_id: str | None
    kind: str  # "active_stalled" | "parked_stalled"
    last_event: str
    last_event_ts: str
    elapsed_minutes: float
    recommended_action: str

    def format_message(self) -> str:
        """Render a concise single-message stall alert citing Class A evidence."""
        task = f" (`{self.task_id}`)" if self.task_id else ""
        return (
            f"Stall alert ({self.kind}): `run_id={self.run_id}`{task} — "
            f"last event `{self.last_event}` at `{self.last_event_ts}` "
            f"({self.elapsed_minutes:.1f} min ago). "
            f"Recommended: `{self.recommended_action}`"
        )


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def query_dop_status(repo: Path) -> dict[str, Any]:
    """Run read-only `dop status --json` and parse its JSON payload."""
    proc = subprocess.run(
        ["dop", "status", "--json"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _latest_journal_event(runs_dir: Path, run_id: str) -> tuple[str, datetime] | None:
    events = read_journal_events(runs_dir, run_id)
    for ev in reversed(events):
        ts = _parse_iso(ev.get("ts") if isinstance(ev.get("ts"), str) else None)
        if ts is not None:
            kind = str(ev.get("kind") or ev.get("event") or "event")
            return kind, ts
    return None


def _extract_candidates(status_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize `dop status --json` payloads (scheduler, wave, or single run) into run dicts."""
    candidates: list[dict[str, Any]] = []
    if not status_payload:
        return candidates

    # Single run payload
    if isinstance(status_payload.get("run_id"), str):
        candidates.append(status_payload)

    # Scheduler / wave units mapping or list
    units = status_payload.get("units")
    if isinstance(units, dict):
        for unit_id, info in units.items():
            if isinstance(info, dict):
                entry = dict(info)
                entry.setdefault("task_id", unit_id)
                candidates.append(entry)
    elif isinstance(units, list):
        for info in units:
            if isinstance(info, dict):
                candidates.append(info)

    runs = status_payload.get("runs")
    if isinstance(runs, list):
        for info in runs:
            if isinstance(info, dict):
                candidates.append(info)

    return candidates


class HeartbeatStateStore:
    """Persists alerted stall signatures so each stall state alerts at most once."""

    def __init__(self, state_dir: Path) -> None:
        self._path = state_dir / "heartbeat_state.json"

    def load(self) -> dict[str, str]:
        """Return `{ '<kind>:<run_id>': '<last_event_ts>' }`."""
        if not self._path.is_file():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}

    def save(self, state: dict[str, str]) -> None:
        """Persist the current alerted stall map."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def check_stalled(
    *,
    status_payload: dict[str, Any],
    runs_dir: Path,
    state_dir: Path,
    staleness_minutes: float = 30.0,
    parked_staleness_minutes: float = 120.0,
    now: datetime | None = None,
) -> list[StallAlert]:
    """Deterministically detect stalled active runs or aged parked tasks.

    Alerts at most once per `(kind, run_id, last_event_ts)`. Clears previous alerts when a run
    advances or finishes so a subsequent stall at a new timestamp alerts once again.
    """
    current_time = now or datetime.now(UTC)
    store = HeartbeatStateStore(state_dir)
    previous = store.load()
    next_state: dict[str, str] = {}
    alerts: list[StallAlert] = []
    seen_keys: set[str] = set()

    for entry in _extract_candidates(status_payload):
        run_id = entry.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            continue
        status = str(entry.get("status") or "").lower()
        if status not in {"running", "parked"}:
            continue

        kind = "active_stalled" if status == "running" else "parked_stalled"
        threshold = staleness_minutes if status == "running" else parked_staleness_minutes
        key = f"{kind}:{run_id}"
        if key in seen_keys:
            continue
        seen_keys.add(key)

        latest = _latest_journal_event(runs_dir, run_id)
        if latest is not None:
            last_event, last_ts = latest
        else:
            fallback_ts = _parse_iso(
                entry.get("last_event_ts") or entry.get("updated_at") or entry.get("started_at")
            )
            if fallback_ts is None:
                continue
            last_event, last_ts = status, fallback_ts

        elapsed_min = (current_time - last_ts).total_seconds() / 60.0
        if elapsed_min < threshold:
            continue

        signature = last_ts.isoformat()
        next_state[key] = signature
        if previous.get(key) == signature:
            continue

        task_id = entry.get("task_id") or entry.get("only_task")
        recommended = f"dop tail {run_id}" if status == "running" else f"dop resume {run_id}"
        alerts.append(
            StallAlert(
                run_id=run_id,
                task_id=str(task_id) if task_id else None,
                kind=kind,
                last_event=last_event,
                last_event_ts=signature,
                elapsed_minutes=elapsed_min,
                recommended_action=recommended,
            )
        )

    store.save(next_state)
    return alerts
