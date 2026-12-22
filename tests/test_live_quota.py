"""The router reads an account's live quota window through its harness adapter."""

from __future__ import annotations

import inspect
from pathlib import Path

from rich.console import Console

import dopflow.cli
from dopflow.protocols import RateWindow, RunnerAdapter
from dopflow.routing import PolicyRouter
from dopflow.scheduler import render_status
from dopflow.schema import PolicySpec
from dopflow.testing import FakeRunnerAdapter

GEMINI = RateWindow(
    five_hour_util=0.4,
    five_hour_resets_at=1_700_003_600,
    seven_day_util=0.82,
    seven_day_resets_at=1_700_300_000,
)
REPORTED = RateWindow(five_hour_util=0.3, seven_day_util=0.1)



def _policy() -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "version": 1,
            "accounts": {
                "agy-gemini": {"harness": "agy", "quota_bucket": "gemini"},
                "claude-sub": {"harness": "claude", "quota_bucket": "claude"},
                "ghost-acct": {"harness": "ghost", "quota_bucket": "gemini"},
            },
        }
    )


class _AgyReader:
    def __init__(self) -> None:
        self.buckets: list[str] = []

    def read(self, bucket: str) -> RateWindow | None:
        self.buckets.append(bucket)
        return GEMINI if bucket == "gemini" else None


class _QuotaRunner(FakeRunnerAdapter):
    """A runner that reads an account's live window by its bucket, as a runner with a usage command does."""

    def __init__(self, reader: _AgyReader) -> None:
        super().__init__("agy")
        self._reader = reader

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return self._reader.read(bucket) if bucket else None


def _router(reader: _AgyReader) -> PolicyRouter:
    adapters: dict[str, RunnerAdapter] = {
        "agy": _QuotaRunner(reader),
        "claude": FakeRunnerAdapter("claude"),
    }
    return PolicyRouter(_policy(), clock=lambda: 1_700_000_000.0, adapter_of=adapters.get)


def _render(router: PolicyRouter, tmp_path: Path) -> str:
    state = {"accounts": [p.model_dump() for p in router.account_statuses()]}
    console = Console(width=300, record=True)
    console.print(render_status(tmp_path / "runs", state))
    return console.export_text()


def _row(out: str, account: str) -> str:
    return next(line for line in out.splitlines() if account in line)


def test_rate_of_reads_the_live_window_through_the_account_harness_adapter() -> None:
    reader = _AgyReader()
    router = _router(reader)
    assert router.rate_of("agy-gemini") == GEMINI
    assert reader.buckets == ["gemini"]


def test_cli_does_not_import_the_agy_usage_reader() -> None:
    assert not hasattr(dopflow.cli, "AgyUsageReader")
    assert "agy_usage" not in inspect.getsource(dopflow.cli)


def test_status_shows_the_agy_live_window_and_the_window_claude_sessions_reported(tmp_path: Path) -> None:
    reader = _AgyReader()
    router = _router(reader)
    router.report_rate("claude-sub", REPORTED)
    assert router.rate_of("claude-sub") == REPORTED
    # a runner that reads no live window: its bucket is never asked of the agy reader
    assert "claude" not in reader.buckets

    out = _render(router, tmp_path)
    assert "40% / " in _row(out, "agy-gemini") and "82% / " in _row(out, "agy-gemini")
    assert "30% / " in _row(out, "claude-sub") and "10% / " in _row(out, "claude-sub")


def test_an_account_whose_harness_is_not_installed_reads_no_live_window(tmp_path: Path) -> None:
    router = _router(_AgyReader())
    assert router.rate_of("ghost-acct") is None
    router.report_rate("ghost-acct", REPORTED)
    assert router.rate_of("ghost-acct") == REPORTED

    by_name = {s.name: s for s in router.account_statuses()}
    assert by_name["ghost-acct"].usage_note == "harness 'ghost' not installed: no live quota"
    assert by_name["agy-gemini"].usage_note is None
    assert by_name["agy-gemini"].five_hour_resets_at == GEMINI.five_hour_resets_at
    assert by_name["agy-gemini"].seven_day_resets_at == GEMINI.seven_day_resets_at
    assert "harness 'ghost' not installed: no live quota" in _row(_render(router, tmp_path), "ghost-acct")


def test_a_failing_quota_probe_does_not_crash_the_router() -> None:
    class Broken:
        def read_usage(self, bucket: str | None = None) -> RateWindow | None:
            raise RuntimeError("probe failed")

    router = PolicyRouter(_policy(), adapter_of=lambda name: Broken())  # type: ignore[arg-type,return-value]
    router.report_rate("agy-gemini", REPORTED)
    assert router.rate_of("agy-gemini") == REPORTED


def test_an_installed_adapter_that_cannot_be_built_is_not_reported_as_not_installed() -> None:
    from dopflow.harnesses import register_harness, unregister_harness

    def needy(required: str) -> RunnerAdapter:
        raise AssertionError("never built")

    pol = PolicySpec.model_validate(
        {"version": 1, "accounts": {"needy-acct": {"harness": "needy", "quota_bucket": "b"}}}
    )
    register_harness("needy", needy)  # type: ignore[arg-type]
    try:
        router = PolicyRouter(pol)
        assert router.rate_of("needy-acct") is None
        note = router.account_statuses()[0].usage_note
    finally:
        unregister_harness("needy")
    assert note == "harness 'needy' adapter cannot be built: no live quota"
