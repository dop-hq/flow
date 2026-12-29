"""Compact terminal status views for `dop status`.

Reads files under `runs_dir` (journals, `scheduler.json`, and optional session log tails
through each harness's registered `LogDecoder`) and the machine's slot files (`dopflow.slots`);
writes nothing.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from dopflow.harnesses import harness_log_decoder
from dopflow.journal import (
    EdgeTakenEvent,
    EventJournal,
    LandedDirtyEvent,
    LockWait,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeRecord,
    NodeStartedEvent,
    NodeWaitingEvent,
    QuotaWait,
    ResumeConfigChangedEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunState,
    _compact_tokens,
    current_node,
    current_record,
    estimate_text,
    find_unfinished_runs,
    format_duration,
    holders_text,
    members_now,
    members_text,
    runner_label,
    scheduler_alive,
    waiting_reason,
    waiting_text,
)
from dopflow.live_usage import load_journaled_policy, read_live_session_stats, split_session_cost
from dopflow.ownership import run_owned
from dopflow.protocols import TokenUsage
from dopflow.slots import MachineSlots, SlotUse, slots_dir
from dopflow.stops import stop_requested
from dopflow.tail import QUIET_SECONDS, LineDecoder, session_log_path
from dopflow.unit_plan import describe as describe_packages
from dopflow.wave_view import build_wave_view

_TAIL_BYTES = 16_384
_TAIL_LINE_CHARS = 96
_RECENT_LIMIT = 5
_BAR_WIDTH = 16
_QUOTA_BAR_WIDTH = 8


@dataclass
class StatusOptions:
    """Interactive display toggles for `render_status`."""

    show_done: bool = True
    show_unfinished: bool = True
    show_tail: bool = True
    show_events: bool = True


def soft_stop_state(runs_dir: Path, state: dict[str, Any]) -> bool | None:
    """Whether the process `state` names was asked to stop softly; None when it cannot stop that way."""
    if not state.get("soft_stop"):
        return None
    return stop_requested(runs_dir, pid=int(state["pid"]), started_at=str(state["started_at"]))


def _age_seconds(iso: str | None, now: float) -> int | None:
    if not iso:
        return None
    try:
        then = datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None
    return max(0, int(now - then))


def _compact_age(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    days, rem = divmod(max(0, seconds), 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d{hours:02d}h{minutes:02d}m"
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _since(iso: str | None, now: float) -> str:
    return _compact_age(_age_seconds(iso, now))


def _clock(iso: str | None) -> str:
    return iso[11:19] if iso and len(iso) >= 19 else "—"


def _pct(util: float | None) -> str:
    return "—" if util is None else f"{round(util * 100)}%"


def _free_at(until: float | None) -> str:
    if until is None:
        return "an unknown time"
    return datetime.fromtimestamp(until, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _countdown(until: float | None, now: float) -> str | None:
    if until is None:
        return None
    rem = int(until - now)
    if rem <= 0:
        return "now"
    return f"in {_compact_age(rem)}"


def _status_style(status: str) -> str:
    return {
        "ok": "green",
        "completed": "green",
        "running": "cyan",
        "waiting": "dim",
        "parked": "yellow",
        "interrupted": "yellow",
        "failed": "red",
        "not_started": "red",
        "closed": "dim",
    }.get(status, "")


def _status_icon(status: str) -> str:
    return {
        "ok": "✓",
        "completed": "✓",
        "running": "●",
        "waiting": "◌",
        "parked": "⏸",
        "interrupted": "⏸",
        "failed": "✗",
        "not_started": "✗",
        "closed": "×",
    }.get(status, "·")


def _progress_bar(done: int, total: int, *, width: int = _BAR_WIDTH) -> Text:
    text = Text()
    if total <= 0:
        return text
    filled = max(0, min(width, round(width * done / total)))
    text.append("[", style="dim")
    if filled:
        text.append("█" * filled, style="green")
    if width - filled:
        text.append("░" * (width - filled), style="dim")
    text.append("]", style="dim")
    text.append(f" {done}/{total}")
    return text


def _util_cell(util: float | None, stop: float | None, *, blocked: bool = False) -> Text:
    pct_text = f"{_pct(util)} / {_pct(stop)}"
    cell = Text()
    if util is None:
        cell.append("░" * _QUOTA_BAR_WIDTH, style="dim")
        cell.append(f" {pct_text}", style="dim")
        return cell
    filled = max(0, min(_QUOTA_BAR_WIDTH, round(_QUOTA_BAR_WIDTH * min(1.0, max(0.0, util)))))
    if blocked or (stop is not None and util >= stop):
        style = "red"
    elif stop is not None and util >= stop * 0.75:
        style = "yellow"
    else:
        style = "green"
    cell.append("█" * filled, style=style)
    if _QUOTA_BAR_WIDTH - filled:
        cell.append("░" * (_QUOTA_BAR_WIDTH - filled), style="dim")
    cell.append(f" {pct_text}", style=style if style == "red" else "")
    return cell


def _local_clock(until: float, now: float) -> str:
    """Local wall-clock time for `until`: `HH:MM` on the same local day, else `Mon HH:MM`."""
    target = datetime.fromtimestamp(until, tz=UTC).astimezone()
    current = datetime.fromtimestamp(now, tz=UTC).astimezone()
    if target.date() == current.date():
        return target.strftime("%H:%M")
    return target.strftime("%a %H:%M")


def _reset_text(until: float, now: float) -> str:
    """The time left until a reset and its local clock time: `in 25m00s (17:30)`."""
    return f"in {_compact_age(int(until - now))} ({_local_clock(until, now)})"


def _account_reset_until(acc: dict[str, Any], *, updated_at: float | None, now: float) -> float | None:
    resets_at = acc.get("resets_at")
    if isinstance(resets_at, (int, float)) and resets_at > 0:
        return float(resets_at)
    wait_s = acc.get("wait_seconds")
    if isinstance(wait_s, (int, float)) and wait_s > 0:
        base = updated_at if updated_at is not None else now
        return base + float(wait_s)
    return None


def _account_state(acc: dict[str, Any], *, updated_at: float | None = None, now: float | None = None) -> Text:
    blocked = bool(acc.get("blocked"))
    text = Text()
    now_s = time.time() if now is None else now
    if blocked:
        text.append(f"blocked ({acc.get('reason')})", style="red")
        until = _account_reset_until(acc, updated_at=updated_at, now=now_s)
        if until is not None:
            rem = int(until - now_s)
            if rem > 0:
                text.append(f" · {_reset_text(until, now_s)}", style="yellow")
            else:
                text.append(f" · reset {_local_clock(until, now_s)}", style="yellow")
    else:
        text.append("ready", style="green")
        for label, key in (("5h", "five_hour_resets_at"), ("7d", "seven_day_resets_at")):
            resets_at = acc.get(key)
            if isinstance(resets_at, (int, float)) and resets_at > now_s:
                text.append(f" · {label} {_reset_text(resets_at, now_s)}", style="dim")
    if note := acc.get("usage_note"):
        text.append(f" · {note}", style="dim")
    return text


def _flow_breadcrumb(run_state: RunState, *, max_steps: int = 4) -> Text:
    records = [rec for key in run_state.node_order if (rec := run_state.nodes.get(key)) is not None]
    out = Text()
    if not records:
        out.append("—", style="dim")
        return out
    trimmed = len(records) > max_steps
    shown = records[-max_steps:]
    if trimmed:
        out.append("… → ", style="dim")
    for idx, rec in enumerate(shown):
        if idx:
            out.append(" → ", style="dim")
        attempt_suffix = f"#{rec.attempt}" if rec.attempt > 1 or rec.status in {"running", "waiting"} else ""
        label = f"{rec.step_id}{attempt_suffix}"
        if rec.status == "completed":
            out.append(f"{label}✓", style="green")
        elif rec.status == "failed":
            out.append(f"{label}✗", style="red")
        elif rec.status == "waiting":
            out.append(f"{label}⏸", style="bold yellow")
        else:
            out.append(f"{label}●", style="bold cyan")
    return out


def _wave_chain(steps: list[dict[str, Any]], *, max_steps: int = 5) -> Text:
    """The wave's pools and own steps in journal order with the lane breadcrumb's marks, trimmed at its start."""
    out = Text()
    trimmed = len(steps) > max_steps
    if trimmed:
        out.append("… → ", style="dim")
    for idx, step in enumerate(steps[-max_steps:]):
        if idx:
            out.append(" → ", style="dim")
        status = str(step["status"])
        if step["kind"] == "pool":
            out.append(f"{step['node_id']} ")
            style = {"ok": "green", "failed": "red"}.get(status, "bold cyan")
            mark = {"ok": "✓", "failed": "✗"}.get(status, "●")
            out.append(f"{mark} {step['landed']}/{step['total']}", style=style)
            continue
        attempt = step["attempt"]
        suffix = f"#{attempt}" if attempt > 1 or status in {"running", "waiting"} else ""
        label = f"{step['node_id']}{suffix}"
        if status == "ok":
            out.append(f"{label}✓", style="green")
        elif status == "failed":
            out.append(f"{label}✗", style="red")
        elif status == "waiting":
            out.append(f"{label}⏸", style="bold yellow")
        else:
            out.append(f"{label}●", style="bold cyan")
    return out


def _session_log_age_seconds(run_dir: Path, current: NodeRecord | None, now: float) -> int | None:
    """Seconds since the active agent session's log file was last written, or None."""
    if current is None or current.node_type != "agent" or not current.log_path:
        return None
    log_file = session_log_path(run_dir, current.log_path)
    try:
        mtime = log_file.stat().st_mtime
    except OSError:
        return None
    return max(0, int(now - mtime))


def _last_session_line(
    run_dir: Path,
    current: NodeRecord | None,
    decoder_for: Callable[[str], LineDecoder | None],
) -> str | None:
    if current is None or not current.log_path or current.status != "running":
        return None
    log_file = session_log_path(run_dir, current.log_path)
    try:
        size = log_file.stat().st_size
        if size <= 0:
            return None
        with log_file.open("rb") as fh:
            if size > _TAIL_BYTES:
                fh.seek(size - _TAIL_BYTES)
            chunk = fh.read()
    except OSError:
        return None
    if size > _TAIL_BYTES:
        nl = chunk.find(b"\n")
        if nl >= 0:
            chunk = chunk[nl + 1 :]
    lines = [ln for ln in chunk.decode("utf-8", errors="replace").split("\n") if ln.strip()]
    if not lines:
        return None
    decode = decoder_for(current.harness) if current.harness else None
    for raw in reversed(lines):
        if decode is not None:
            try:
                decoded = decode(raw)
            except Exception:  # noqa: BLE001 - a line the decoder fails on is skipped
                decoded = None
            if not decoded or not decoded.strip():
                continue
            text = " ".join(decoded.split())
        else:
            text = " ".join(raw.split())
        if len(text) > _TAIL_LINE_CHARS:
            return text[: _TAIL_LINE_CHARS - 1] + "…"
        return text
    return None


def live_lock_wait(runs_dir: Path, run_id: str, state: RunState) -> LockWait | None:
    """The lock the run `run_id` waits for, or None: a wait lasts only while a process owns the run."""
    return state.lock_wait if state.lock_wait is not None and run_owned(runs_dir, run_id) else None


def live_quota_wait(runs_dir: Path, run_id: str, state: RunState) -> QuotaWait | None:
    """The quota the run `run_id` waits for, or None: a wait lasts only while a process owns the run."""
    return state.quota_wait if state.quota_wait is not None and run_owned(runs_dir, run_id) else None


def quota_wait_text(wait: QuotaWait, now: float) -> str:
    """The node that waits, why, and the local time at which the wait is expected to end."""
    return f"{wait.node_id} waiting: {wait.reason} · until {_local_clock(wait.until, now)}"


def slots_in_use() -> list[SlotUse]:
    """The slots held on this machine, by all runs of every process; reads only."""
    try:
        return MachineSlots(slots_dir()).usage()
    except RuntimeError:  # no home directory
        return []


def live_accounts(accounts: list[Any]) -> list[Any]:
    """The accounts of a scheduler or wave state with `active` as the machine's slot files say now,
    for each the state marks as `shared`."""
    try:
        machine = MachineSlots(slots_dir())
    except RuntimeError:  # no home directory
        return accounts
    return [
        {**a, "active": machine.held("account", str(a.get("name")))} if a.get("shared") else a for a in accounts
    ]


def slots_text(used: list[SlotUse]) -> Text:
    """One line per account or lock with a held slot: how many, and the runs that hold them."""
    text = Text("Slots in use by all runs", style="bold")
    for use in used:
        text.append(f"\n  {use.kind} {use.name}", style="cyan")
        text.append(f": {use.in_use} in use · {holders_text(use.holders)}")
    return text


def silent_step_warnings(run_dir: Path, state: RunState) -> list[str]:
    """The reported silences of the run in `run_dir` that last: the step still runs, under a process
    that owns the run, and its log was not written since."""
    reports = [rec.silent for rec in state.nodes.values() if rec.silent is not None]
    if not reports or not run_owned(run_dir.parent, run_dir.name):
        return []
    lasting: list[str] = []
    for report in reports:
        last_write = datetime.fromisoformat(report.last_write).timestamp()
        try:
            mtime = session_log_path(run_dir, report.log_path).stat().st_mtime
        except OSError:  # never written
            mtime = last_write
        if mtime <= last_write + 0.001:  # the float of the journaled time is exact to the microsecond
            lasting.append(report.warning)
    return lasting


def _runner_text(rec: NodeRecord) -> str | None:
    """Runner, model, effort and account of a node as `dop status` shows them."""
    runner = runner_label(rec.harness, rec.actual_model or rec.model, rec.effort)
    if runner is None:
        return None
    return f"{runner} ({rec.account})" if rec.account else runner


def _append_wave_row(
    block: Text,
    run_dir: Path,
    wave_state: RunState,
    current: NodeRecord,
    now: float,
    opts: StatusOptions,
    decoder_for: Callable[[str], LineDecoder | None],
) -> None:
    """The row of a wave step outside a pool: like a lane row, from the wave journal alone."""
    block.append("\n")
    block.append("wave", style="bold cyan")
    block.append("  ")
    block.append(current.step_id, style="bold")
    block.append(f"  {current.module or current.node_type}")
    if members := members_now(wave_state):
        block.append(f"  {members_text(members)}")
    elif current.status == "waiting" and current.waiting_reason:
        block.append(f"  waiting: {waiting_text(current)}", style="yellow")
    if runner := _runner_text(current):
        block.append(f"  {runner}")
    block.append(f"  run {_since(wave_state.started_at, now)}", style="dim")
    node_age = _age_seconds(current.started_at, now)
    if node_age is not None:
        block.append(f" · step {_compact_age(node_age)}", style="dim")
    if current.node_type == "agent" and current.status == "running":
        log_age = _session_log_age_seconds(run_dir, current, now)
        if log_age is not None:
            block.append(" · ", style="dim")
            if log_age >= QUIET_SECONDS:
                block.append(f"quiet {_compact_age(log_age)}", style="bold yellow")
            else:
                block.append(f"active {_compact_age(log_age)} ago", style="green" if log_age < 30 else "dim")
        elif node_age is not None and node_age >= QUIET_SECONDS:
            block.append(" · ", style="dim")
            block.append(f"quiet {_compact_age(node_age)}", style="bold yellow")
    meta = f"run {wave_state.run_id} · cost {wave_state.cost_text}"
    if wave_state.usage_text:
        meta += f" · {wave_state.usage_text}"
    block.append(f"\n  └─ {meta}", style="dim")
    if opts.show_tail and (tail_line := _last_session_line(run_dir, current, decoder_for)):
        block.append(f"\n  › {tail_line}", style="italic dim")
    changes = [ev for ev in wave_state.warning_events if isinstance(ev, ResumeConfigChangedEvent)]
    if changes:
        block.append(f"\n  {' '.join(changes[-1].summary.split())}", style="dim")


def _load_run_state_with_live(run_dir: Path) -> RunState:
    """Reconstruct a run's state and fold in live usage from any running agent session log."""
    journal = EventJournal(run_dir)
    events = journal.read_events()
    state = journal.reconstruct()
    policy = load_journaled_policy(run_dir, events)
    for rec in state.nodes.values():
        if rec.node_type != "agent" or rec.status != "running":
            continue
        stats = read_live_session_stats(run_dir, rec.log_path, rec.harness)
        if stats is None:
            continue
        if stats.tokens is not None and stats.tokens > 0:
            state.total_tokens += stats.tokens
        if stats.usage is not None:
            u = stats.usage
            cur = state.total_usage
            state.total_usage = TokenUsage(
                input=cur.input + u.input,
                output=cur.output + u.output,
                thinking=cur.thinking + u.thinking,
                cache_read=cur.cache_read + u.cache_read,
                cache_write=cur.cache_write + u.cache_write,
            )
            state.has_usage = True
        account = policy.accounts.get(rec.account) if (policy is not None and rec.account) else None
        live_cost, live_est = split_session_cost(
            account=account,
            runner_cost_usd=stats.cost_usd,
            usage=stats.usage,
            models=(stats.model, rec.actual_model, rec.model),
        )
        rec.cost_usd, rec.cost_usd_estimated = live_cost, live_est
        if live_cost is not None:
            state.total_cost_usd += live_cost
            state.has_known_cost = True
        if live_est is not None:
            state.total_cost_usd_estimated += live_est
            state.has_estimated_cost = True
    return state


def _aggregate_totals(states: list[RunState]) -> tuple[str | None, str | None]:
    known = sum(st.total_cost_usd for st in states if st.has_known_cost)
    has_known = any(st.has_known_cost for st in states)
    estimated = sum(st.total_cost_usd_estimated for st in states if st.has_estimated_cost)
    has_estimated = any(st.has_estimated_cost for st in states)
    cost_parts = [f"${known:.4f}"] if has_known else []
    if has_estimated:
        cost_parts.append(estimate_text(estimated))
    cost_text = " + ".join(cost_parts) or None

    has_usage = any(st.has_usage for st in states)
    if has_usage:
        usage = TokenUsage(
            input=sum(st.total_usage.input for st in states),
            output=sum(st.total_usage.output for st in states),
            thinking=sum(st.total_usage.thinking for st in states),
            cache_read=sum(st.total_usage.cache_read for st in states),
            cache_write=sum(st.total_usage.cache_write for st in states),
        )
        total_tok = usage.input + usage.output + usage.thinking + usage.cache_read + usage.cache_write
        tok_text: str | None = f"{_compact_tokens(total_tok)} tok" if total_tok else None
    else:
        total_tok = sum(st.total_tokens for st in states)
        tok_text = f"{_compact_tokens(total_tok)} tok" if total_tok else None
    return cost_text, tok_text


def _recent_events(
    runs_dir: Path,
    run_units: list[tuple[str, str]],
    *,
    limit: int = _RECENT_LIMIT,
) -> list[tuple[str, str, str, str]]:
    """Latest notable journal events across `run_units` as `(ts_iso, unit_id, style, summary)`."""
    collected: list[tuple[str, str, str, str]] = []
    seen_runs: set[str] = set()
    for unit_id, run_id in run_units:
        if run_id in seen_runs:
            continue
        seen_runs.add(run_id)
        journal_path = runs_dir / run_id / "events.jsonl"
        if not journal_path.is_file():
            continue
        events = EventJournal(runs_dir / run_id).read_events()
        for ev in events[-16:]:
            if isinstance(ev, RunCompletedEvent):
                if ev.ok:
                    collected.append((ev.ts, unit_id, "green", "✓ completed"))
                else:
                    msg = f"✗ failed: {ev.error}" if ev.error else "✗ failed"
                    collected.append((ev.ts, unit_id, "red", msg))
            elif isinstance(ev, RunClosedEvent):
                msg = f"× closed: {ev.reason}" if ev.reason else "× closed"
                collected.append((ev.ts, unit_id, "dim", msg))
            elif isinstance(ev, NodeCompletedEvent):
                dur = format_duration(ev.duration_ms)
                collected.append((ev.ts, unit_id, "green", f"{ev.node_id} ✓ ({dur})"))
            elif isinstance(ev, NodeFailedEvent):
                err = f": {ev.error}" if ev.error else ""
                collected.append((ev.ts, unit_id, "red", f"{ev.node_id} ✗{err}"))
            elif isinstance(ev, NodeWaitingEvent):
                collected.append((ev.ts, unit_id, "yellow", f"{ev.node_id} ⏸ {ev.reason}"))
            elif isinstance(ev, EdgeTakenEvent):
                collected.append((ev.ts, unit_id, "cyan", f"{ev.step_id} → {ev.target} ({ev.edge} #{ev.count})"))
            elif isinstance(ev, NodeStartedEvent):
                runner = runner_label(ev.harness, ev.model, ev.effort)
                extra = f" · {runner}" if runner else ""
                collected.append((ev.ts, unit_id, "dim", f"{ev.step_id}#{ev.attempt} started{extra}"))
    collected.sort(key=lambda item: item[0], reverse=True)
    return collected[:limit]


def _lane_of(unit_id: str) -> str:
    return f"lane-{unit_id}"


def unfinished_runs_table(unfinished: list[tuple[EventJournal, RunState]]) -> Any:
    """A compact rich table of unfinished runs and whether each is closed."""
    table = Table(title="Unfinished Runs", title_justify="left", box=box.SIMPLE_HEAD, padding=(0, 1))
    table.add_column("Run", no_wrap=True)
    table.add_column("Workflow")
    table.add_column("Task", no_wrap=True)
    table.add_column("Node")
    table.add_column("Status")
    for journal, run_state in unfinished:
        if run_state.status == "closed":
            status_cell = (
                f"[dim]closed: {escape(run_state.closed_reason)}[/dim]"
                if run_state.closed_reason
                else "[dim]closed[/dim]"
            )
        elif run_state.status == "interrupted" and (wait := waiting_reason(run_state)):
            status_cell = f"[yellow]interrupted: {escape(wait)}[/yellow]"
        else:
            status_cell = f"[yellow]{run_state.status}[/yellow]"
        table.add_row(
            escape(journal.run_id),
            escape(run_state.workflow or "—"),
            escape(run_state.only_task or "—"),
            escape(", ".join(m.node_id for m in members_now(run_state)) or current_node(run_state) or "—"),
            status_cell,
        )
    return table


def render_wave(
    view: dict[str, Any],
    *,
    show_done: bool = True,
    active_unit_ids: set[str] | None = None,
) -> Any:
    """A compact rich renderable of a wave view (`build_wave_view`): the wave's step, progress bar,
    each pool's units with unit run, status, lane and start order, and the units that wait."""
    head = Text()
    head.append("Wave ", style="bold")
    wave_status = "running" if view.get("live") else str(view.get("status") or "—")
    head.append(f"{view['run_id']} · workflow {view.get('workflow') or '—'} · ")
    head.append(wave_status, style=_status_style(wave_status))
    if view.get("steps"):
        head.append("\n  ")
        head.append_text(_wave_chain(view["steps"]))
    else:
        head.append(f" · step {view.get('step') or '—'}")
    parts: list[Any] = [head]

    for pool in view["pools"]:
        pool_units: list[dict[str, Any]] = pool["units"]
        done_statuses = {"ok", "failed", "parked", "closed", "not_started"}
        done_units = [u for u in pool_units if u["status"] in done_statuses]
        if pool_units:
            summary = Text()
            summary.append(f"Pool {pool['node_id']} ", style="bold")
            summary.append_text(_progress_bar(len(done_units), len(pool_units)))
            if not show_done and done_units:
                ok_n = sum(1 for u in done_units if u["status"] == "ok")
                fail_n = sum(1 for u in done_units if u["status"] in {"failed", "not_started"})
                park_n = sum(1 for u in done_units if u["status"] == "parked")
                summary.append(
                    f"  (✓ {ok_n} ok · ✗ {fail_n} fail · ⏸ {park_n} park — press 'd' to show)",
                    style="dim",
                )
            parts.append(summary)

        visible_units = [
            u
            for u in pool_units
            if (show_done or u["status"] not in done_statuses)
            and (active_unit_ids is None or u["id"] not in active_unit_ids)
        ]
        # When live lanes already list running units and done units are collapsed, avoid repeating
        # waiting-only rows that the Waiting tasks table shows separately; keep any unit with a
        # run_id or when standing alone.
        if visible_units and (active_unit_ids is None or show_done or any(u["run_id"] for u in visible_units)):
            table = Table(
                title=Text(f"Pool {pool['node_id']}") if not pool_units else None,
                title_justify="left",
                box=box.SIMPLE_HEAD,
                padding=(0, 1),
            )
            split = any(u.get("packages") for u in visible_units)
            for col in ("#", "Unit", "Unit run", "Status", "Lane", *(("Packages",) if split else ())):
                table.add_column(col, no_wrap=(col in {"#", "Unit", "Status"}))
            for u in visible_units:
                st = str(u["status"])
                st_cell = Text(f"{_status_icon(st)} {st}", style=_status_style(st))
                cells: list[Text | str] = [
                    str(u["order"]), Text(str(u["id"])), Text(u["run_id"] or "—"), st_cell, Text(u["lane"] or "—")
                ]
                if split:
                    cells.append(Text(describe_packages(u["packages"]) if u.get("packages") else "—"))
                table.add_row(*cells)
            parts.append(table)
        if pool["waiting"]:
            parts.append(Text(f"waiting by start order: {', '.join(pool['waiting'])}", style="dim"))
    return Group(*parts)


def render_status(
    runs_dir: Path,
    state: dict[str, Any],
    *,
    now: float | None = None,
    options: StatusOptions | None = None,
    decoder_for: Callable[[str], LineDecoder | None] | None = None,
) -> Any:
    """Compact htop/tmux-split rich renderable of the live scheduler state.

    Reads `state`, the run journals under `runs_dir`, and (when `options.show_tail` is enabled) the
    tail of active agent session logs via each harness's `LogDecoder`; writes nothing.
    """
    opts = options or StatusOptions()
    now = time.time() if now is None else now
    units: dict[str, dict[str, Any]] = state.get("units") or {}
    running = [u for u, info in units.items() if info.get("status") == "running"]
    done = [u for u, info in units.items() if info.get("status") in {"ok", "failed", "parked"}]
    failed = [u for u, info in units.items() if info.get("status") == "failed"]
    parked = [u for u, info in units.items() if info.get("status") == "parked"]
    waiting = state.get("waiting") or []
    alive = scheduler_alive(state)

    # Reconstruct each unit run once per frame for both aggregate totals and active lane rows.
    run_states: dict[str, RunState] = {}
    run_unit_pairs: list[tuple[str, str]] = []
    for unit_id, info in units.items():
        rid = info.get("run_id")
        if isinstance(rid, str) and rid and (runs_dir / rid / "events.jsonl").is_file():
            run_unit_pairs.append((unit_id, rid))
            if rid not in run_states:
                run_states[rid] = _load_run_state_with_live(runs_dir / rid)

    wave_view: dict[str, Any] | None = None
    if state.get("wave") and (runs_dir / str(state["wave"]) / "events.jsonl").is_file():
        wave_view = build_wave_view(runs_dir, EventJournal(runs_dir / str(state["wave"])), live=alive)
        for pool in wave_view["pools"]:
            for pu in pool["units"]:
                rid = pu.get("run_id")
                if isinstance(rid, str) and rid and (runs_dir / rid / "events.jsonl").is_file():
                    run_unit_pairs.append((str(pu["id"]), rid))
                    if rid not in run_states:
                        run_states[rid] = _load_run_state_with_live(runs_dir / rid)

    wave_state: RunState | None = None
    wave_run_id = str(state["wave"]) if wave_view is not None else ""
    if wave_view is not None:
        wave_state = _load_run_state_with_live(runs_dir / wave_run_id)
        run_unit_pairs.append(("wave", wave_run_id))

    decoders: dict[str, LineDecoder | None] = {}

    def _decoder(harness: str) -> LineDecoder | None:
        if decoder_for is not None:
            return decoder_for(harness)
        if harness not in decoders:
            decoders[harness] = harness_log_decoder(harness)
        return decoders[harness]

    # 1. Compact header + progress bar + wave totals + alerts
    lanes_cap = state.get("lanes")
    lanes_text = f"{len(running)}/{lanes_cap}" if lanes_cap is not None else f"{len(running)}/—"
    header = Text()
    header.append("Scheduler ", style="bold")
    header.append("alive" if alive else "stopped", style="bold green" if alive else "bold yellow")
    header.append(
        f" · workflow {state.get('workflow', '—')} · pid {state.get('pid', '—')} · "
        f"started {_clock(state.get('started_at'))} ({_since(state.get('started_at'), now)} ago) · "
        f"lanes {lanes_text} · land {state.get('land') or 'none'}\n"
    )
    total_units = len(done) + len(running) + len(waiting)
    if total_units:
        header.append_text(_progress_bar(len(done), total_units))
        header.append("  ")
    header.append(
        f"done {len(done)} (failed {len(failed)}, parked {len(parked)}) · "
        f"running {len(running)} · waiting {len(waiting)}"
    )
    total_cost, total_tok = _aggregate_totals(
        list(run_states.values()) + ([wave_state] if wave_state is not None and wave_run_id not in run_states else [])
    )
    if total_cost:
        header.append(f" · cost {total_cost}", style="bold")
    if total_tok:
        header.append(f" · {total_tok}", style="dim")

    for unit_id, info in units.items():
        if info.get("status") != "interrupted":
            continue
        if info.get("parked_account") is not None or info.get("parked_until") is not None:
            cd = _countdown(info.get("parked_until"), now)
            cd_part = f" ({cd})" if cd else ""
            header.append(
                f"\nparked on quota: unit {unit_id} · run {info.get('run_id') or '—'} · "
                f"account {info.get('parked_account') or '—'} frees up at {_free_at(info.get('parked_until'))}{cd_part}",
                style="bold yellow",
            )
        elif reason := (info.get("parked_reason") or info.get("error")):
            header.append(
                f"\nparked: unit {unit_id} · run {info.get('run_id') or '—'} · {reason}",
                style="bold yellow",
            )
    # a landed lane is in no list below, so its warning stands in the header
    for run_state in {**run_states, wave_run_id: wave_state}.values():
        for ev in run_state.warning_events if run_state is not None else ():
            if isinstance(ev, LandedDirtyEvent):
                header.append(f"\nwarning: {ev.warning}", style="bold yellow")
    for shown_id, shown in {**run_states, wave_run_id: wave_state}.items():
        for warning in silent_step_warnings(runs_dir / shown_id, shown) if shown is not None else ():
            header.append(f"\nwarning: {warning}", style="bold yellow")
    if alive and soft_stop_state(runs_dir, state):
        header.append(
            "\nstopping: running units finish and land, no further unit starts · dop stop --undo starts units again",
            style="bold yellow",
        )
    if not alive and state.get("stop_reason"):
        header.append(f"\nstop reason: {state['stop_reason']}", style="yellow")
    parts: list[Any] = [header]

    # 2. Wave overview (deduplicated against active lanes)
    if wave_view is not None:
        parts.append(
            render_wave(
                wave_view,
                show_done=opts.show_done,
                active_unit_ids=set(running) if running else None,
            )
        )

    # 3. Active lanes (compact full-width 2-3 line rows: readable at 80 cols and 200 cols alike)
    wave_current = current_record(wave_state) if wave_state is not None else None
    wave_quota = live_quota_wait(runs_dir, wave_run_id, wave_state) if wave_state is not None else None
    if wave_current is not None and wave_current.status not in {"running", "waiting"}:
        wave_current = None
    if running or wave_current is not None or wave_quota is not None:
        lanes_text_block = Text()
        lanes_text_block.append("Active Lanes", style="bold")
        if wave_quota is not None:
            lanes_text_block.append("\nwave", style="bold cyan")
            lanes_text_block.append(f"  {quota_wait_text(wave_quota, now)}", style="yellow")
            lanes_text_block.append(f" · waiting {_compact_age(max(0, int(now - wave_quota.since)))}", style="dim")
            lanes_text_block.append(f"\n  └─ run {wave_run_id}", style="dim")
        elif wave_state is not None and wave_current is not None:
            _append_wave_row(lanes_text_block, runs_dir / wave_run_id, wave_state, wave_current, now, opts, _decoder)
        for unit_id in running:
            info = units[unit_id]
            run_id = info.get("run_id")
            lane_name = str(info.get("lane") or _lane_of(unit_id))
            run_state = run_states.get(run_id) if isinstance(run_id, str) else None
            current = current_record(run_state) if run_state is not None else None
            wait = (
                live_lock_wait(runs_dir, run_id, run_state)
                if run_state is not None and isinstance(run_id, str)
                else None
            )
            quota = (
                live_quota_wait(runs_dir, run_id, run_state)
                if run_state is not None and isinstance(run_id, str)
                else None
            )
            # several members of a parallel step: each is named with what it waits for
            members = members_now(run_state) if run_state is not None else []
            if any(m.status == "running" for m in members):
                wait = quota = None
            # while the run waits, no step is running: the wait has its own time
            waits_since = (
                _age_seconds(wait.since, now) if wait is not None
                else max(0, int(now - quota.since)) if quota is not None
                else None
            )
            waits = wait is not None or quota is not None

            lanes_text_block.append("\n")
            lanes_text_block.append(f"{lane_name}", style="bold cyan")
            lanes_text_block.append("  ")
            lanes_text_block.append(f"{unit_id}", style="bold")
            lanes_text_block.append("  ")
            if run_state is not None:
                lanes_text_block.append_text(_flow_breadcrumb(run_state))
            else:
                lanes_text_block.append("starting…", style="dim")
            if members:
                style = "yellow" if any(m.status == "waiting" for m in members) else ""
                lanes_text_block.append(f"  {members_text(members)}", style=style)
            elif wait is not None:
                lanes_text_block.append(f"  {wait.text}", style="yellow")
            elif quota is not None:
                lanes_text_block.append(f"  {quota_wait_text(quota, now)}", style="yellow")
            elif current is not None and current.status == "waiting" and current.waiting_reason:
                lanes_text_block.append(f"  waiting: {waiting_text(current)}", style="yellow")

            if not members and current is not None and (runner := _runner_text(current)):
                lanes_text_block.append(f"  {runner}")

            run_elapsed = _since(
                run_state.started_at if run_state is not None else (info.get("since") or state.get("started_at")),
                now,
            )
            lanes_text_block.append(f"  run {run_elapsed}", style="dim")
            node_age = _age_seconds(current.started_at, now) if current is not None and not waits else None
            if waits:
                lanes_text_block.append(f" · waiting {_compact_age(waits_since)}", style="dim")
            elif node_age is not None:
                lanes_text_block.append(f" · step {_compact_age(node_age)}", style="dim")

            if not waits and current is not None and current.node_type == "agent" and current.status == "running":
                log_age = _session_log_age_seconds(runs_dir / run_id, current, now) if isinstance(run_id, str) else None
                if log_age is not None:
                    lanes_text_block.append(" · ", style="dim")
                    if log_age >= QUIET_SECONDS:
                        lanes_text_block.append(f"quiet {_compact_age(log_age)}", style="bold yellow")
                    else:
                        act_style = "green" if log_age < 30 else "dim"
                        lanes_text_block.append(f"active {_compact_age(log_age)} ago", style=act_style)
                elif node_age is not None and node_age >= QUIET_SECONDS:
                    lanes_text_block.append(" · ", style="dim")
                    lanes_text_block.append(f"quiet {_compact_age(node_age)}", style="bold yellow")

            # Second line: title, run id, cost/tokens, denials
            meta_parts: list[tuple[str, str]] = []
            if title := info.get("title"):
                meta_parts.append((str(title), "dim"))
            if run_id:
                meta_parts.append((f"run {run_id}", "dim"))
            cost_str = run_state.cost_text if run_state is not None else "—"
            usage_str = run_state.usage_text if run_state is not None else None
            cost_line = f"cost {cost_str}" + (f" · {usage_str}" if usage_str else "")
            meta_parts.append((cost_line, ""))
            if run_state is not None and run_state.total_denials:
                meta_parts.append((f"denials {run_state.total_denials}", "yellow"))
            lanes_text_block.append("\n  └─ ", style="dim")
            for idx, (piece, style) in enumerate(meta_parts):
                if idx:
                    lanes_text_block.append(" · ", style="dim")
                lanes_text_block.append(piece, style=style)

            if opts.show_tail and isinstance(run_id, str) and current is not None and not waits:
                tail_line = _last_session_line(runs_dir / run_id, current, _decoder)
                if tail_line:
                    lanes_text_block.append(f"\n  › {tail_line}", style="italic dim")
            if run_state is not None:
                for ev in run_state.warning_events:
                    if isinstance(ev, ResumeConfigChangedEvent):
                        lanes_text_block.append(f"\n  {ev.summary}", style="dim")
                    else:
                        lanes_text_block.append(f"\n  warning: {ev.warning}", style="yellow")
        parts.append(lanes_text_block)

    # 4. Accounts with visual quota bars
    accounts = live_accounts(state.get("accounts") or [])
    if accounts:
        updated_ts: float | None = None
        if isinstance(raw_updated := state.get("updated_at"), str):
            try:
                updated_ts = datetime.fromisoformat(raw_updated).timestamp()
            except ValueError:
                updated_ts = None
        table = Table(title="Accounts", title_justify="left", box=box.SIMPLE_HEAD, padding=(0, 1))
        for col in ("Account", "Runner", "Active", "5h / Stop", "7d / Stop", "State"):
            table.add_column(col, no_wrap=(col != "State"))
        for acc in accounts:
            cap = acc.get("max_concurrent")
            blocked = bool(acc.get("blocked"))
            table.add_row(
                Text(str(acc.get("name"))),
                Text(str(acc.get("harness"))),
                f"{acc.get('active', 0)}/{cap if cap else '∞'}",
                _util_cell(acc.get("five_hour_util"), acc.get("stop_five_hour"), blocked=blocked),
                _util_cell(acc.get("seven_day_util"), acc.get("stop_seven_day"), blocked=blocked),
                _account_state(acc, updated_at=updated_ts, now=now),
            )
        parts.append(table)

    if used := slots_in_use():
        parts.append(slots_text(used))

    # 5. Waiting queue
    if waiting:
        wtable = Table(title="Waiting tasks", title_justify="left", box=box.SIMPLE_HEAD, padding=(0, 1))
        wtable.add_column("Task", no_wrap=True)
        wtable.add_column("Reason")
        for item in waiting:
            task_cell = Text(str(item.get("id")))
            if item.get("moved"):
                task_cell.append(" (moved)", style="cyan")
            wtable.add_row(task_cell, Text(str(item.get("reason"))))
        parts.append(wtable)

    # 6. Recent events ticker
    if opts.show_events and run_unit_pairs:
        recent = _recent_events(runs_dir, run_unit_pairs)
        if recent:
            ev_text = Text()
            ev_text.append("Recent events", style="bold")
            for ts_iso, unit_id, style, summary in recent:
                ev_text.append(f"\n{_clock(ts_iso)}  ", style="dim")
                ev_text.append(f"{unit_id:<10} ", style="bold")
                ev_text.append(summary, style=style)
            parts.append(ev_text)

    # 7. Unfinished runs outside the active scheduler
    active_run_ids = {str(units[u]["run_id"]) for u in running if units[u].get("run_id")}
    if alive and state.get("wave"):
        active_run_ids.add(str(state["wave"]))
    unfinished = [(j, st) for j, st in find_unfinished_runs(runs_dir) if j.run_id not in active_run_ids]
    if unfinished:
        if opts.show_unfinished:
            parts.append(unfinished_runs_table(unfinished))
        else:
            parts.append(
                Text(f"+ {len(unfinished)} unfinished runs outside scheduler (press 'u' to show)", style="dim")
            )
    return Group(*parts)


def live_footer(opts: StatusOptions, *, stopping: bool | None = None) -> str:
    """One-line keybinding bar for the live interactive `dop status` screen; `stopping` is the
    process's `soft_stop_state`, and None leaves the stop key out."""
    def _on_off(flag: bool) -> str:
        return "on" if flag else "off"

    stop = "" if stopping is None else f"[s] stop:{_on_off(stopping)} · "
    return (
        f"{stop}[d] done:{_on_off(opts.show_done)} · "
        f"[u] unfinished:{_on_off(opts.show_unfinished)} · "
        f"[t] tail:{_on_off(opts.show_tail)} · "
        f"[e] events:{_on_off(opts.show_events)} · "
        "↑/↓ scroll · q quit"
    )
