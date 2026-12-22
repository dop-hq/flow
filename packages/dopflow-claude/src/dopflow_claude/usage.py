"""`claude -p /usage` quota reader: parses Claude Code's usage answer into a `RateWindow`.

Claude Code answers `/usage` itself, without a model call: one assistant message of model
`<synthetic>` and 0 tokens, whose text holds lines such as

    Current session: 39% used · resets Dec 11, 12:50pm (Europe/Berlin)
    Current week (all models): 57% used · resets Dec 15, 11pm (Europe/Berlin)

Other segments may stand between the utilization and the reset (`21% used · 30m of 5h · resets …`).
"Current session" is the 5 h window, "Current week (all models)" the 7 d window. The text is no
documented format: an answer without both lines is unrecognised.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dopflow.plugin import RateWindow

USAGE_CACHE_SECONDS = 60.0
"""How long one `/usage` answer (or failed probe) stands for an account before the next probe."""

USAGE_PROBE_TIMEOUT_SECONDS = 30.0
"""How long the `claude -p /usage` probe may take before it counts as failed."""

UNRECOGNISED_TEXT_LIMIT = 500
"""How many characters of an unrecognised answer a warning quotes."""

_MONTHS = {m: i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), start=1
)}
_WINDOW = (
    r"(?P<pct>\d+(?:\.\d+)?)%\s+used"
    r"(?:[^\n]*?·\s*resets\s+(?:(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2}),\s*)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>am|pm)\s*\((?P<tz>[^)]+)\))?"
)
_SESSION = re.compile(r"^\s*Current session:\s*" + _WINDOW, re.MULTILINE | re.IGNORECASE)
_WEEK = re.compile(r"^\s*Current week \(all models\):\s*" + _WINDOW, re.MULTILINE | re.IGNORECASE)

UsageProbe = Callable[[], tuple[int, str]]
"""Runs the probe; returns `(exit code, stdout)`. Raises `subprocess.TimeoutExpired` on timeout."""


class UsageUnreadable(Exception):
    """The `/usage` probe failed or its answer is not recognised; the message says which."""


def _reset_epoch(m: re.Match[str], now: float) -> int | None:
    """The reset time of a matched window as epoch seconds, the next such moment from `now`."""
    if m["hour"] is None:
        return None
    try:
        tz = ZoneInfo(m["tz"].strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None
    hour = int(m["hour"]) % 12 + (12 if m["ampm"].lower() == "pm" else 0)
    minute = int(m["min"] or 0)
    local_now = datetime.fromtimestamp(now, tz)
    if m["mon"] is None:
        at = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at.timestamp() < now - 60:
            at += timedelta(days=1)
        return int(at.timestamp())
    month = _MONTHS.get(m["mon"].capitalize())
    if month is None:
        return None
    for year in (local_now.year - 1, local_now.year, local_now.year + 1):
        try:
            at = datetime(year, month, int(m["day"]), hour, minute, tzinfo=tz)
        except ValueError:
            continue
        if at.timestamp() >= now - 86_400:  # a reset in the last day still reads as this year's
            return int(at.timestamp())
    return None


def usage_text(stdout: str) -> str:
    """The answer text of a `claude -p … --output-format stream-json` run: its assistant text,
    else its `result` string, else the raw output."""
    parts: list[str] = []
    result: str | None = None
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
        elif ev.get("type") == "result" and isinstance(ev.get("result"), str):
            result = ev["result"]
    if parts:
        return "\n".join(parts)
    return result if result is not None else stdout


def parse_claude_usage(text: str, *, now: float) -> RateWindow | None:
    """The 5 h and 7 d windows of a `/usage` answer text; None unless it holds both lines."""
    session = _SESSION.search(text)
    week = _WEEK.search(text)
    if session is None or week is None:
        return None
    return RateWindow(
        five_hour_util=float(session["pct"]) / 100,
        five_hour_resets_at=_reset_epoch(session, now),
        seven_day_util=float(week["pct"]) / 100,
        seven_day_resets_at=_reset_epoch(week, now),
    )


def default_usage_probe(
    bin: str, settings: dict[str, object], timeout_s: float = USAGE_PROBE_TIMEOUT_SECONDS
) -> UsageProbe:
    """Run `claude -p /usage` the way a session runs: dop's environment (so the account's
    `CLAUDE_CONFIG_DIR` and credentials), the session settings as `--settings`, only project
    setting sources, no MCP servers, and an empty working directory, so no user or project
    settings and no hook load."""

    def _run() -> tuple[int, str]:
        with tempfile.TemporaryDirectory(prefix="dop-claude-usage-") as tmp:
            settings_path = Path(tmp) / "claude-settings-usage.json"
            settings_path.write_text(json.dumps(settings) + "\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    bin, "-p", "/usage",
                    "--settings", str(settings_path),
                    "--setting-sources", "project",
                    "--strict-mcp-config",
                    "--output-format", "stream-json",
                    "--verbose",
                ],
                cwd=tmp,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        return proc.returncode, proc.stdout

    return _run


class ClaudeUsageReader:
    """`/usage` windows cached `ttl_s` seconds per key (the quota bucket; every claude account
    without one shares the key "", since all of them read dop's Claude Code configuration).

    `read` returns the cached window while it is fresh. A probe that fails raises
    `UsageUnreadable`; until `ttl_s` has passed, every read of that key raises the same error again
    without a probe, so each account that reads it learns why it has no window.

    The probe is a blocking subprocess (one Claude Code start-up, at most
    `USAGE_PROBE_TIMEOUT_SECONDS`): a read after the cache expired holds its caller, the router
    on the scheduler's event loop included, for that long."""

    def __init__(
        self,
        probe: UsageProbe,
        *,
        ttl_s: float = USAGE_CACHE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.probe = probe
        self.ttl_s = ttl_s
        self.clock = clock
        self._cache: dict[str, tuple[float, RateWindow | UsageUnreadable]] = {}

    def read(self, key: str) -> RateWindow | None:
        now = self.clock()
        hit = self._cache.get(key)
        if hit is None or now - hit[0] >= self.ttl_s:
            hit = (now, self._probe(now))
            self._cache[key] = hit
        if isinstance(hit[1], UsageUnreadable):
            raise UsageUnreadable(str(hit[1]))
        return hit[1]

    def _probe(self, now: float) -> RateWindow | UsageUnreadable:
        try:
            code, out = self.probe()
        except subprocess.TimeoutExpired as exc:
            return UsageUnreadable(f"claude -p /usage timed out after {exc.timeout:g} s")
        except (OSError, subprocess.SubprocessError) as exc:
            return UsageUnreadable(f"claude -p /usage did not run: {exc}")
        text = usage_text(out)
        if code != 0:
            return UsageUnreadable(
                f"claude -p /usage exited {code}: {text.strip()[:UNRECOGNISED_TEXT_LIMIT]!r}"
            )
        window = parse_claude_usage(text, now=now)
        if window is None:
            return UsageUnreadable(
                f"claude -p /usage answer not recognised: {text.strip()[:UNRECOGNISED_TEXT_LIMIT]!r}"
            )
        return window
