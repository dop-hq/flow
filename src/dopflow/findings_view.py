"""Filtering, static rendering, and interactive curses TUI for `dop findings view` / `list`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from dopflow.choices import STATUS_FILTERS, TriageStatus
from dopflow.findings_store import CollectedFinding, load_findings, update_triage_atomic
from dopflow.plain_console import PlainTextConsole

try:
    import curses as _curses
except ImportError:  # pragma: no cover - Windows without windows-curses
    _curses = None  # type: ignore[assignment]

_CANCELLED = object()


def format_status(rec: CollectedFinding) -> str:
    """Compact triage status cell: task ID when linked, `resolved` when withdrawn, else status name."""
    if rec.withdrawn:
        return "resolved"
    if rec.triage.status == "task" and rec.triage.task:
        return rec.triage.task
    return rec.triage.status


def format_location(rec: CollectedFinding) -> str:
    """`file:line` when line is known, else `file`."""
    if rec.line:
        return f"{rec.file}:{rec.line}"
    return rec.file


def format_verdict(rec: CollectedFinding) -> str:
    """Compact agent verdict label (`rejected`, `fixed`, or `-`)."""
    if rec.verdict is None:
        return "-"
    return rec.verdict.status or "-"


def matches_filter(
    rec: CollectedFinding,
    status_filter: str = "open",
    query: str = "",
    *,
    severities: set[str] | None = None,
    nodes: set[str] | None = None,
) -> bool:
    """Whether `rec` passes status, search, severity, and node filters."""
    st = "resolved" if rec.withdrawn else rec.triage.status
    if status_filter == "open" and st not in ("new", "skipped"):
        return False
    if status_filter not in ("open", "all") and st != status_filter:
        return False
    if severities is not None and rec.severity.lower() not in severities:
        return False
    if nodes is not None and rec.source.node not in nodes:
        return False
    if query:
        q = query.lower()
        hay = " ".join(
            [
                rec.id,
                rec.file,
                rec.body,
                rec.source.task or "",
                rec.source.node,
                st,
                rec.triage.task or "",
                rec.verdict.status if rec.verdict else "",
            ]
        ).lower()
        if q not in hay:
            return False
    return True


def filter_records(
    records: Sequence[CollectedFinding],
    status_filter: str = "open",
    query: str = "",
    *,
    severities: set[str] | None = None,
    nodes: set[str] | None = None,
) -> list[CollectedFinding]:
    """Filter collected findings preserving order."""
    return [
        rec
        for rec in records
        if matches_filter(rec, status_filter, query, severities=severities, nodes=nodes)
    ]


def trunc(text: str, width: int) -> str:
    """Single-line fixed-width cell truncation with ellipsis."""
    text = text.replace("\n", " ").replace("\r", " ")
    if width <= 0:
        return ""
    if len(text) <= width:
        return text.ljust(width)
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def wrap_text(text: str, width: int) -> list[str]:
    """Word-wrap `text` into lines of at most `width` characters."""
    if width <= 4:
        return [text]
    lines: list[str] = []
    for para in text.splitlines() or [""]:
        words = para.split(" ")
        cur = ""
        for word in words:
            if not cur:
                cur = word
            elif len(cur) + 1 + len(word) <= width:
                cur += " " + word
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    return lines


def render_table(
    records: Sequence[CollectedFinding],
    *,
    status_filter: str = "open",
    query: str = "",
    severities: set[str] | None = None,
    nodes: set[str] | None = None,
    limit: int = 0,
    console: Console | None = None,
) -> None:
    """Render matching findings as a static Rich table."""
    filtered = filter_records(
        records,
        status_filter=status_filter,
        query=query,
        severities=severities,
        nodes=nodes,
    )
    rows = filtered[:limit] if limit > 0 else filtered
    out = console or PlainTextConsole()
    table = Table(show_header=True, header_style="bold", box=box.SIMPLE, pad_edge=False)
    table.add_column("ID", no_wrap=True)
    table.add_column("STATUS", no_wrap=True)
    table.add_column("SEV", no_wrap=True)
    table.add_column("VERDICT", no_wrap=True)
    table.add_column("NODE", no_wrap=True)
    table.add_column("TASK", no_wrap=True)
    table.add_column("FILE:LINE", overflow="fold")
    table.add_column("#", justify="right", no_wrap=True)
    table.add_column("BODY", overflow="fold", min_width=24)
    for rec in rows:
        sev_label = rec.severity if rec.actionable else f"{rec.severity} (info)"
        cells = (
            rec.id,
            format_status(rec),
            sev_label,
            format_verdict(rec),
            rec.source.node,
            rec.source.task or "-",
            format_location(rec),
            str(rec.last_seen.count),
            rec.body.replace("\n", " "),
        )
        # Text cells are literal: runners and boards write them, and Rich parses a str as markup
        table.add_row(*(Text(cell) for cell in cells))
    out.print(table)
    out.print(
        f"Shown {len(rows)} of {len(filtered)} matching ({len(records)} total) "
        f"[filter={status_filter}]",
        markup=False,
    )


def curses_available() -> bool:
    """Whether the Python `curses` module is available on this platform."""
    return _curses is not None


def _safe_addnstr(win: Any, y: int, x: int, text: str, max_len: int, attr: int = 0) -> None:
    if max_len <= 0 or _curses is None:
        return
    try:
        win.addnstr(y, x, text, max_len, attr)
    except _curses.error:
        pass


def _prompt_line(stdscr: Any, prompt: str, initial: str = "") -> str | object:
    """Interactive bottom-line text prompt returning `_CANCELLED` on Esc or Ctrl+C."""
    assert _curses is not None
    buf = list(initial)
    _curses.curs_set(1)
    try:
        while True:
            h, w = stdscr.getmaxyx()
            stdscr.move(h - 1, 0)
            stdscr.clrtoeol()
            text = "".join(buf)
            full = prompt + text
            visible = full[max(0, len(full) - (w - 2)) :] if w > 2 else ""
            _safe_addnstr(stdscr, h - 1, 0, visible, max(0, w - 1), _curses.A_BOLD)
            stdscr.refresh()
            ch = stdscr.get_wch()
            if ch == _curses.KEY_RESIZE:
                continue
            if ch in ("\x1b", "\x03", 27, 3):
                return _CANCELLED
            if ch in ("\n", "\r", 10, 13, _curses.KEY_ENTER):
                return "".join(buf).strip()
            if ch in ("\x7f", "\b", "\x08", _curses.KEY_BACKSPACE, 127, 8):
                if buf:
                    buf.pop()
                continue
            if isinstance(ch, str) and ch.isprintable():
                buf.append(ch)
    except KeyboardInterrupt:
        return _CANCELLED
    finally:
        _curses.curs_set(0)


def _detail_lines(rec: CollectedFinding, width: int) -> list[str]:
    src = rec.source
    ls = rec.last_seen
    wrap_w = max(10, width - 4)
    lines = [
        f"ID: {rec.id}   Severity: {rec.severity}   Actionable: {'yes' if rec.actionable else 'no'}   Status: {format_status(rec)}",
        f"File: {format_location(rec)}",
        f"Source: run={src.run_id}  task={src.task or '-'}  node={src.node}  finding_id={src.finding_id or '-'}  at={src.found_at}",
        f"Last seen: run={ls.run_id}  at={ls.found_at}  count={ls.count}",
    ]
    if rec.verdict is not None:
        lines.append(
            f"Verdict: {rec.verdict.status} (node={rec.verdict.node})  log={rec.verdict.log_path or '-'}"
        )
        if rec.verdict.reason:
            lines.extend(wrap_text(f"  Reason: {rec.verdict.reason}", wrap_w))
    if rec.triage.reason:
        lines.extend(wrap_text(f"Triage reason: {rec.triage.reason}", wrap_w))
    if rec.triage.updated_at:
        lines.append(f"Triage updated: {rec.triage.updated_at}")
    lines.append("")
    lines.extend(wrap_text(rec.body, wrap_w))
    return lines


def _draw_help(stdscr: Any) -> None:
    assert _curses is not None
    help_lines = [
        "Navigation:",
        "  ↑/↓ or j/k       Move selection up / down",
        "  PgUp / PgDn      Scroll page up / down",
        "  g / G            Jump to first / last row",
        "  ←/→ or h/l       Scroll table horizontally",
        "  Enter / Space    Open finding detail (triage keys work there too)",
        "",
        "Filter & Reload:",
        "  f                Cycle status filter (open/all/new/skipped/task/rejected)",
        "  /                Search text across ID, file, body, task, node, status",
        "  R                Reload findings JSONL from disk",
        "",
        "Triage (reloads & merges atomically on save):",
        "  s                Mark skipped",
        "  t                Link to a task ID (status=task)",
        "  r                Mark rejected (optional reason; Esc/Ctrl+C cancels)",
        "  n                Reset status to new",
        "",
        "  ?                Show this help",
        "  q                Quit",
    ]
    while True:
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        _safe_addnstr(
            stdscr,
            0,
            0,
            " dop findings view — Help  [Esc/q/Enter/? back] ".ljust(max(0, w - 1)),
            max(0, w - 1),
            _curses.A_REVERSE,
        )
        for i, line in enumerate(help_lines[: max(1, h - 2)]):
            _safe_addnstr(stdscr, 1 + i, 2, line, max(0, w - 3))
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == _curses.KEY_RESIZE:
            continue
        if ch in (27, ord("q"), ord("?"), 10, 13, _curses.KEY_ENTER):
            return


def _apply_triage_key(
    stdscr: Any,
    path: Path,
    rec: CollectedFinding,
    ch: int,
) -> tuple[list[CollectedFinding] | None, CollectedFinding, str]:
    status_map: dict[int, TriageStatus] = {
        ord("s"): "skipped",
        ord("n"): "new",
    }
    if ch in status_map:
        new_status = status_map[ch]
        updated_records, updated = update_triage_atomic(path, rec.dedup_key, status=new_status)
        return updated_records, updated, f" {updated.id} -> {new_status} (saved)"
    if ch == ord("r"):
        reason = _prompt_line(stdscr, "Reject reason (optional, Esc cancels): ")
        if reason is _CANCELLED:
            return None, rec, " cancelled"
        assert isinstance(reason, str)
        updated_records, updated = update_triage_atomic(
            path, rec.dedup_key, status="rejected", reason=reason or None
        )
        return updated_records, updated, f" {updated.id} -> rejected (saved)"
    if ch == ord("t"):
        task_id = _prompt_line(stdscr, "Task ID (e.g. TASK-1842, Esc cancels): ")
        if task_id is _CANCELLED or not isinstance(task_id, str) or not task_id:
            return None, rec, " cancelled"
        updated_records, updated = update_triage_atomic(
            path, rec.dedup_key, status="task", task=task_id
        )
        return updated_records, updated, f" {updated.id} -> task {task_id} (saved)"
    return None, rec, ""


def _draw_detail(
    stdscr: Any,
    path: Path,
    rec: CollectedFinding,
) -> tuple[list[CollectedFinding] | None, str]:
    assert _curses is not None
    scroll = 0
    current = rec
    latest_records: list[CollectedFinding] | None = None
    notice = ""
    while True:
        h, w = stdscr.getmaxyx()
        lines = _detail_lines(current, w)
        body_h = max(1, h - 2)
        scroll = max(0, min(scroll, max(0, len(lines) - body_h)))
        stdscr.erase()
        header = " Finding detail  [j/k scroll · s/t/r/n triage · Esc/q/Enter back] "
        _safe_addnstr(stdscr, 0, 0, header.ljust(max(0, w - 1)), max(0, w - 1), _curses.A_REVERSE)
        for i in range(body_h):
            idx = scroll + i
            if idx >= len(lines):
                break
            _safe_addnstr(stdscr, 1 + i, 2, lines[idx], max(0, w - 3))
        footer = notice or f" {current.id} ({format_status(current)})"
        _safe_addnstr(stdscr, h - 1, 0, footer.ljust(max(0, w - 1)), max(0, w - 1), _curses.A_REVERSE)
        notice = ""
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == _curses.KEY_RESIZE:
            continue
        if ch in (27, ord("q"), 10, 13, _curses.KEY_ENTER):
            return latest_records, notice
        if ch in (_curses.KEY_DOWN, ord("j")) and scroll + body_h < len(lines):
            scroll += 1
        elif ch in (_curses.KEY_UP, ord("k")) and scroll > 0:
            scroll -= 1
        elif ch == _curses.KEY_NPAGE:
            scroll = min(max(0, len(lines) - body_h), scroll + body_h)
        elif ch == _curses.KEY_PPAGE:
            scroll = max(0, scroll - body_h)
        elif ch in (ord("s"), ord("n"), ord("r"), ord("t")):
            updated_records, current, notice = _apply_triage_key(stdscr, path, current, ch)
            if updated_records is not None:
                latest_records = updated_records


def _run_tui(
    stdscr: Any,
    path: Path,
    initial_records: list[CollectedFinding],
    initial_filter: str,
    initial_search: str,
) -> None:
    assert _curses is not None
    _curses.curs_set(0)
    _curses.use_default_colors()
    stdscr.keypad(True)

    if _curses.has_colors():
        _curses.init_pair(1, _curses.COLOR_CYAN, -1)  # new
        _curses.init_pair(2, _curses.COLOR_YELLOW, -1)  # skipped
        _curses.init_pair(3, _curses.COLOR_GREEN, -1)  # task
        _curses.init_pair(4, _curses.COLOR_RED, -1)  # rejected
        _curses.init_pair(5, _curses.COLOR_BLACK, _curses.COLOR_WHITE)  # selected

    records = list(initial_records)
    filter_idx = STATUS_FILTERS.index(initial_filter) if initial_filter in STATUS_FILTERS else 0
    query = initial_search
    cursor = 0
    scroll_y = 0
    scroll_x = 0
    notice = ""

    cols: list[tuple[str, int, Callable[[CollectedFinding], str]]] = [
        ("ID", 10, lambda r: r.id),
        ("STATUS", 10, format_status),
        ("SEV", 6, lambda r: r.severity),
        ("VERDICT", 8, format_verdict),
        ("NODE", 12, lambda r: r.source.node),
        ("TASK", 12, lambda r: r.source.task or ""),
        ("FILE:LINE", 36, format_location),
        ("#", 3, lambda r: str(r.last_seen.count)),
        ("BODY", 80, lambda r: r.body),
    ]

    while True:
        h, w = stdscr.getmaxyx()
        status_filter = STATUS_FILTERS[filter_idx]
        filtered = filter_records(records, status_filter=status_filter, query=query)
        if cursor >= len(filtered):
            cursor = max(0, len(filtered) - 1)
        table_h = max(1, h - 3)
        if cursor < scroll_y:
            scroll_y = cursor
        elif cursor >= scroll_y + table_h:
            scroll_y = cursor - table_h + 1

        stdscr.erase()
        title = f" {path.name}  |  filter: {status_filter}  |  rows: {len(filtered)}/{len(records)}"
        if query:
            title += f"  |  search: /{query}"
        _safe_addnstr(stdscr, 0, 0, title.ljust(max(0, w - 1)), max(0, w - 1), _curses.A_REVERSE)

        header = " | ".join(trunc(name, cw) for name, cw, _ in cols)
        _safe_addnstr(stdscr, 1, 0, header[scroll_x:].ljust(max(0, w - 1)), max(0, w - 1), _curses.A_BOLD)

        for i in range(table_h):
            idx = scroll_y + i
            if idx >= len(filtered):
                break
            rec = filtered[idx]
            line_text = " | ".join(trunc(fn(rec), cw) for _, cw, fn in cols)
            visible = line_text[scroll_x:]
            attr = _curses.A_NORMAL
            if idx == cursor:
                attr = _curses.color_pair(5) if _curses.has_colors() else _curses.A_REVERSE
            elif _curses.has_colors():
                st = "resolved" if rec.withdrawn else rec.triage.status
                if st == "new":
                    attr = _curses.color_pair(1)
                elif st == "skipped":
                    attr = _curses.color_pair(2)
                elif st == "task":
                    attr = _curses.color_pair(3)
                elif st == "rejected":
                    attr = _curses.color_pair(4)
            _safe_addnstr(stdscr, 2 + i, 0, visible.ljust(max(0, w - 1)), max(0, w - 1), attr)

        footer = (
            notice
            or " ↑/↓ move  ←/→ scroll  Enter detail  / search  f filter  [s]kip [t]ask [r]eject [n]ew  [R]eload  ? help  q quit"
        )
        _safe_addnstr(stdscr, h - 1, 0, footer.ljust(max(0, w - 1)), max(0, w - 1), _curses.A_REVERSE)
        notice = ""
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == _curses.KEY_RESIZE:
            continue
        if ch == ord("q"):
            break
        if ch == ord("?"):
            _draw_help(stdscr)
        elif ch == ord("R"):
            records = load_findings(path)
            notice = f" reloaded {len(records)} record(s)"
        elif ch in (_curses.KEY_DOWN, ord("j")) and cursor + 1 < len(filtered):
            cursor += 1
        elif ch in (_curses.KEY_UP, ord("k")) and cursor > 0:
            cursor -= 1
        elif ch == _curses.KEY_NPAGE:
            cursor = min(max(0, len(filtered) - 1), cursor + table_h)
        elif ch == _curses.KEY_PPAGE:
            cursor = max(0, cursor - table_h)
        elif ch == ord("g"):
            cursor = 0
        elif ch == ord("G"):
            cursor = max(0, len(filtered) - 1)
        elif ch in (_curses.KEY_RIGHT, ord("l")):
            scroll_x += 12
        elif ch in (_curses.KEY_LEFT, ord("h")):
            scroll_x = max(0, scroll_x - 12)
        elif ch == ord("f"):
            filter_idx = (filter_idx + 1) % len(STATUS_FILTERS)
            cursor = 0
            scroll_y = 0
        elif ch == ord("/"):
            new_q = _prompt_line(stdscr, "Search (empty clears, Esc cancels): ", query)
            if new_q is not _CANCELLED and isinstance(new_q, str):
                query = new_q
                cursor = 0
                scroll_y = 0
        elif ch in (10, 13, _curses.KEY_ENTER, ord(" ")) and filtered:
            updated_records, _ = _draw_detail(stdscr, path, filtered[cursor])
            if updated_records is not None:
                records = updated_records
        elif ch in (ord("s"), ord("n"), ord("r"), ord("t")) and filtered:
            updated_records, _, notice = _apply_triage_key(stdscr, path, filtered[cursor], ch)
            if updated_records is not None:
                records = updated_records


def run_view_tui(
    path: Path,
    records: list[CollectedFinding],
    *,
    initial_filter: str = "open",
    initial_search: str = "",
) -> None:
    """Launch the interactive curses table viewer for `path`."""
    if _curses is None:
        raise RuntimeError("curses is not available in this Python environment")
    _curses.wrapper(_run_tui, path, records, initial_filter, initial_search)
