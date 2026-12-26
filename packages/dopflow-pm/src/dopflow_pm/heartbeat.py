"""Deterministic stalled-run heartbeat (ADR-0009 Branch D).

Reads which runs a live process holds and the journal events of every run. It tells once that a run
is parked, raises one stall alarm when a run stays parked, and one when a running run journals
nothing, each past its staleness threshold.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from dopflow_pm.runs import RunSummary, Scheduling, latest_runs, parse_ts
from dopflow_pm.spool import atomic_write, locked

AlertKind = Literal["active_stalled", "parked", "parked_stalled"]
Recommend = Callable[[RunSummary, AlertKind], tuple[str, str | None]]
"""The command an alert recommends, and the proposal id a `Go` executes it by (None for none)."""


@dataclass(frozen=True)
class StallAlert:
    """One deduplicated alert: a run is parked, stays parked, or runs without journaling."""

    run_id: str
    task_id: str | None
    kind: AlertKind
    last_event: str
    last_event_ts: str
    elapsed_minutes: float
    recommended_action: str = ""
    proposal_id: str | None = None

    @property
    def key(self) -> str:
        """The key `HeartbeatStateStore` remembers this alert by."""
        return f"{self.kind}:{self.run_id}"

    def format_message(self) -> str:
        """Render a concise single-message stall alert citing Class A evidence."""
        task = f" (`{self.task_id}`)" if self.task_id else ""
        go = f" (reply `Go {self.proposal_id}`)" if self.proposal_id else ""
        return (
            f"Stall alert ({self.kind}): `run_id={self.run_id}`{task} — "
            f"last event `{self.last_event}` at `{self.last_event_ts}` "
            f"({self.elapsed_minutes:.1f} min ago). "
            f"Recommended: `{self.recommended_action}`{go}"
        )


class HeartbeatStateStore:
    """Persists alerted stall signatures so each stall state alerts at most once."""

    def __init__(self, state_dir: Path) -> None:
        self._path = state_dir / "heartbeat_state.json"
        self._lock_path = state_dir / "heartbeat.lock"

    def locked(self) -> AbstractContextManager[None]:
        """Hold the state against a second heartbeat."""
        return locked(self._lock_path)

    def load(self) -> dict[str, str]:
        """Return `{ '<kind>:<run_id>': '<last_event_ts>' }`."""
        if not self._path.is_file():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}

    def save(self, state: Mapping[str, str]) -> None:
        """Persist the current alerted stall map."""
        text = json.dumps(dict(state), indent=2, sort_keys=True) + "\n"
        atomic_write(self._path, text.encode("utf-8"))

    def forget(self, key: str) -> None:
        """Drop the alert `key`, so the next check raises it again."""
        with self.locked():
            state = self.load()
            if state.pop(key, None) is not None:
                self.save(state)


def check_stalled(
    *,
    runs: Mapping[str, RunSummary],
    scheduling: Scheduling,
    state_dir: Path,
    recommend: Recommend,
    staleness_minutes: float = 30.0,
    parked_staleness_minutes: float = 120.0,
    now: datetime | None = None,
) -> list[StallAlert]:
    """Deterministically detect parked runs and stalled running or parked runs.

    - `parked`: an unfinished run that no live process holds, as soon as it is seen.
    - `parked_stalled`: such a run, or one whose task parked, `parked_staleness_minutes` after its
      last event.
    - `active_stalled`: a running run (or a live wave that runs no unit) `staleness_minutes` after
      its last event, or after the account reset it waits for.

    A `step_silent` event is not a last event here (`RunSummary.last_event_ts`).

    Parked runs that a later run of the same task supersedes raise nothing, and a unit run of an
    interrupted wave is reported by its wave. Each alert is raised once per
    `(kind, run_id, last_event_ts)`.
    """
    current_time = now or datetime.now(UTC)
    store = HeartbeatStateStore(state_dir)
    latest = latest_runs(runs)
    alerts: list[StallAlert] = []
    with store.locked():
        previous = store.load()
        next_state: dict[str, str] = {}
        for run in sorted(runs.values(), key=lambda r: (r.started_at, r.run_id)):
            last_ts = parse_ts(run.last_event_ts)
            if last_ts is None:
                continue
            elapsed = (current_time - last_ts).total_seconds() / 60.0
            signature = last_ts.isoformat()
            due: list[tuple[AlertKind, float]] = []
            if _is_active(run, scheduling):
                since = last_ts
                if run.resets_at:
                    since = max(since, datetime.fromtimestamp(run.resets_at, UTC))
                if (current_time - since).total_seconds() / 60.0 >= staleness_minutes:
                    due.append(("active_stalled", elapsed))
            elif run.run_id in latest and not scheduling.holds(run.run_id) and not _wave_speaks_for(run, runs, scheduling):
                stale = elapsed >= parked_staleness_minutes
                if run.state == "interrupted":
                    due.append(("parked", elapsed))
                if stale and run.state in ("interrupted", "parked"):
                    due.append(("parked_stalled", elapsed))
            for kind, minutes in due:
                key = f"{kind}:{run.run_id}"
                next_state[key] = signature
                # a run first seen long after it parked raises the stall alarm alone
                if previous.get(key) == signature or (kind == "parked" and len(due) > 1):
                    continue
                command, proposal_id = ("", None) if kind == "parked" else recommend(run, kind)
                alerts.append(
                    StallAlert(
                        run_id=run.run_id,
                        task_id=run.task_id,
                        kind=kind,
                        last_event=run.last_event,
                        last_event_ts=signature,
                        elapsed_minutes=minutes,
                        recommended_action=command,
                        proposal_id=proposal_id,
                    )
                )
        store.save(next_state)
    return alerts


def _is_active(run: RunSummary, scheduling: Scheduling) -> bool:
    if run.run_id == scheduling.wave:
        return not scheduling.running and not scheduling.waiting
    return run.run_id in scheduling.running


def _wave_speaks_for(run: RunSummary, runs: Mapping[str, RunSummary], scheduling: Scheduling) -> bool:
    """Whether `run` is a unit run of a wave that is itself parked."""
    wave = runs.get(run.wave_run) if run.wave_run else None
    return wave is not None and wave.state == "interrupted" and not scheduling.holds(wave.run_id)
