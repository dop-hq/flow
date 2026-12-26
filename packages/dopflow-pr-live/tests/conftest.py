"""Isolate dopflow-pr-live tests from host policy and forge settings."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_host_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DOP_POLICY", str(tmp_path / "nonexistent-policy.yaml"))
    for name in ("DOP_RUNS_DIR", "DOP_FORGE_CMD", "DOP_LIVE_PR_BRANCH", "DOP_LIVE_PR_LABEL"):
        monkeypatch.delenv(name, raising=False)
