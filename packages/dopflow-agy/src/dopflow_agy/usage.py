"""`agy usage` quota reader: parses the `gemini` and `claude` buckets into `RateWindow`s (60 s cache).

A failed read is cached as long as an answer and raises `UsageUnreadable`.
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from dopflow.plugin import RateWindow

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LINE = re.compile(
    r"^(Gemini Models|Claude and GPT models)\s+(Weekly|Five Hour)\s+Limit Remaining\s+"
    r"(\d+(?:\.\d+)?)%(?:\s+(.+?))?\s*$",
    re.IGNORECASE,
)
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$")
_RESET = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})(?:\s+([A-Z]{2,5}|[+-]\d{2}:?\d{2}))?$"
)
TZ_OFFSET_MIN: dict[str, int] = {
    "UTC": 0, "GMT": 0, "CET": 60, "CEST": 120, "WET": 0, "WEST": 60, "EET": 120, "EEST": 180,
    "PST": -480, "PDT": -420, "MST": -420, "MDT": -360, "CST": -360, "CDT": -300,
    "EST": -300, "EDT": -240,
}


UNRECOGNISED_TEXT_LIMIT = 500
"""How many characters of a failed or unrecognised answer a warning quotes."""


class UsageUnreadable(Exception):
    """`agy usage` failed or its answer is not recognised; the message says which."""


def _clean(raw: str) -> str:
    return _ANSI.sub("", raw).replace("\r", "\n")


def parse_reset_seconds(text: str) -> int | None:
    """`YYYY-MM-DD HH:MM [TZ]` or ISO 8601 -> epoch seconds; None for unparseable or the `1970-01-01` placeholder."""
    text = text.strip()
    if _ISO.match(text):
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.year <= 1971:  # unused bucket placeholder
            return None
        return int(dt.timestamp())
    m = _RESET.match(text)
    if not m:
        return None
    yr, mo, dy, hr, mi, tz = m.groups()
    year = int(yr)
    if year <= 1971:  # unused bucket placeholder
        return None
    try:
        if tz and tz in TZ_OFFSET_MIN:
            tzinfo: timezone = timezone(timedelta(minutes=TZ_OFFSET_MIN[tz]))
        elif tz:
            sign = -1 if tz[0] == "-" else 1
            digits = tz[1:].replace(":", "")
            tzinfo = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))
        else:
            local = datetime(year, int(mo), int(dy), int(hr), int(mi))
            return int(local.timestamp())
        return int(datetime(year, int(mo), int(dy), int(hr), int(mi), tzinfo=tzinfo).timestamp())
    except ValueError:
        return None


def _bucket_key(label: str) -> str | None:
    lower = label.strip().lower()
    if lower.startswith("gemini"):
        return "gemini"
    if lower.startswith("claude"):
        return "claude"
    return None


def parse_agy_usage(raw: str) -> dict[str, RateWindow]:
    """Parse `agy usage` output into `{"gemini": RateWindow, "claude": RateWindow}` (present buckets only)."""
    found: dict[str, dict[str, tuple[float, int | None, bool]]] = {}
    for line in _clean(raw).split("\n"):
        m = _LINE.match(line.strip())
        if not m:
            continue
        key = _bucket_key(m.group(1))
        if key is None:
            continue
        kind = "seven_day" if m.group(2).lower() == "weekly" else "five_hour"
        remaining = max(0.0, min(100.0, float(m.group(3))))
        util = round((100.0 - remaining) / 100.0, 4)
        found.setdefault(key, {})[kind] = (util, parse_reset_seconds(m.group(4) or ""), remaining <= 0)

    out: dict[str, RateWindow] = {}
    for key, wins in found.items():
        five = wins.get("five_hour")
        seven = wins.get("seven_day")
        rejected = any(w is not None and w[2] for w in (five, seven))
        out[key] = RateWindow(
            status="rejected" if rejected else "allowed",
            five_hour_util=five[0] if five else None,
            five_hour_resets_at=five[1] if five else None,
            seven_day_util=seven[0] if seven else None,
            seven_day_resets_at=seven[1] if seven else None,
        )
    return out


UsageCommand = Callable[[], tuple[int, str]]
"""Runs `agy usage`, returning `(returncode, combined_output)`."""


def default_usage_command(bin: str = "agy", timeout_s: float = 15.0) -> UsageCommand:
    def _run() -> tuple[int, str]:
        proc = subprocess.run(
            [bin, "usage"], capture_output=True, text=True, timeout=timeout_s, check=False
        )
        return proc.returncode, f"{proc.stdout}\n{proc.stderr}"

    return _run


class AgyUsageReader:
    """Cached `agy usage` reader: an answer or a failure stands for `ttl_s` seconds.

    The command is a blocking subprocess, so a read after the cache expired holds its caller for as
    long as `agy usage` runs."""

    def __init__(
        self,
        command: UsageCommand | None = None,
        *,
        ttl_s: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.command = command or default_usage_command()
        self.ttl_s = ttl_s
        self.clock = clock
        self._cache: tuple[float, dict[str, RateWindow] | UsageUnreadable] | None = None

    def clear(self) -> None:
        self._cache = None

    def read_all(self) -> dict[str, RateWindow]:
        """The windows per bucket.

        Raises:
            UsageUnreadable: the command did not run, timed out, exited non-zero, or its answer
                holds no quota line. Until `ttl_s` has passed, a read raises the same error again
                without running the command.
        """
        now = self.clock()
        if self._cache is None or now - self._cache[0] >= self.ttl_s:
            self._cache = (now, self._run())
        data = self._cache[1]
        if isinstance(data, UsageUnreadable):
            raise UsageUnreadable(str(data))
        return data

    def _run(self) -> dict[str, RateWindow] | UsageUnreadable:
        try:
            code, out = self.command()
        except subprocess.TimeoutExpired as exc:
            return UsageUnreadable(f"agy usage timed out after {exc.timeout:g} s")
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
            return UsageUnreadable(f"agy usage did not run: {exc}")
        quoted = repr(_clean(out).strip()[:UNRECOGNISED_TEXT_LIMIT])
        if code != 0:
            return UsageUnreadable(f"agy usage exited {code}: {quoted}")
        return parse_agy_usage(out) or UsageUnreadable(f"agy usage answer not recognised: {quoted}")

    def read(self, bucket: str) -> RateWindow | None:
        """The window of `bucket`, None when the answer names none; raises as `read_all` does."""
        return self.read_all().get(bucket)

    __call__ = read
