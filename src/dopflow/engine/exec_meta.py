"""What the command of an `exec` node reports in `$DOP_EXEC_META_FILE`: its cost and its remote runs.

The command writes the file, so its content is untrusted: the file and the number of runs are
bounded, a run with a field of the wrong kind or out of range is left out, and names lose their
unprintable characters. A run that is left out keeps its estimate an estimate. A symbolic link is
not followed. Nothing in the file fails the node."""

from __future__ import annotations

import json
import math
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeGuard

from dopflow.journal import RemoteRun
from dopflow.terminal import printable

EXEC_META_FILE_ENV = "DOP_EXEC_META_FILE"

MAX_BYTES = 1_000_000
MAX_RUNS = 500
MAX_NAME_CHARS = 200
MAX_NUMBER = 1e12  # far above any cost or duration, and no sum of such numbers overflows


@dataclass(frozen=True)
class ExecReport:
    cost_usd: float | None = None
    """The command's runner total: the file's `cost_usd`, else the sum of the costs of its runs."""
    runs: list[RemoteRun] | None = None
    unlisted_estimated_usd: float | None = None
    """The part of `cost_usd` that runs `runs` leaves out marked as estimated."""


def read_exec_report(path: Path) -> ExecReport:
    """What the file at `path` reports; empty for no file and for one that is no JSON object of at
    most `MAX_BYTES`."""
    data = _load(path)
    if data is None:
        return ExecReport()
    listed = data.get("runs")
    parsed = [(entry, _remote_run(entry)) for entry in (listed if isinstance(listed, list) else [])]
    runs = [run for _, run in parsed if run is not None]
    raw = data.get("cost_usd")
    cost = float(raw) if _number(raw) else None
    left_out: list[float] = []
    if cost is not None:  # the file's total holds what a malformed entry cost, too
        left_out = [c for entry, run in parsed if run is None and (c := _estimate(entry)) is not None]
    elif costs := [r.cost_usd for r in runs if r.cost_usd is not None]:
        cost = sum(costs)
    return _report(cost, runs, left_out)


_ROUNDED_AWAY_USD = 0.00005  # matches journal.cost_parts


def combine_reports(reports: list[ExecReport]) -> ExecReport:
    """The reports of the calls of one attempt as one: their costs add up, duplicate `run_id`s
    reported again by a retry count once, each call's estimated part settles against its own total,
    and the combined runs stay within `MAX_RUNS`."""
    non_empty = [r for r in reports if r.cost_usd is not None or r.runs or r.unlisted_estimated_usd is not None]
    if not non_empty:
        return ExecReport()
    if len(non_empty) == 1:
        r = non_empty[0]
        return _report(
            r.cost_usd,
            list(r.runs or []),
            [r.unlisted_estimated_usd] if r.unlisted_estimated_usd is not None else [],
        )
    seen_ids: set[str] = set()
    costs: list[float] = []
    runs: list[RemoteRun] = []
    left_out: list[float] = []
    for r in non_empty:
        fresh: list[RemoteRun] = []
        dup_cost = 0.0
        for run in r.runs or []:
            if run.run_id is not None and run.run_id in seen_ids:
                if run.cost_usd is not None:
                    dup_cost += run.cost_usd
                continue
            fresh.append(run)
        seen_ids.update(run.run_id for run in fresh if run.run_id is not None)
        cost = r.cost_usd
        if cost is not None and dup_cost > 0:
            rem = round(cost - dup_cost, 6)
            cost = 0.0 if rem <= 0 or (not fresh and not r.unlisted_estimated_usd and rem <= _ROUNDED_AWAY_USD) else rem
        if cost is not None:
            costs.append(cost)
        runs.extend(fresh)
        with_cost = [run for run in fresh if run.cost_usd is not None]
        listed_est = sum(run.cost_usd for run in with_cost if run.cost_source == "estimated" and run.cost_usd is not None)
        call_est = round(listed_est + (r.unlisted_estimated_usd or 0.0), 6)
        if cost is not None and call_est > 0:
            settled = min(call_est, cost)
            if round(cost - settled, 6) <= _ROUNDED_AWAY_USD and all(run.cost_source == "estimated" for run in with_cost):
                settled = cost
            delta = round(settled - listed_est, 6)
            if delta != 0:
                left_out.append(delta)
        elif r.unlisted_estimated_usd is not None:
            left_out.append(r.unlisted_estimated_usd)
    return _report(sum(costs) if costs else None, runs, left_out)


def _report(cost: float | None, runs: list[RemoteRun], left_out: list[float]) -> ExecReport:
    """The report that lists the first `MAX_RUNS` of `runs`; `left_out` are the estimated costs of
    runs that are not among `runs`."""
    over = [r.cost_usd for r in runs[MAX_RUNS:] if r.cost_source == "estimated" and r.cost_usd is not None]
    estimates = [*left_out, *over]
    return ExecReport(
        cost_usd=None if cost is None else round(cost, 6),
        runs=runs[:MAX_RUNS] or None,
        unlisted_estimated_usd=round(sum(estimates), 6) if estimates else None,
    )


def _load(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "rb", opener=_open_at_once) as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            content = fh.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            return None
        data = json.loads(content.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _open_at_once(path: str, flags: int) -> int:
    # the command may leave anything in the file's place: a pipe must not block, and a link could
    # name a file the command's sandbox keeps from it
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))


def _number(value: object) -> TypeGuard[int | float]:
    """Whether `value` is a finite number from 0 to `MAX_NUMBER`."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    # the range first: `isfinite` overflows on a huge integer
    return 0 <= value <= MAX_NUMBER and math.isfinite(value)


def _source(entry: dict[str, Any]) -> Literal["measured", "estimated"]:
    # no `cost_source` is a measurement, as a `cost_usd` alone is; one nobody knows is an estimate
    return "measured" if entry.get("cost_source") in (None, "measured") else "estimated"


def _estimate(entry: object) -> float | None:
    """What an entry says it estimated, also a malformed one; None for any other."""
    if not isinstance(entry, dict) or _source(entry) != "estimated":
        return None
    cost = entry.get("cost_usd")
    return float(cost) if _number(cost) else None


def _remote_run(entry: object) -> RemoteRun | None:
    """The run an entry of `runs` describes, None for a malformed one. A field may be left out or
    null, `target` excepted."""
    if not isinstance(entry, dict):
        return None
    fields: dict[str, Any] = {}
    for key in ("run_id", "target", "backend"):
        if (value := entry.get(key)) is None:
            continue
        if not isinstance(value, str) or not value or len(value) > MAX_NAME_CHARS:
            return None
        fields[key] = printable(value)
    for key in ("cost_usd", "duration_ms", "command_ms", "cpus", "memory_gib"):
        if (value := entry.get(key)) is None:
            continue
        if not _number(value):
            return None
        fields[key] = round(value) if key.endswith("_ms") else round(value, 6)
    if "target" not in fields:
        return None
    fields["cost_source"] = _source(entry)
    return RemoteRun(**fields)
