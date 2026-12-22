"""Isolate dopflow-pm tests from host policy, Slack tokens, and ~/.dopflow-pm state."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_host_pm_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DOP_POLICY", str(tmp_path / "nonexistent-policy.yaml"))
    monkeypatch.setenv("DOP_PM_STATE_DIR", str(tmp_path / "pm-state"))
    monkeypatch.delenv("DOP_PM_SOCKET", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
