"""Contract kit for `RunnerAdapter`s: a fake `ProcessSpawner` that replays recorded runner output,
and checks of the behaviour `dopflow.plugin.RunnerAdapter` promises.

An adapter package describes its adapter in a `RunnerContractCase` (a factory taking the spawner,
plus a recorded successful session and a recorded limit hit of its runner) and runs every check,
for example with pytest:

    @pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda c: c.__name__)
    def test_contract(check, tmp_path):
        check(MY_CASE, tmp_path)

A check returns None when the adapter meets that point and raises AssertionError when it does not.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dopflow.jsonl import split_lines
from dopflow.plugin import (
    LineCallback,
    ProcessResult,
    ProcessSpawner,
    RunnerAdapter,
    SessionRequest,
    SessionResult,
)

SANDBOX_PREFIX = ["contract-box", "--access", "worktree-write", "--"]
WITHHELD = ["CONTRACT_TOKEN", "SSH_AUTH_SOCK"]


@dataclass
class Recording:
    """Recorded output of one runner process: its stdout lines, exit code and stderr."""

    lines: list[str]
    returncode: int = 0
    stderr: str = ""

    @classmethod
    def from_file(cls, path: Path, *, returncode: int = 0, stderr: str = "") -> Recording:
        lines = [ln for ln in split_lines(path.read_text(encoding="utf-8")) if ln.strip()]
        return cls(lines=lines, returncode=returncode, stderr=stderr)


@dataclass
class SpawnCall:
    """One process the adapter asked the spawner for."""

    argv: list[str]
    cwd: Path
    env: dict[str, str]
    withhold_credentials: list[str] | None
    stdin: str | None = None


@dataclass
class RecordingSpawner:
    """Fake `ProcessSpawner`: records each call and replays `recording` line by line to `on_line`.

    With `cancel_after` set it streams that many lines and then raises `asyncio.CancelledError`,
    as the default spawner does when the engine cancels a session."""

    recording: Recording
    cancel_after: int | None = None
    calls: list[SpawnCall] = field(default_factory=list)

    async def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: dict[str, str],
        on_line: LineCallback | None = None,
        withhold_credentials: Sequence[str] | None = None,
        stdin: str | None = None,
    ) -> ProcessResult:
        self.calls.append(
            SpawnCall(
                argv=list(argv),
                cwd=cwd,
                env=dict(env),
                withhold_credentials=None if withhold_credentials is None else list(withhold_credentials),
                stdin=stdin,
            )
        )
        for n, line in enumerate(self.recording.lines):
            if self.cancel_after is not None and n >= self.cancel_after:
                raise asyncio.CancelledError
            if on_line is not None:
                on_line(line)
        if self.cancel_after is not None:
            raise asyncio.CancelledError
        return ProcessResult(
            returncode=self.recording.returncode, lines=list(self.recording.lines), stderr=self.recording.stderr
        )


@dataclass
class RunnerContractCase:
    """An adapter under the contract.

    `make_adapter(spawner, tmp_dir)` builds the adapter so that it spawns its runner through
    `spawner`; `tmp_dir` is a fresh directory for any files of its own. `ok` is a recorded
    successful session that reports a session id and tokens; `limit` a recorded session that hit
    a usage limit. `cumulative_totals` says whether the runner reports session-cumulative figures
    on a resumed session (the adapter then subtracts `SessionRequest.prior_*`)."""

    name: str
    make_adapter: Callable[[ProcessSpawner, Path], RunnerAdapter]
    ok: Recording
    limit: Recording
    cumulative_totals: bool


def _request(tmp_path: Path, **kwargs: Any) -> SessionRequest:
    cwd = tmp_path / "lane"
    cwd.mkdir(parents=True, exist_ok=True)
    return SessionRequest(
        cwd=cwd, prompt="contract prompt", model="contract-model", artifacts_dir=tmp_path / "artifacts", **kwargs
    )


def _run(
    case: RunnerContractCase, tmp_path: Path, spawner: RecordingSpawner, req: SessionRequest, events: list[dict[str, Any]] | None = None
) -> SessionResult:
    own = tmp_path / "adapter"
    own.mkdir(parents=True, exist_ok=True)
    adapter = case.make_adapter(spawner, own)
    on_event = events.append if events is not None else None
    return asyncio.run(adapter.run(req, on_event=on_event))


def _fresh(tmp_path: Path, label: str) -> Path:
    path = tmp_path / label
    path.mkdir(parents=True, exist_ok=False)
    return path


def check_declares_its_capabilities(case: RunnerContractCase, tmp_path: Path) -> None:
    """The adapter names itself and declares `supports_subagents`, `applies_sandbox`,
    `withholds_credentials` and `merges_settings` as booleans (an absent flag reads as False), its `default_model`, and
    answers `fixes_effort` and `default_effort` for the router."""
    base = _fresh(tmp_path, "caps")
    adapter = case.make_adapter(RecordingSpawner(case.ok), base)
    assert isinstance(adapter.name, str) and adapter.name, "adapter.name is a non-empty string"
    assert isinstance(adapter.supports_subagents, bool), "supports_subagents is a bool"
    assert isinstance(adapter.default_model, str) and adapter.default_model, "default_model is a non-empty string"
    assert isinstance(adapter.fixes_effort(adapter.default_model), bool), "fixes_effort returns a bool"
    for tier in (None, "mechanical", "standard", "reasoning"):
        effort = adapter.default_effort(tier)
        assert effort is None or isinstance(effort, str), "default_effort returns a string or None"
    for flag in ("applies_sandbox", "withholds_credentials", "merges_settings"):
        assert isinstance(getattr(adapter, flag, False), bool), f"{flag} is a bool"


def check_spawns_through_the_sandbox(case: RunnerContractCase, tmp_path: Path) -> None:
    """An adapter with `applies_sandbox` spawns its session as `SessionRequest.confined(argv)`."""
    base = _fresh(tmp_path, "sandbox")
    adapter = case.make_adapter(RecordingSpawner(case.ok), base)
    if not getattr(adapter, "applies_sandbox", False):
        return
    plain = RecordingSpawner(case.ok)
    _run(case, base / "plain", plain, _request(base / "plain"))
    boxed = RecordingSpawner(case.ok)
    req = _request(base / "boxed", wrap_argv=lambda argv: [*SANDBOX_PREFIX, *argv])
    _run(case, base / "boxed", boxed, req)
    assert len(plain.calls) == 1 and len(boxed.calls) == 1, "one process per session"
    assert plain.calls[0].argv[: len(SANDBOX_PREFIX)] != SANDBOX_PREFIX
    assert boxed.calls[0].argv[: len(SANDBOX_PREFIX)] == SANDBOX_PREFIX, (
        f"the session process runs through SessionRequest.confined: {boxed.calls[0].argv}"
    )
    assert boxed.calls[0].argv[len(SANDBOX_PREFIX) :][0] == plain.calls[0].argv[0], (
        "the sandbox wraps the runner's own argv"
    )


def _reaches_the_session(call: SpawnCall, marker: str) -> bool:
    """Whether `marker` reaches the spawned session: in its argv, its env, or a file its argv names."""
    if any(marker in arg for arg in call.argv) or any(marker in value for value in call.env.values()):
        return True
    for arg in call.argv:
        path = Path(arg) if Path(arg).is_absolute() else call.cwd / arg
        try:
            if path.is_file() and marker in path.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            continue
    return False


def check_merges_extra_settings(case: RunnerContractCase, tmp_path: Path) -> None:
    """An adapter with `merges_settings` hands what `SessionRequest.settings_files` and
    `SessionRequest.hooks` hold to the session it spawns: in its argv, its env, or a file its argv
    names."""
    base = _fresh(tmp_path, "settings")
    adapter = case.make_adapter(RecordingSpawner(case.ok), base)
    if not getattr(adapter, "merges_settings", False):
        return
    file_marker, hook_marker = "contract-settings-marker", "contract-hook-marker"
    settings_file = base / "extra-settings.json"
    settings_file.write_text(f'{{"env": {{"CONTRACT_SETTING": "{file_marker}"}}}}', encoding="utf-8")
    hooks = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": hook_marker}]}]}
    spawner = RecordingSpawner(case.ok)
    _run(case, base, spawner, _request(base, settings_files=[settings_file], hooks=hooks))
    assert len(spawner.calls) == 1, "one process per session"
    call = spawner.calls[0]
    assert _reaches_the_session(call, file_marker), (
        "the content of SessionRequest.settings_files reaches the session it spawns"
    )
    assert _reaches_the_session(call, hook_marker), "SessionRequest.hooks reach the session it spawns"


def check_hands_withheld_credentials_to_the_spawner(case: RunnerContractCase, tmp_path: Path) -> None:
    """An adapter with `withholds_credentials` hands `SessionRequest.withheld_credentials` to its
    spawner, and None when the request withholds nothing."""
    base = _fresh(tmp_path, "credentials")
    adapter = case.make_adapter(RecordingSpawner(case.ok), base)
    if not getattr(adapter, "withholds_credentials", False):
        return
    isolated = RecordingSpawner(case.ok)
    _run(case, base / "isolated", isolated, _request(base / "isolated", withheld_credentials=list(WITHHELD)))
    assert isolated.calls[0].withhold_credentials == WITHHELD, (
        f"the spawner gets the withheld variables: {isolated.calls[0].withhold_credentials}"
    )
    assert not set(WITHHELD) & set(isolated.calls[0].env), "the adapter adds no withheld variable itself"
    open_ = RecordingSpawner(case.ok)
    _run(case, base / "open", open_, _request(base / "open"))
    assert open_.calls[0].withhold_credentials is None, "a request without isolation withholds nothing"


def check_reports_a_recorded_session(case: RunnerContractCase, tmp_path: Path) -> None:
    """The recorded successful session ends ok with its session id and tokens; the adapter
    announces the session through `on_event` and writes the runner's output to `log_path`."""
    base = _fresh(tmp_path, "ok")
    log = base / "logs" / "session.jsonl"
    events: list[dict[str, Any]] = []
    res = _run(case, base, RecordingSpawner(case.ok), _request(base, log_path=log), events)
    assert res.ok and res.end_kind == "ok", f"recorded session ends ok: {res.end_kind} {res.error}"
    assert res.error is None
    assert res.session_id, "the session id the runner reported"
    assert res.tokens > 0, "the tokens the runner reported"
    sessions = [ev for ev in events if ev.get("type") == "session"]
    assert sessions and sessions[0].get("session_id") == res.session_id, f"a session event: {events}"
    assert log.is_file(), "the session log at log_path"
    assert split_lines(log.read_text(encoding="utf-8")) == case.ok.lines, "the log holds the runner's lines"


def check_subtracts_prior_totals(case: RunnerContractCase, tmp_path: Path) -> None:
    """On a resumed session the result holds this attempt's figures: an adapter whose runner
    reports session-cumulative totals subtracts `prior_*`; one whose runner reports per-attempt
    figures leaves them as reported."""
    base = _fresh(tmp_path, "prior")
    full = _run(case, base / "first", RecordingSpawner(case.ok), _request(base / "first"))
    prior_tokens = max(1, full.tokens // 3)
    prior_cached = full.cached_tokens // 3
    prior_cost = (full.cost_usd or 0.0) / 3
    resumed_req = _request(
        base / "resumed",
        resume_session_id=full.session_id,
        prior_tokens=prior_tokens,
        prior_cached_tokens=prior_cached,
        prior_cost_usd=prior_cost,
    )
    resumed = _run(case, base / "resumed", RecordingSpawner(case.ok), resumed_req)
    if case.cumulative_totals:
        assert resumed.tokens == full.tokens - prior_tokens, f"tokens: {resumed.tokens} of {full.tokens}"
        assert resumed.cached_tokens == full.cached_tokens - prior_cached, "cached tokens"
        if full.cost_usd is not None:
            assert resumed.cost_usd is not None and math.isclose(resumed.cost_usd, full.cost_usd - prior_cost)
        over = _request(base / "over", prior_tokens=full.tokens + 1, prior_cost_usd=(full.cost_usd or 0) + 1)
        beyond = _run(case, base / "over", RecordingSpawner(case.ok), over)
        assert beyond.tokens >= 0 and (beyond.cost_usd is None or beyond.cost_usd >= 0), "never negative"
    else:
        assert (resumed.tokens, resumed.cached_tokens, resumed.cost_usd) == (
            full.tokens,
            full.cached_tokens,
            full.cost_usd,
        ), "per-attempt figures stay as reported"


def check_ends_limit_on_a_usage_limit(case: RunnerContractCase, tmp_path: Path) -> None:
    """The recorded limit hit ends `end_kind="limit"`, not ok, with an error."""
    base = _fresh(tmp_path, "limit")
    res = _run(case, base, RecordingSpawner(case.limit), _request(base))
    assert not res.ok and res.end_kind == "limit", f"limit hit ends limit: {res.end_kind} {res.error}"
    assert res.error


def check_ends_cancelled_when_the_runner_is_stopped(case: RunnerContractCase, tmp_path: Path) -> None:
    """A runner stopped by SIGTERM or SIGINT, before it reported a result, ends
    `end_kind="cancelled"`."""
    base = _fresh(tmp_path, "stopped")
    first = case.ok.lines[:1]
    for code in (-15, 143, -2, 130):
        stopped = RecordingSpawner(Recording(lines=first, returncode=code))
        res = _run(case, base / str(code), stopped, _request(base / str(code)))
        assert not res.ok and res.end_kind == "cancelled", f"exit {code} ends cancelled: {res.end_kind}"


def check_propagates_cancellation(case: RunnerContractCase, tmp_path: Path) -> None:
    """A session the engine cancels raises `asyncio.CancelledError` out of `run`, and the lines
    the runner wrote until then are in the session log."""
    base = _fresh(tmp_path, "cancel")
    log = base / "logs" / "session.jsonl"
    spawner = RecordingSpawner(case.ok, cancel_after=1)
    try:
        _run(case, base, spawner, _request(base, log_path=log))
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("run returned a result for a cancelled session")
    assert split_lines(log.read_text(encoding="utf-8")) == case.ok.lines[:1], "the log keeps the lines so far"


CONTRACT_CHECKS: list[Callable[[RunnerContractCase, Path], None]] = [
    check_declares_its_capabilities,
    check_spawns_through_the_sandbox,
    check_hands_withheld_credentials_to_the_spawner,
    check_merges_extra_settings,
    check_reports_a_recorded_session,
    check_subtracts_prior_totals,
    check_ends_limit_on_a_usage_limit,
    check_ends_cancelled_when_the_runner_is_stopped,
    check_propagates_cancellation,
]


def check_runner_contract(case: RunnerContractCase, tmp_path: Path) -> None:
    """Run every check of `CONTRACT_CHECKS` against `case`, each in a directory of its own."""
    for check in CONTRACT_CHECKS:
        check(case, tmp_path / check.__name__)
