"""The git-worktree workspace provider meets the WorkspaceProvider contract kit (`dopflow.testing`)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from dopflow.testing import (
    WORKSPACE_PROVIDER_CONTRACT_CHECKS,
    WorkspaceProviderContractCase,
    check_workspace_provider_contract,
)
from dopflow_git_worktree.workspace import GitWorktreeProvider


def _make_git_worktree(tmp_dir: Path) -> tuple[GitWorktreeProvider, str]:
    repo = tmp_dir / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, check=True)
    return GitWorktreeProvider(repo), "main"


CASE = WorkspaceProviderContractCase(
    name="git-worktree",
    make_provider=_make_git_worktree,
    has_commits=True,
    resets_files=True,
    has_from_repo=True,
)


@pytest.mark.parametrize("check", WORKSPACE_PROVIDER_CONTRACT_CHECKS, ids=lambda check: check.__name__)
def test_git_worktree_meets_the_workspace_provider_contract(check: Any, tmp_path: Path) -> None:
    check(CASE, tmp_path)


def test_check_workspace_provider_contract_runs_every_check(tmp_path: Path) -> None:
    check_workspace_provider_contract(CASE, tmp_path)
