from __future__ import annotations

from pathlib import Path

import pytest

import dopflow.cli
import dopflow.engine.core
import dopflow.harnesses
from dopflow.harnesses import resolve_harness
from dopflow_agy.harness import AgyHarness


@pytest.fixture(autouse=True)
def _no_user_policy(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Tests never read the machine's ~/.config/dopflow/policy.yaml."""
    missing: Path = tmp_path_factory.mktemp("no-user-policy") / "policy.yaml"
    monkeypatch.setattr(dopflow.cli, "DEFAULT_POLICY_PATH", missing)


@pytest.fixture(autouse=True)
def _no_live_agy_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never shell out to the host's live `agy usage` quota probe. Tests that exercise usage
    reporting monkeypatch `AgyHarness.read_usage` with fixture data."""
    monkeypatch.setattr(AgyHarness, "read_usage", lambda self, bucket=None: None)


@pytest.fixture(autouse=True)
def _one_installed_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs without policy resolve their harness as on a machine with `agy` installed alone."""

    def one(override: str | None, installed: list[str] | None = None) -> str:
        return resolve_harness(override, ["agy"] if installed is None else installed)

    monkeypatch.setattr(dopflow.engine.core, "resolve_harness", one)
    monkeypatch.setattr(dopflow.harnesses, "resolve_harness", one)
