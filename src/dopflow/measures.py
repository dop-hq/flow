"""The value of each metric an expectation names, for one wave run.

A metric name resolves from one of three sources, the Do and Check halves of ADR-0002:

- **journal**: what every run journals anyway, read from the wave run and its unit runs.
  `node.<node>.<figure>` sums one figure over the attempts or rounds of the nodes whose id matches
  the glob `<node>` (`unit/review`, `unit/*-gate*`): `hours`, `attempts`, `failed`, `red` (rounds
  that delivered at least one finding), `findings`, `findings.<severity>` and `cost_usd`.
  `tasks.<figure>` sums over the unit tasks: `count`, `hours`, `cost_usd`. `record.<output>` sums
  an output a workflow declares with `record: true` over the tasks that recorded it (a number as
  it is, a list by its length).
- **collector**: a scalar of the evaluation collector's `summary` (`COLLECTOR_METRICS`), read from
  the collector's JSON when the caller hands it over.
- **plugin**: a figure registered under the `dopflow.metrics` entry-point group, called as
  `figure(repo, wave)` with the `Wave` below; it returns a number, or None or raises when the wave's
  records cannot give it.

An expectation entry may divide by a second metric (`per`) and narrow journal metrics to the tasks
of one experiment arm (`arm: <experiment>=<arm>`). A value no source can give is None with its
reason, never 0. Judging the values stays with the evaluation skill: dopflow only measures, and
compares each value with the entry's bound and baseline.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from dopflow.journal import EventJournal
from dopflow.report import build_report

METRICS_GROUP = "dopflow.metrics"

# the scalar figures of the evaluation collector's `summary` (a figure per module or per bound is
# addressed by a dotted name); a plugin registers its own names under the `dopflow.metrics` group
COLLECTOR_METRICS = frozenset(
    {
        "cost_total_usd",
        "cost_mean_usd",
        "cost_top_task_share",
        "run_seconds_sum",
        "run_seconds_median",
        "findings_left_open_at_end",
        "work_discarded",
        "residual_notes_posted",
        "criteria_checked_total",
        "commits_rebased_or_amended",
        "candidate_operator_fixes",
        "tasks_with_candidate_fixes",
        "commit_messages_amended",
        "runs_that_ran_land_nodes",
        "max_parallel_runs",
        "limit_waits",
        "denials",
        "resumes",
        "tokens_total",
        "tokens_cache_share",
        "lane_bound_hits.writes_outside_lane",
        "lane_bound_hits.writes_by_read_only_nodes",
        "lane_bound_hits.push_commands",
    }
)

_NODE = re.compile(r"\Anode\.(?P<node>[^.\s]+)\.(?P<figure>hours|attempts|failed|red|cost_usd|findings(?:\.(?P<severity>[a-z]+))?)\Z")
_TASKS = re.compile(r"\Atasks\.(?P<figure>count|hours|cost_usd)\Z")
_RECORD = re.compile(r"\Arecord\.(?P<output>[A-Za-z0-9_.-]+)\Z")
_ARM = re.compile(r"\A(?P<experiment>[A-Za-z0-9_.-]+)=(?P<arm>[A-Za-z0-9_.-]+)\Z")
HOUR_MS = 3_600_000


def is_journal_metric(name: str) -> bool:
    """Whether `name` is a journal metric: `node.<node>.<figure>`, `tasks.<figure>` or `record.<output>`."""
    return any(p.match(name) for p in (_NODE, _TASKS, _RECORD))


def plugin_metrics() -> dict[str, Any]:
    """The figures plugins register under `dopflow.metrics`, by name."""
    return {ep.name: ep for ep in entry_points(group=METRICS_GROUP)}


def known_metric(name: str, plugins: Iterable[str]) -> bool:
    """Whether some source can resolve `name`."""
    return name in COLLECTOR_METRICS or name in set(plugins) or is_journal_metric(name)


def parse_arm(value: str) -> tuple[str, str]:
    """`<experiment>=<arm>` as its two parts; ValueError when it is not of that form."""
    match = _ARM.match(value)
    if match is None:
        raise ValueError(f"'{value}' is not <experiment>=<arm>")
    return match.group("experiment"), match.group("arm")


@dataclass(frozen=True)
class Wave:
    """The wave run a plugin figure is called with: its run id and folder, the folder of all runs,
    its base commit and the previous wave's, and the times of its first and last journal event."""

    run_id: str
    run_dir: Path
    runs_dir: Path
    base_commit: str
    previous_base_commit: str | None
    started_at: str | None
    ended_at: str | None


def wave_of(journal: EventJournal, runs_dir: Path, base: str, previous_base: str | None) -> Wave:
    events = journal.read_events()
    return Wave(
        run_id=journal.run_id,
        run_dir=journal.run_dir,
        runs_dir=runs_dir,
        base_commit=base,
        previous_base_commit=previous_base,
        started_at=events[0].ts if events else None,
        ended_at=events[-1].ts if events else None,
    )


@dataclass(frozen=True)
class Value:
    value: float | None
    source: str
    reason: str | None = None


def _number(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return float(raw)
    if isinstance(raw, list):
        return float(len(raw))
    return None


class Measurer:
    """Resolves metric names for one wave run, each source read at most once."""

    def __init__(self, repo: Path, wave: Wave, journal: EventJournal, summary: dict[str, Any] | None) -> None:
        self.repo = repo
        self.wave = wave
        self.journal = journal
        self.summary = summary
        self._tasks: list[dict[str, Any]] | None = None
        self._plugins: dict[str, Any] | None = None
        self._plugin_values: dict[str, Value] = {}

    # ---------------------------------------------------------------- journal

    def tasks(self) -> list[dict[str, Any]]:
        """Every task entry of the wave run and its unit runs, the wave's own steps included
        (marked `wave`)."""
        if self._tasks is None:
            report = build_report(self.journal)
            runs = [report, *report.get("unit_runs", [])]
            nested = {t["task"] for u in report.get("unit_runs", []) for t in u["tasks"]}
            self._tasks = [
                t for r in runs for t in r["tasks"] if r is not report or t.get("wave") or t["task"] not in nested
            ]
        return self._tasks

    def _journal(self, name: str, arm: tuple[str, str] | None) -> Value:
        tasks = self.tasks()
        if arm is not None:
            experiment, chosen = arm
            tasks = [t for t in tasks if t.get("experiments", {}).get(experiment) == chosen]
            if not tasks:
                return Value(None, "journal", f"no task of the wave ran in arm {experiment}={chosen}")
        if (m := _NODE.match(name)) is not None:
            return self._node(tasks, m.group("node"), m.group("figure"), m.group("severity"))
        if (m := _TASKS.match(name)) is not None:
            units = [t for t in tasks if not t.get("wave")]
            figure = m.group("figure")
            if figure == "count":  # a task the wave ran again (resumed, resolved) counts once
                return Value(float(len({t["task"] for t in units})), "journal")
            if figure == "hours":
                return Value(sum(t["duration_ms"]["total"] for t in units) / HOUR_MS, "journal")
            return Value(sum(_cost(t) for t in units), "journal")
        output = _RECORD.match(name).group("output")  # type: ignore[union-attr]
        # one value per task, its last: a task the wave ran again records its output again
        latest = {t["task"]: n for t in tasks if (n := _number(t.get("records", {}).get(output))) is not None}
        values = list(latest.values())
        if not values:
            return Value(None, "journal", f"no task recorded the output {output}")
        return Value(sum(values), "journal")

    def _node(self, tasks: list[dict[str, Any]], pattern: str, figure: str, severity: str | None) -> Value:
        attempts = [a for t in tasks for a in t["duration_ms"]["attempts"] if fnmatchcase(a["node"], pattern)]
        if not attempts:
            return Value(None, "journal", f"no node matching {pattern} ran in the wave")
        rounds = [r for t in tasks for r in t["review_rounds"] if fnmatchcase(r["node"], pattern)]
        if figure == "hours":
            return Value(sum(a["duration_ms"] for a in attempts) / HOUR_MS, "journal")
        if figure == "attempts":
            return Value(float(len(attempts)), "journal")
        if figure == "failed":
            return Value(float(sum(1 for a in attempts if a["status"] == "failed")), "journal")
        if figure == "red":
            return Value(float(sum(1 for r in rounds if r["findings"])), "journal")
        if figure == "cost_usd":
            return Value(
                sum(
                    c
                    for t in tasks
                    for part in ("nodes", "estimated")
                    for node, c in t["cost_usd"][part].items()
                    if fnmatchcase(node, pattern)
                ),
                "journal",
            )
        if severity is None:
            return Value(float(sum(r["findings"] for r in rounds)), "journal")
        return Value(float(sum(r["by_severity"].get(severity, 0) for r in rounds)), "journal")

    # ---------------------------------------------------------------- collector and plugins

    def _collector(self, name: str) -> Value:
        if self.summary is None:
            return Value(None, "collector", "no collector summary given (--summary)")
        node: Any = self.summary
        for part in name.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        number = _number(node)
        if number is None:
            return Value(None, "collector", f"the collector summary has no number at {name}")
        return Value(number, "collector")

    def _plugin(self, name: str) -> Value:
        if name not in self._plugin_values:
            self._plugin_values[name] = self._call(name)
        return self._plugin_values[name]

    def _call(self, name: str) -> Value:
        if self._plugins is None:
            self._plugins = plugin_metrics()
        try:
            figure: Callable[[Path, Wave], Any] = self._plugins[name].load()
            raw = figure(self.repo, self.wave)
        except Exception as exc:  # noqa: BLE001 - a plugin's failure is a reason, never the end of the command
            return Value(None, "plugin", f"{type(exc).__name__}: {exc}")
        number = _number(raw)
        if number is None:
            return Value(None, "plugin", f"{name} gave no number for this wave" if raw is None else f"{name} gave {raw!r}")
        return Value(number, "plugin")

    # ---------------------------------------------------------------- one name

    def value(self, name: str, arm: tuple[str, str] | None = None) -> Value:
        if is_journal_metric(name):
            return self._journal(name, arm)
        if arm is not None:
            return Value(None, "journal", f"arm narrows journal metrics only, not {name}")
        if self._plugins is None:
            self._plugins = plugin_metrics()
        if name in self._plugins:
            return self._plugin(name)
        if name in COLLECTOR_METRICS:
            return self._collector(name)
        return Value(None, "unknown", f"no source knows the metric {name}")

    def measure(self, expect: dict[str, Any]) -> dict[str, Any]:
        """`expect` (an `expects` entry as a dict) with its `value`, `source`, `reason`, `reached`
        and `trend` for this wave."""
        arm = parse_arm(expect["arm"]) if expect.get("arm") else None
        got = self.value(expect["metric"], arm)
        value, source, reason = got.value, got.source, got.reason
        if value is not None and expect.get("per"):
            divisor = self.value(expect["per"], arm)
            if divisor.value is None:
                value, reason = None, f"per {expect['per']}: {divisor.reason}"
            elif divisor.value == 0:
                value, reason = None, f"per {expect['per']}: the divisor is 0"
            else:
                value = value / divisor.value
                if divisor.source != source:
                    source = f"{source}/{divisor.source}"
        return {**expect, "value": value, "source": source, "reason": reason, **judge(expect, value)}


def _cost(task: dict[str, Any]) -> float:
    return float(task["cost_usd"]["total"]) + float(task["cost_usd"]["estimated_total"])


SAME_SHARE = 0.01  # a value this close to its baseline is the baseline, rounded


def judge(expect: dict[str, Any], value: float | None) -> dict[str, Any]:
    """`reached`: whether `value` is on the right side of the bound (`up` at or above it, `down`
    and `hold` at or below it), None without a bound or a value. `trend`: `better`, `same` or
    `worse` against the baseline in the expected direction (`same` within 1 % of it, the rounding of
    a written baseline), None for `hold`, without a baseline or without a value."""
    bound, baseline, direction = expect.get("bound"), expect.get("baseline"), expect["direction"]
    reached = None
    if value is not None and bound is not None:
        reached = value >= bound if direction == "up" else value <= bound
    trend = None
    if value is not None and baseline is not None and direction != "hold":
        delta = (value - baseline) * (1 if direction == "up" else -1)
        if abs(delta) <= abs(baseline) * SAME_SHARE:
            delta = 0
        trend = "better" if delta > 0 else "worse" if delta < 0 else "same"
    return {"reached": reached, "trend": trend}
