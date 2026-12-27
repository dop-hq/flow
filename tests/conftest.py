from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pool_orders import ORDERS, one_unit_at_a_time

import dopflow.cli
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.testing import pool_end_order


@pytest.fixture(autouse=True)
def _no_user_policy(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Tests never read the machine's ~/.config/dop*/policy.yaml or DOP_POLICY: host accounts and
    enforcement would change what a test without --policy sees."""
    missing: Path = tmp_path_factory.mktemp("no-user-policy") / "policy.yaml"
    monkeypatch.setattr(dopflow.cli, "DEFAULT_POLICY_PATH", missing)
    monkeypatch.setattr(dopflow.cli, "LEGACY_POLICY_PATH", missing)
    monkeypatch.delenv("DOP_POLICY", raising=False)


@pytest.fixture(autouse=True)
def _no_machine_slots(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """A test never uses the real state directory: the slots of the machine's runs would count for
    the test's sessions, and the test's for them."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def _no_repo_feedback(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """A test reads no feedback file unless it names one: the default `docs/evaluations/feedback.jsonl`
    of the current directory is the repository's own, and its verdicts would change every report."""
    monkeypatch.setenv("DOP_FEEDBACK", str(tmp_path_factory.mktemp("no-feedback") / "feedback.jsonl"))


@pytest.fixture(autouse=True)
def _no_repo_findings(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """A test reads or writes no findings file unless it names one: the default `.dopflow/findings.jsonl`
    of the current directory belongs to the repository."""
    monkeypatch.setenv("DOP_FINDINGS", str(tmp_path_factory.mktemp("no-findings") / "findings.jsonl"))


@pytest.fixture(autouse=True)
def _sane_terminal_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Headless shells and remote burst runners often set TERM=dumb, which makes Rich ignore
    force_terminal=True in Console tests."""
    if os.environ.get("TERM") in (None, "", "dumb"):
        monkeypatch.setenv("TERM", "xterm-256color")


@pytest.fixture(autouse=True)
def _no_live_board_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never reach an outer dopflow session's live board broker through an inherited DOP_SOCKET."""
    monkeypatch.delenv("DOP_SOCKET", raising=False)


@pytest.fixture(autouse=True)
def _one_installed_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs without policy resolve their harness as on a machine with one harness installed
    (`claude`); tests of several installed harnesses pass their own list."""
    import dopflow.engine.core
    from dopflow.harnesses import resolve_harness

    def one(override: str | None, installed: list[str] | None = None) -> str:
        return resolve_harness(override, ["claude"] if installed is None else installed)

    monkeypatch.setattr(dopflow.engine.core, "resolve_harness", one)
    monkeypatch.setattr(dopflow.cli, "resolve_harness", one, raising=False)


class _MeteredAdapter:
    """Stands in for a runner adapter billed per token, which this repository does not ship; a
    policy keeps its accounts out of automatic routes with `opt_in: true`."""

    name = "metered"
    supports_subagents = False
    default_model = "metered-default"

    def fixes_effort(self, model: str) -> bool:
        return False

    def default_effort(self, tier: str | None) -> str | None:
        return None


@pytest.fixture
def metered_adapter() -> Iterator[None]:
    """A pay-per-token adapter installed as `metered` for the test."""
    register_harness("metered", _MeteredAdapter)
    try:
        yield
    finally:
        unregister_harness("metered")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "pool_order" in metafunc.fixturenames and not metafunc.definition.get_closest_marker("order_free"):
        metafunc.parametrize("pool_order", ORDERS, indirect=True)


@pytest.fixture
def pool_order(request: pytest.FixtureRequest) -> Iterator[str]:
    """Run a pool test once with concurrent unit runs ending in start order (`forward`) and once
    in reverse start order (`reverse`), so an assertion on completion order fails in one pass.

    A test marked `order_free`, whose pool never runs two units at once, runs once and fails when
    two units do run at once."""
    order: str | None = getattr(request, "param", None)
    if order is None:
        with one_unit_at_a_time():
            yield "forward"
    else:
        with pool_end_order(order):
            yield order


@pytest.fixture(autouse=True)
def _require_pool_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test that enters a pool must run under `pool_end_order` (via the `pool_order` fixture
    or an explicit `with pool_end_order(...)`), so no pool test silently skips forward/reverse
    coverage; `order_free` keeps the fixture and its own guard."""
    from dopflow.engine import wave

    real_run_pool = wave.WaveMixin._run_pool

    async def guarded_run_pool(self: Any, *args: Any, **kwargs: Any) -> Any:
        if wave._pool_wait_hook.get() is None:
            raise AssertionError(
                "Pool test ran without the `pool_order` fixture (or `pool_end_order(...)`); "
                "add `@pytest.mark.usefixtures('pool_order')`, so it runs forward and reversed, or once "
                "with `@pytest.mark.order_free` when its pool never runs two units at once."
            )
        return await real_run_pool(self, *args, **kwargs)

    monkeypatch.setattr(wave.WaveMixin, "_run_pool", guarded_run_pool)
