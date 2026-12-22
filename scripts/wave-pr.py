#!/usr/bin/env python3
"""Opt-in workflow helper for wave integration branches and draft pull requests.

Called by workflow `exec` nodes:
- `open`: creates the integration branch from `--base` if absent and opens a draft pull request.
- `update`: updates the pull request body from the wave's journals (optionally recording the unit
  run that just landed before its `run_completed` event is written).
- `ready`: updates the pull request body with final landed and not-landed tasks and marks it ready.
- `body`: prints the rendered Markdown pull request body to stdout.

The forge CLI defaults to `gh` (override with `--forge-cmd` or `DOP_FORGE_CMD`). The dopflow engine
carries no pull request or forge concept (ADR-0001 P4, P5).
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from dopflow.journal import (
    EventJournal,
    PoolStartedEvent,
    PoolUnitAddedEvent,
    PoolUnitDroppedEvent,
    UnitRunEndedEvent,
    UnitRunStartedEvent,
)
from dopflow.report import build_report


def _format_cost(cost: float, estimated: float, unknown: int) -> str:
    parts: list[str] = []
    if cost > 0 or (estimated == 0 and unknown == 0):
        parts.append(f"${cost:.2f}")
    if estimated > 0:
        parts.append(f"~${estimated:.2f} est.")
    if not parts:
        return f"unknown ({unknown})" if unknown else "—"
    suffix = f" (+{unknown} unknown)" if unknown else ""
    return " + ".join(parts) + suffix


def _git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SystemExit(f"git {' '.join(args[:2])} failed ({proc.returncode}): {detail}")
    return proc


def _ensure_branch(branch: str, base: str, *, cwd: Path) -> None:
    """Create local branch `branch` at `base` when it does not exist yet (touches no checkout)."""
    exists = _git("rev-parse", "-q", "--verify", f"refs/heads/{branch}", cwd=cwd, check=False)
    if exists.returncode != 0:
        _git("branch", branch, base, cwd=cwd)


def _push_branch(branch: str, remote: str, *, cwd: Path, source_ref: str | None = None) -> None:
    src = source_ref if source_ref else f"refs/heads/{branch}"
    _git("push", "-u", remote, f"{src}:refs/heads/{branch}", cwd=cwd)


def _run_forge(forge_cmd: str, args: list[str], *, cwd: Path) -> str:
    cmd = [*shlex.split(forge_cmd), *args]
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SystemExit(f"{forge_cmd} {' '.join(args[:2])} failed ({proc.returncode}): {detail}")
    return proc.stdout.strip()


def _with_body_file(body: str, fn: Any) -> Any:
    tmp_dir = os.environ.get("TMPDIR") or None
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", dir=tmp_dir, delete=False) as fh:
        fh.write(body)
        path = Path(fh.name)
    try:
        return fn(path)
    finally:
        path.unlink(missing_ok=True)


def build_pr_body(
    runs_dir: Path,
    wave_id: str,
    *,
    repo: Path | None = None,
    landed_run: str | None = None,
    landed_commit: str | None = None,
) -> str:
    """Build the Markdown pull request body for wave `wave_id` from its journals under `runs_dir`.

    Lists each task with its status (`landed`, `not landed`, `running`, or `pending`), run id,
    commit, cost, and review rounds, followed by a `Not landed` section for failed or unlanded
    tasks.
    """
    wave_journal = EventJournal(runs_dir / wave_id)
    events = wave_journal.read_events()
    state = wave_journal.reconstruct()

    units: list[str] = list(state.wave_units or [])
    unit_tasks: dict[str, list[str]] = {k: list(v) for k, v in (state.wave_unit_tasks or {}).items()}
    started_run: dict[str, str] = {}
    ended_unit: dict[str, UnitRunEndedEvent] = {}

    for ev in events:
        if isinstance(ev, PoolStartedEvent):
            for u in ev.units:
                if u not in units:
                    units.append(u)
            for u, ts in ev.unit_tasks.items():
                unit_tasks[u] = list(ts)
        elif isinstance(ev, PoolUnitAddedEvent):
            if ev.unit not in units:
                units.append(ev.unit)
            if ev.unit_tasks:
                unit_tasks[ev.unit] = list(ev.unit_tasks)
        elif isinstance(ev, PoolUnitDroppedEvent):
            if ev.unit in units:
                units.remove(ev.unit)
        elif isinstance(ev, UnitRunStartedEvent) and ev.run_id:
            started_run[ev.unit] = ev.run_id
        elif isinstance(ev, UnitRunEndedEvent):
            ended_unit[ev.unit] = ev
            if ev.run_id:
                started_run[ev.unit] = ev.run_id

    rows: list[tuple[str, str, str, str, str, str]] = []
    not_landed_notes: list[str] = []
    landed_count = 0
    total_tasks = 0
    total_cost = 0.0
    total_estimated = 0.0
    total_unknown = 0
    total_rounds = 0

    for unit_id in units:
        ev_end = ended_unit.get(unit_id)
        run_id = (ev_end.run_id if ev_end and ev_end.run_id else None) or started_run.get(unit_id)
        report: dict[str, Any] | None = None
        if run_id and (runs_dir / run_id / "events.jsonl").is_file():
            report = build_report(EventJournal(runs_dir / run_id), repo=repo)

        tasks_in_unit = unit_tasks.get(unit_id, [unit_id])
        report_by_task = {t["task"]: t for t in (report["tasks"] if report else []) if t.get("task")}

        for task_id in tasks_in_unit:
            total_tasks += 1
            t_data = report_by_task.get(task_id)

            if ev_end is not None:
                is_landed = ev_end.landed or task_id in ev_end.landed_tasks
                status = "landed" if is_landed else "not landed"
            elif landed_run is not None and run_id == landed_run:
                is_landed = True
                status = "landed"
            elif run_id is not None:
                is_landed = False
                status = "running"
            else:
                is_landed = False
                status = "pending"

            if is_landed:
                landed_count += 1

            commit_str = "—"
            if is_landed:
                if landed_run is not None and run_id == landed_run and landed_commit:
                    commit_str = f"`{landed_commit[:12]}`"
                elif t_data and t_data.get("commit"):
                    sha = t_data["commit"].get("landed_sha") or t_data["commit"].get("sha") or ""
                    if sha:
                        commit_str = f"`{sha[:12]}`"

            if t_data is not None:
                c = t_data["cost_usd"]
                t_cost = float(c["total"])
                t_est = float(c.get("estimated_total", 0.0))
                t_unk = len(c["unknown"])
                total_cost += t_cost
                total_estimated += t_est
                total_unknown += t_unk
                cost_str = _format_cost(t_cost, t_est, t_unk)
                rounds = len(t_data["review_rounds"])
                total_rounds += rounds
                rounds_str = str(rounds)
            else:
                cost_str = "—"
                rounds_str = "—"

            run_str = f"`{run_id}`" if run_id else "—"
            rows.append((task_id, status, run_str, commit_str, cost_str, rounds_str))

            if status == "not landed":
                detail_status = ev_end.status if ev_end is not None else "failed"
                reason = (ev_end.error if ev_end is not None else None) or ""
                one_line = reason.splitlines()[0].strip() if reason else ""
                run_label = f"`{run_id}`, " if run_id else ""
                note = f"- `{task_id}` ({run_label}{detail_status})"
                if one_line:
                    note += f": {one_line}"
                not_landed_notes.append(note)

    summary_cost = _format_cost(total_cost, total_estimated, total_unknown)
    lines = [
        f"# Wave {wave_id}",
        "",
        f"Landed: {landed_count}/{total_tasks} · Cost: {summary_cost} · Review rounds: {total_rounds}",
        "",
        "| Task | Status | Run | Commit | Cost | Review rounds |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for task_id, status, run_str, commit_str, cost_str, rounds_str in rows:
        lines.append(f"| {task_id} | {status} | {run_str} | {commit_str} | {cost_str} | {rounds_str} |")

    if not_landed_notes:
        lines += ["", "## Not landed", "", *not_landed_notes]

    return "\n".join(lines) + "\n"


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--runs-dir", type=Path, required=True)
    parser.add_argument("--wave", required=True)
    parser.add_argument("--repo", type=Path, default=None)


def _add_forge_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--branch", required=True)
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--forge-cmd", default=os.environ.get("DOP_FORGE_CMD", "gh"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wave integration branch and draft pull request helper.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_body = sub.add_parser("body", help="Print the rendered Markdown PR body.")
    _add_common_args(p_body)
    p_body.add_argument("--landed-run", default=None)
    p_body.add_argument("--landed-commit", default=None)

    p_open = sub.add_parser("open", help="Create the integration branch and open a draft pull request.")
    _add_common_args(p_open)
    _add_forge_args(p_open)
    p_open.add_argument("--base", required=True)
    p_open.add_argument("--title", default=None)

    p_update = sub.add_parser("update", help="Update the draft pull request body after a landing.")
    _add_common_args(p_update)
    _add_forge_args(p_update)
    p_update.add_argument("--landed-run", default=None)
    p_update.add_argument("--landed-commit", default=None)
    p_update.add_argument("--source-ref", default="HEAD")

    p_ready = sub.add_parser("ready", help="Update the pull request body and mark it ready for review.")
    _add_common_args(p_ready)
    _add_forge_args(p_ready)

    args = parser.parse_args(argv)
    repo = args.repo or Path.cwd()

    if args.cmd == "body":
        print(
            build_pr_body(
                args.runs_dir,
                args.wave,
                repo=repo,
                landed_run=args.landed_run,
                landed_commit=args.landed_commit,
            ),
            end="",
        )
        return 0

    if args.cmd == "open":
        _ensure_branch(args.branch, args.base, cwd=repo)
        if args.push:
            _push_branch(args.branch, args.remote, cwd=repo)
        body = build_pr_body(args.runs_dir, args.wave, repo=repo)
        title = args.title or f"Wave {args.wave}"
        _with_body_file(
            body,
            lambda path: _run_forge(
                args.forge_cmd,
                [
                    "pr",
                    "create",
                    "--draft",
                    "--base",
                    args.base,
                    "--head",
                    args.branch,
                    "--title",
                    title,
                    "--body-file",
                    str(path),
                ],
                cwd=repo,
            ),
        )
        return 0

    if args.cmd == "update":
        if args.push:
            _push_branch(args.branch, args.remote, cwd=repo, source_ref=args.source_ref)
        body = build_pr_body(
            args.runs_dir,
            args.wave,
            repo=repo,
            landed_run=args.landed_run,
            landed_commit=args.landed_commit,
        )
        _with_body_file(
            body,
            lambda path: _run_forge(args.forge_cmd, ["pr", "edit", args.branch, "--body-file", str(path)], cwd=repo),
        )
        return 0

    if args.cmd == "ready":
        if args.push:
            _push_branch(args.branch, args.remote, cwd=repo)
        body = build_pr_body(args.runs_dir, args.wave, repo=repo)
        _with_body_file(
            body,
            lambda path: _run_forge(args.forge_cmd, ["pr", "edit", args.branch, "--body-file", str(path)], cwd=repo),
        )
        _run_forge(args.forge_cmd, ["pr", "ready", args.branch], cwd=repo)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
