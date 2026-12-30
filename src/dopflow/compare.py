"""`dop compare`: experiment arms side by side across runs, and where runs lose time and money.

Deterministic aggregation over run journals at no LLM cost (ADR-0002, Decision 3). The arms come
from the reports' `experiments`: the arms policy.yaml assigns and the ones a workflow picks itself
through an `experiment.<name>` output. One sample is one task, counted in the arm of the run that
committed it (else its latest run), summing only the runs of that task in that arm; a wave run's
own steps are no sample, and a unit run listed with its wave run counts once.

Measured cost, estimated cost and the count of nodes of unknown cost stay apart, as `dop report`
keeps them; an unknown value is null, never 0.
"""

from __future__ import annotations

import statistics
from collections import Counter
from pathlib import Path
from typing import Any

from dopflow.expectations import (
    expectations_dir,
    is_ancestor,
    last_change_commit,
    load_expectations,
    start_commit,
)
from dopflow.feedback import DEFECT_OUTCOMES, FeedbackFile
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeWaitingEvent,
    PassEndedEvent,
    RunStartedEvent,
    WorkDiscardedEvent,
    journal_order_key,
    list_run_journals,
)
from dopflow.paths import main_checkout
from dopflow.report import build_reports, overcounted_text, unit_tasks
from dopflow.schema import PolicySpec
from dopflow.wave_view import unit_run_journals


class CompareError(Exception):
    """The experiment named is known to neither the policy nor the runs."""


def _size(value: Any) -> float | None:
    """A recorded value as a size: a number as it is, a list or a mapping by its length."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, list | dict):
        return float(len(value))
    return None


def _with_unit_journals(journals: list[EventJournal]) -> list[EventJournal]:
    """`journals` plus any unit-run journals belonging to wave runs in `journals`, each once."""
    seen = {j.run_id: j for j in journals}
    for journal in list(journals):
        for unit in unit_run_journals(journal.run_dir.parent, journal.run_id):
            seen.setdefault(unit.run_id, unit)
    return list(seen.values())


def _journal_signals(journals: list[EventJournal]) -> dict[tuple[str, str], int]:
    """Per `(run_id, task_id)`, the highest commit/landing tier journaled for that task:
    3 = landed (`base_head` on `node_completed` or `pass_ended` with `landed=True`),
    2 = committed on lane (`head` on `node_completed` not cleared by a later `work_discarded`),
    1 = pass ended (`pass_ended` without landing),
    0 = absent."""
    ranks: dict[tuple[str, str], int] = {}
    for journal in journals:
        landed: set[str] = set()
        committed: set[str] = set()
        passed: set[str] = set()
        for ev in journal.read_events():
            tid = getattr(ev, "task_id", None)
            if not tid:
                continue
            if isinstance(ev, NodeCompletedEvent):
                if ev.base_head is not None:
                    landed.add(tid)
                if ev.head is not None:
                    committed.add(tid)
            elif isinstance(ev, PassEndedEvent):
                passed.add(tid)
                if ev.landed:
                    landed.add(tid)
            elif isinstance(ev, WorkDiscardedEvent):
                committed.discard(tid)
        for tid in landed | committed | passed:
            ranks[(journal.run_id, tid)] = 3 if tid in landed else 2 if tid in committed else 1
    return ranks


def _task_commit_rank(run_id: str, t: dict[str, Any], signals: dict[tuple[str, str], int]) -> int:
    """Generic commit tier for task report `t` in `run_id`: landed (3) > lane commit (2) >
    completed without VCS (1) > none (0)."""
    rank = signals.get((run_id, t["task"]), 0)
    commit = t.get("commit")
    if isinstance(commit, dict):
        if commit.get("landed_sha"):
            rank = max(rank, 3)
        elif commit.get("sha"):
            rank = max(rank, 2)
    if t.get("outcome") == "completed":
        rank = max(rank, 1)
    return rank


def _aggregate_task(task_id: str, entries: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """Sum `(run_id, task_report)` entries (in run start order) into one task sample."""
    s: dict[str, Any] = {
        "task": task_id,
        "runs": [],
        "experiments": {},
        "records": {},
        "cost_usd": 0.0,
        "cost_usd_estimated": 0.0,
        "cost_unknown_nodes": 0,
        "overcounted_attempts": 0,
        "measured_nodes": 0,
        "estimated_nodes": 0,
        "tokens": 0,
        "cached_tokens": 0,
        "duration_ms": 0,
        "review_rounds": 0,
        "attempts": 0,
        "failed_attempts": 0,
        "fixed": 0,
        "rejected": 0,
    }
    for run_id, t in entries:
        s["runs"].append(run_id)
        s["outcome"] = t["outcome"]
        s["experiments"].update(t.get("experiments") or {})
        s["records"].update({k: v for k, v in (t.get("records") or {}).items() if v is not None})
        s["cost_usd"] += t["cost_usd"]["total"]
        s["cost_usd_estimated"] += t["cost_usd"]["estimated_total"]
        s["cost_unknown_nodes"] += len(t["cost_usd"]["unknown"])
        s["overcounted_attempts"] += sum(len(o["attempts"]) for o in t["overcounted"])
        s["measured_nodes"] += len(t["cost_usd"]["nodes"])
        s["estimated_nodes"] += len(t["cost_usd"]["estimated"])
        s["tokens"] += t["tokens"]["total"]
        s["cached_tokens"] += t["tokens"]["cached"]
        s["duration_ms"] += t["duration_ms"]["total"]
        s["review_rounds"] += len(t["review_rounds"])
        s["attempts"] += len(t["duration_ms"]["attempts"])
        s["failed_attempts"] += sum(1 for a in t["duration_ms"]["attempts"] if a["status"] == "failed")
        s["fixed"] += sum(r["fixed"] for r in t.get("reviews", []))
        s["rejected"] += sum(r["rejected"] for r in t.get("reviews", []))
    return s


def _samples(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """One sample per task: its arms, outcome of its latest run, cost, tokens, time, review rounds
    and latest records, summed over its runs (`runs` in start order)."""
    by_task: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for run in runs:
        for t in run["tasks"]:
            if t["task"] is None:
                continue
            by_task.setdefault(t["task"], []).append((run["run_id"], t))
    return {task_id: _aggregate_task(task_id, entries) for task_id, entries in by_task.items()}


def _experiment_samples(
    runs: list[dict[str, Any]],
    experiment: str,
    signals: dict[tuple[str, str], int],
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Per arm of `experiment`, one sample per task built from only the runs in the arm of the run
    that committed the task (else its latest run with an arm), plus the left-out runs with reason."""
    by_task: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for run in runs:
        for t in run["tasks"]:
            if t["task"] is None:
                continue
            by_task.setdefault(t["task"], []).append((run["run_id"], t))
    by_arm: dict[str, list[dict[str, Any]]] = {}
    left_out: list[dict[str, Any]] = []
    for task_id in sorted(by_task):
        entries = by_task[task_id]
        with_arm = [
            (run_id, t, _task_commit_rank(run_id, t, signals))
            for run_id, t in entries
            if experiment in (t.get("experiments") or {})
        ]
        if not with_arm:
            continue
        best_rank = max(rank for _, _, rank in with_arm)
        if best_rank > 0:
            deciding = next(t for _, t, rank in reversed(with_arm) if rank == best_rank)
        else:
            deciding = with_arm[-1][1]
        chosen_arm = str(deciding["experiments"][experiment])
        kept: list[tuple[str, dict[str, Any]]] = []
        for run_id, t in entries:
            exps = t.get("experiments") or {}
            if experiment in exps and str(exps[experiment]) == chosen_arm:
                kept.append((run_id, t))
            else:
                arm_val = str(exps[experiment]) if experiment in exps else None
                left_out.append(
                    {
                        "run_id": run_id,
                        "task": task_id,
                        "arm": arm_val,
                        "chosen_arm": chosen_arm,
                        "reason": "no_arm" if arm_val is None else "other_arm",
                    }
                )
        by_arm.setdefault(chosen_arm, []).append(_aggregate_task(task_id, kept))
    return by_arm, left_out


def _cost(samples: list[dict[str, Any]], key: str, nodes: str, divisor: float = 1.0) -> float | None:
    """The sum of `key` over `samples` divided by `divisor`, null when no node of theirs had a value."""
    if not divisor or not any(s[nodes] for s in samples):
        return None
    return round(float(sum(s[key] for s in samples)) / divisor, 6)


def _arm(samples: list[dict[str, Any]], feedback: FeedbackFile | None, per: str | None) -> dict[str, Any]:
    """The figures of one arm over its samples."""
    durations = [s["duration_ms"] for s in samples]
    rounds = [s["review_rounds"] for s in samples]
    tokens = sum(s["tokens"] for s in samples)
    cached = sum(s["cached_tokens"] for s in samples)
    arm: dict[str, Any] = {
        "samples": len(samples),
        "tasks": sorted(s["task"] for s in samples),
        "outcomes": dict(Counter(s["outcome"] for s in samples)),
        "cost_usd": {
            "measured": _cost(samples, "cost_usd", "measured_nodes"),
            "estimated": _cost(samples, "cost_usd_estimated", "estimated_nodes"),
            "unknown": sum(s["cost_unknown_nodes"] for s in samples),
        },
        # resumed attempts whose tokens and cost the arm's figures hold too high
        "overcounted_attempts": sum(s["overcounted_attempts"] for s in samples),
        "tokens": {"total": tokens, "cached": cached, "cache_share": round(cached / tokens, 3) if tokens else None},
        "duration_ms": {"median": statistics.median(durations) if durations else None, "total": sum(durations)},
        "review_rounds": {
            "mean": round(statistics.mean(rounds), 3) if rounds else None,
            "max": max(rounds) if rounds else None,
        },
        "findings": {"fixed": sum(s["fixed"] for s in samples), "rejected": sum(s["rejected"] for s in samples)},
    }
    if per is not None:
        sized = [(s, size) for s in samples if (size := _size(s["records"].get(per))) is not None and size > 0]
        total = sum(size for _, size in sized)
        with_size = [s for s, _ in sized]
        arm["per"] = {
            "record": per,
            "samples": len(sized),
            "size": total,
            "cost_usd": _cost(with_size, "cost_usd", "measured_nodes", total),
            "cost_usd_estimated": _cost(with_size, "cost_usd_estimated", "estimated_nodes", total),
            "cost_unknown": sum(s["cost_unknown_nodes"] for s in with_size),
        }
    if feedback is not None:
        outcomes: Counter[str] = Counter()
        causes: Counter[str] = Counter()
        judged = 0
        for s in samples:
            verdicts = [v for v in feedback.for_task(s["task"]) if v.run_id is None or v.run_id in s["runs"]]
            judged += bool(verdicts)
            outcomes.update(v.outcome for v in verdicts)
            causes.update(v.cause for v in verdicts if v.cause and v.outcome != "ok")
        defects = sum(
            1
            for s in samples
            if any(
                v.outcome in DEFECT_OUTCOMES
                for v in feedback.for_task(s["task"])
                if v.run_id is None or v.run_id in s["runs"]
            )
        )
        arm["feedback"] = {
            "judged": judged,
            "defect_tasks": defects,
            "outcomes": dict(outcomes),
            "causes": dict(causes),
            "escaped_defect_rate": round(defects / judged, 4) if judged else None,
        }
    return arm


def _hotspots(journals: list[EventJournal], runs: list[dict[str, Any]], feedback: FeedbackFile | None) -> dict[str, Any]:
    """Nodes by retries (attempts beyond the first) and failures, quota waits by node, and the
    recurring causes of the current verdicts other than `ok`."""
    retries: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    for run in runs:
        for t in run["tasks"]:
            for a in t["duration_ms"]["attempts"]:
                retries[a["node"]] += a["attempt"] > 1
                failures[a["node"]] += a["status"] == "failed"
    waits: Counter[str] = Counter()
    for journal in journals:
        waits.update(ev.node_id for ev in journal.read_events() if isinstance(ev, NodeWaitingEvent))
    causes: Counter[str] = Counter()
    if feedback is not None:
        tasks = {t["task"] for r in runs for t in r["tasks"] if t["task"]}
        causes.update(v.cause for v in feedback.current() if v.task_id in tasks and v.cause and v.outcome != "ok")

    def top(counter: Counter[str]) -> list[dict[str, Any]]:
        return [{"node": k, "count": n} for k, n in counter.most_common(10) if n]

    return {
        "retries": top(retries),
        "failures": top(failures),
        "quota_waits": top(waits),
        "causes": [{"cause": k, "count": n} for k, n in causes.most_common(10)],
    }


def compare(
    journals: list[EventJournal],
    *,
    policy: PolicySpec | None = None,
    feedback: FeedbackFile | None = None,
    experiment: str | None = None,
    per: str | None = None,
) -> dict[str, Any]:
    """The arms of every experiment (or of `experiment`) over `journals`, side by side.

    Raises:
        CompareError: `experiment` is known to neither the policy nor the runs.
    """
    many = build_reports(journals, feedback=feedback)
    runs = [x for r in many["runs"] for x in ([r, *r["unit_runs"]] if "unit_runs" in r else [r])]
    task_runs = [{**r, "tasks": unit_tasks(r)} for r in runs]
    signals = _journal_signals(_with_unit_journals(journals))
    samples = _samples(task_runs)
    declared = {name: spec for name, spec in (policy.experiments if policy else {}).items()}
    seen = {
        name
        for r in task_runs
        for t in r["tasks"]
        if t["task"] is not None
        for name in (t.get("experiments") or {})
    }
    names = sorted(seen | set(declared))
    if experiment is not None:
        if experiment not in names:
            raise CompareError(f"experiment {experiment} is in neither the policy nor the runs")
        names = [experiment]
    experiments: dict[str, Any] = {}
    for name in names:
        spec = declared.get(name)
        by_arm: dict[str, list[dict[str, Any]]] = {arm: [] for arm in (spec.arms if spec else {})}
        grouped, left_out_runs = _experiment_samples(task_runs, name, signals)
        for arm, group in grouped.items():
            by_arm.setdefault(arm, []).extend(group)
        least = spec.min_samples_per_arm if spec else None
        by_reason = dict(sorted(Counter(r["reason"] for r in left_out_runs).items()))
        experiments[name] = {
            "source": "policy" if spec else "workflow",
            "min_samples_per_arm": least,
            "ready_to_decide": least is not None and all(len(v) >= least for v in by_arm.values()),
            "left_out": {"total": len(left_out_runs), "by_reason": by_reason, "runs": left_out_runs},
            "arms": {arm: _arm(group, feedback, per) for arm, group in sorted(by_arm.items())},
        }
    return {
        "runs": len(runs),
        "tasks": len(samples),
        "overcounted_attempts": many["total"]["overcounted_attempts"],
        "experiments": experiments,
        "hotspots": _hotspots(journals, runs, feedback),
    }


def merge_journals(runs_dirs: list[Path]) -> list[EventJournal]:
    """The run journals under every directory of `runs_dirs`, oldest first. A run found in several
    directories counts once: the first directory that holds it wins."""
    found: dict[str, EventJournal] = {}
    for directory in runs_dirs:
        for journal in list_run_journals(directory):
            found.setdefault(journal.run_id, journal)
    return sorted(found.values(), key=lambda j: journal_order_key(j.run_dir))


def _share(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _point(samples: list[dict[str, Any]], feedback: FeedbackFile | None, per: str | None) -> dict[str, Any]:
    """One wave's normalised figures over `samples`: per task, per size and shares. A figure with
    nothing to divide or no known value is None, never 0; measured and estimated cost stay apart."""
    measured = [s for s in samples if s["measured_nodes"]]
    estimated = [s for s in samples if s["estimated_nodes"]]
    durations = [s["duration_ms"] for s in samples]
    arm = _arm(samples, feedback, per)
    point: dict[str, Any] = {
        "tasks": len(samples),
        "cost_per_task": _cost(measured, "cost_usd", "measured_nodes", len(measured)),
        "cost_per_task_estimated": _cost(estimated, "cost_usd_estimated", "estimated_nodes", len(estimated)),
        "cost_unknown_nodes": sum(s["cost_unknown_nodes"] for s in samples),
        "overcounted_attempts": arm["overcounted_attempts"],
        "cost_per_size": None,
        "cost_per_size_estimated": None,
        "minutes_per_task": round(statistics.median(durations) / 60000, 3) if durations else None,
        "failed_attempt_share": _share(
            sum(s["failed_attempts"] for s in samples), sum(s["attempts"] for s in samples)
        ),
        "review_rounds_per_task": arm["review_rounds"]["mean"],
        "defect_share": None,
        "rework_cost_per_judged_task": None,
        "human_minutes_per_judged_task": None,
    }
    if per is not None:
        point["cost_per_size"] = arm["per"]["cost_usd"]
        point["cost_per_size_estimated"] = arm["per"]["cost_usd_estimated"]
    if feedback is not None and arm["feedback"]["judged"]:
        judged = arm["feedback"]["judged"]
        point["defect_share"] = arm["feedback"]["escaped_defect_rate"]
        minutes: list[float] = []
        rework: list[float] = []
        unknown_minutes = unknown_rework = 0
        for s in samples:
            for v in feedback.for_task(s["task"]):
                if (v.run_id is not None and v.run_id not in s["runs"]) or v.outcome == "ok":
                    continue
                unknown_minutes += v.human_minutes is None
                unknown_rework += v.rework_cost_usd is None
                if v.human_minutes is not None:
                    minutes.append(v.human_minutes)
                if v.rework_cost_usd is not None:
                    rework.append(v.rework_cost_usd)
        # a wave whose judged tasks are all ok has no rework (0); a missing value on a defect is a gap
        point["human_minutes_per_judged_task"] = (
            round(sum(minutes) / judged, 3) if minutes or not unknown_minutes else None
        )
        point["rework_cost_per_judged_task"] = round(sum(rework) / judged, 6) if rework or not unknown_rework else None
    return point


def _run_started(journal: EventJournal) -> RunStartedEvent | None:
    for ev in journal.read_events():
        if isinstance(ev, RunStartedEvent):
            return ev
    return None


def wave_trends(
    journals: list[EventJournal],
    *,
    feedback: FeedbackFile | None = None,
    per: str | None = None,
    repo: Path | None = None,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """The waves in `journals` (oldest first) with one normalised point per wave and series.

    The series are `all` (every task of the wave) and, for each experiment with at least two arms in
    the waves, one series per arm (`<experiment>:<arm>`). A wave without a task of a series has a
    point with `tasks` 0 and every figure None. With `repo`, `marks` lists what its expectation
    files say on the wave axis: the wave whose base commit first holds an expectation's start
    commit (`start`), the one that holds the commit that last changed a status other than `open`
    (`status`), and the waves named by `Verdict <run-id>:` lines (`verdict`).
    """
    reports = [r for r in build_reports(journals, feedback=feedback)["runs"] if "unit_runs" in r]
    by_id = {j.run_id: j for j in journals}
    signals = _journal_signals(_with_unit_journals(journals))
    waves: list[dict[str, Any]] = []
    per_wave_runs: list[list[dict[str, Any]]] = []
    per_wave_all: list[list[dict[str, Any]]] = []
    for report in reports:
        started = _run_started(by_id[report["run_id"]])
        group = [report, *report["unit_runs"]]
        group_runs = [{**r, "tasks": unit_tasks(r)} for r in group]
        samples = list(_samples(group_runs).values())
        per_wave_runs.append(group_runs)
        per_wave_all.append(samples)
        waves.append(
            {
                "run_id": report["run_id"],
                "workflow": report["workflow"],
                "base_commit": started.base_commit if started else None,
                "tasks": len(samples),
            }
        )
    exp_names = sorted(
        {
            name
            for group_runs in per_wave_runs
            for r in group_runs
            for t in r["tasks"]
            if t["task"] is not None
            for name in (t.get("experiments") or {})
        }
    )
    per_wave_by_exp: dict[str, list[dict[str, list[dict[str, Any]]]]] = {
        exp: [_experiment_samples(group_runs, exp, signals)[0] for group_runs in per_wave_runs] for exp in exp_names
    }
    arms: dict[str, set[str]] = {
        exp: {arm for by_arm in wave_arms for arm in by_arm} for exp, wave_arms in per_wave_by_exp.items()
    }
    names = ["all"] + [f"{n}:{a}" for n in sorted(arms) if len(arms[n]) > 1 for a in sorted(arms[n])]

    def series_points(name: str) -> list[dict[str, Any]]:
        if name == "all":
            return [_point(samples, feedback, per) for samples in per_wave_all]
        exp, _, arm = name.partition(":")
        return [_point(by_arm.get(arm, []), feedback, per) for by_arm in per_wave_by_exp[exp]]

    series = [{"name": n, "points": series_points(n)} for n in names]
    return {
        "waves": waves,
        "series": series,
        "marks": _marks(repo, waves, policy_path) if repo is not None else [],
        "per": per,
    }


def _marks(repo: Path, waves: list[dict[str, Any]], policy_path: Path | None) -> list[dict[str, Any]]:
    """The marks on the wave axis from the expectation files of `repo` (`paths.expectations` of the policy file at `policy_path`), in axis order."""
    root = main_checkout(repo)
    loaded, _ = load_expectations(expectations_dir(repo, policy_path))
    ids = [w["run_id"] for w in waves]

    def first_wave_with(commit: str | None) -> int | None:
        if commit is None:
            return None
        for i, w in enumerate(waves):
            if w["base_commit"] and is_ancestor(root, commit, w["base_commit"]):
                return i
        return None

    marks: list[dict[str, Any]] = []
    for item in loaded:
        e = item.expectation
        start = start_commit(root, item.path)
        marks.append({"wave": first_wave_with(start), "kind": "start", "expectation": e.id, "commit": start})
        if e.status != "open":
            changed = last_change_commit(root, item.path)
            marks.append(
                {"wave": first_wave_with(changed), "kind": "status", "expectation": e.id, "status": e.status,
                 "commit": changed}
            )
        marks.extend(
            {"wave": ids.index(run), "kind": "verdict", "expectation": e.id, "run_id": run}
            for run in item.verdicts
            if run in ids
        )
    return sorted(marks, key=lambda m: (m["wave"] is None, m["wave"] or 0, m["expectation"]))


def render_compare(data: dict[str, Any]) -> str:
    """The comparison as plain text: one table per experiment, then the hotspots."""
    lines = [f"{data['runs']} runs · {data['tasks']} tasks{overcounted_text(data['overcounted_attempts'])}"]
    for name, exp in data["experiments"].items():
        least = exp["min_samples_per_arm"]
        ready = "ready to decide" if exp["ready_to_decide"] else "not ready to decide"
        lines += ["", f"Experiment {name} ({exp['source']}) · min samples per arm {least or '—'} · {ready}"]
        for arm, a in exp["arms"].items():
            cost = a["cost_usd"]
            measured = "—" if cost["measured"] is None else f"${cost['measured']:.4f}"
            estimated = "—" if cost["estimated"] is None else f"~${cost['estimated']:.4f} est."
            median = a["duration_ms"]["median"]
            text = (
                f"  {arm}: {a['samples']} samples · {', '.join(f'{k} {n}' for k, n in a['outcomes'].items()) or '—'}"
                f" · {measured} + {estimated} · {cost['unknown']} unknown"
                f" · tokens {a['tokens']['total']} · median {'—' if median is None else f'{median / 60000:.1f} min'}"
                f" · review rounds mean {a['review_rounds']['mean'] if a['review_rounds']['mean'] is not None else '—'}"
            )
            if "per" in a:
                p = a["per"]
                measured = "—" if p["cost_usd"] is None else f"${p['cost_usd']:.4f}"
                estimated = "—" if p["cost_usd_estimated"] is None else f"~${p['cost_usd_estimated']:.4f} est."
                text += f" · per {p['record']} {measured} + {estimated} ({p['samples']} sized)"
            if "feedback" in a:
                f = a["feedback"]
                rate = "—" if f["escaped_defect_rate"] is None else f"{f['escaped_defect_rate']:.0%}"
                text += f" · escaped defects {rate} of {f['judged']} judged"
            lines.append(text + overcounted_text(a["overcounted_attempts"]))
        left_out = exp.get("left_out") or {}
        if left_out.get("total"):
            total = left_out["total"]
            reasons = ", ".join(f"{n} {k}" for k, n in (left_out.get("by_reason") or {}).items())
            noun = "run" if total == 1 else "runs"
            lines.append(f"  left out: {total} {noun} ({reasons})")
    h = data["hotspots"]
    lines += ["", "Hotspots"]
    for key, label in (("retries", "retries"), ("failures", "failures"), ("quota_waits", "quota waits")):
        lines.append(f"  {label}: {', '.join(f'{x['node']} {x['count']}' for x in h[key]) or '—'}")
    lines.append(f"  causes: {', '.join(f'{x['cause']} {x['count']}' for x in h['causes']) or '—'}")
    return "\n".join(lines)
