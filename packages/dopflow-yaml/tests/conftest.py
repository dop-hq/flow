from __future__ import annotations

from pathlib import Path

import pytest

import dopflow.cli


@pytest.fixture(autouse=True)
def _no_user_policy(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Tests never read the machine's ~/.config/dopflow/policy.yaml."""
    missing: Path = tmp_path_factory.mktemp("no-user-policy") / "policy.yaml"
    monkeypatch.setattr(dopflow.cli, "DEFAULT_POLICY_PATH", missing)
