"""Live usage reading and billing-aware cost splitting for running agent sessions.

Reads session logs only through each harness's registered `SessionStatsReader` (ADR-0001 P1),
cached by `(st_size, st_mtime_ns)` so polling views (`dop status`, `dop-yard`) do not re-parse an
unchanged log on every tick.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import yaml

from dopflow.harnesses import harness_session_stats
from dopflow.journal import JournalEvent, RunStartedEvent
from dopflow.jsonl import split_lines
from dopflow.protocols import SessionStats, TokenUsage
from dopflow.schema import UNCHECKED_PLUGINS, AccountSpec, PolicySpec
from dopflow.tail import session_log_path

StatsReader = Callable[[Sequence[str]], SessionStats | None]

_CACHE: dict[Path, tuple[int, int, SessionStats | None]] = {}


def split_session_cost(
    *,
    account: AccountSpec | None,
    runner_cost_usd: float | None,
    usage: TokenUsage | None,
    models: Sequence[str | None],
) -> tuple[float | None, float | None]:
    """Split a session's dollar cost into `(cost_usd, cost_usd_estimated)`.

    For an account with `billing: subscription`, any dollar figure — whether reported by the runner
    or estimated from `account.prices` — goes into `cost_usd_estimated` and `cost_usd` stays None.
    For `billing: api` (the default), a runner-reported figure stays measured in `cost_usd`, and
    `cost_usd_estimated` is computed from `account.prices` only when the runner reports no cost.
    """
    price = account.price_of(*models) if (account is not None and usage is not None) else None
    estimated = price.estimate(usage) if (price is not None and usage is not None) else None
    if account is not None and account.billing == "subscription":
        return None, (runner_cost_usd if runner_cost_usd is not None else estimated)
    if runner_cost_usd is not None:
        return runner_cost_usd, None
    return None, estimated


def load_journaled_policy(run_dir: Path, events: list[JournalEvent]) -> PolicySpec | None:
    """Load the policy snapshot copied into `run_dir` when the run started, or None."""
    started = [ev for ev in events if isinstance(ev, RunStartedEvent) and ev.policy_file is not None]
    if not started:
        return None
    source = started[-1].policy_file
    assert source is not None
    path = (run_dir / source.copy_path).resolve()
    if not path.is_relative_to(run_dir.resolve()) or not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return PolicySpec.model_validate(data, context={UNCHECKED_PLUGINS: True})
    except (OSError, yaml.YAMLError, ValueError, TypeError):
        return None


def read_live_session_stats(
    run_dir: Path,
    log_path: str | None,
    harness: str | None,
    *,
    stats_for: Callable[[str], StatsReader | None] = harness_session_stats,
) -> SessionStats | None:
    """Read live `SessionStats` from an attempt's log through `harness`'s `SessionStatsReader`.

    Results are cached per resolved path by `(st_size, st_mtime_ns)` so unchanged logs are not
    re-parsed across refreshes. Returns None when the log is absent, unreadable, or the harness
    registers no `SessionStatsReader`.
    """
    if not log_path or not harness:
        return None
    path = session_log_path(run_dir, log_path)
    if path is None or not path.is_file():
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    resolved = path.resolve()
    cached = _CACHE.get(resolved)
    if cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
        return cached[2]
    reader = stats_for(harness)
    if reader is None:
        return None
    try:
        lines = split_lines(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    try:
        stats = reader(lines)
    except (ValueError, TypeError, KeyError):
        stats = None
    _CACHE[resolved] = (st.st_size, st.st_mtime_ns, stats)
    return stats
