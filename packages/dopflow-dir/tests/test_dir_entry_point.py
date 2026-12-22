"""The dopflow-dir distribution registers its workspace provider in `dopflow.workspace_providers`."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path

from dopflow.plugins import build_workspace_provider
from dopflow_dir.workspace import DirWorkspaceProvider


def test_the_distribution_registers_the_dir_workspace_provider(tmp_path: Path) -> None:
    [ep] = [ep for ep in entry_points(group="dopflow.workspace_providers") if ep.name == "dir"]
    assert ep.dist is not None and ep.dist.name == "dopflow-dir"
    assert ep.load() is DirWorkspaceProvider
    provider = build_workspace_provider(tmp_path)
    assert isinstance(provider, DirWorkspaceProvider)
    assert provider.shared is True
