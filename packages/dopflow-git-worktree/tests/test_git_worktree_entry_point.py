"""The dopflow-git-worktree distribution registers its workspace provider in `dopflow.workspace_providers`."""

from __future__ import annotations

import subprocess
from importlib.metadata import entry_points
from pathlib import Path

from dopflow.plugins import build_workspace_provider
from dopflow_git_worktree.workspace import GitWorktreeProvider


def test_the_distribution_registers_the_git_worktree_workspace_provider(tmp_path: Path) -> None:
    [ep] = [ep for ep in entry_points(group="dopflow.workspace_providers") if ep.name == "git-worktree"]
    assert ep.dist is not None and ep.dist.name == "dopflow-git-worktree"
    assert ep.load() is GitWorktreeProvider
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    provider = build_workspace_provider(tmp_path)
    assert isinstance(provider, GitWorktreeProvider)
