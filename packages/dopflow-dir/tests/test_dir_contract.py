"""The dir workspace provider meets the WorkspaceProvider contract kit (`dopflow.testing`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dopflow.testing import (
    WORKSPACE_PROVIDER_CONTRACT_CHECKS,
    WorkspaceProviderContractCase,
    check_workspace_provider_contract,
)
from dopflow_dir.workspace import DirWorkspaceProvider

CASES = [
    WorkspaceProviderContractCase(
        name="dir-shared",
        make_provider=lambda tmp: (DirWorkspaceProvider(tmp / "root", shared=True), "HEAD"),
        has_commits=False,
        resets_files=False,
        has_from_repo=True,
    ),
    WorkspaceProviderContractCase(
        name="dir-per-lane",
        make_provider=lambda tmp: (DirWorkspaceProvider(tmp / "root", shared=False), "HEAD"),
        has_commits=False,
        resets_files=False,
        has_from_repo=True,
    ),
]


@pytest.mark.parametrize("check", WORKSPACE_PROVIDER_CONTRACT_CHECKS, ids=lambda check: check.__name__)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_dir_meets_the_workspace_provider_contract(
    case: WorkspaceProviderContractCase, check: Any, tmp_path: Path
) -> None:
    check(case, tmp_path)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_check_workspace_provider_contract_runs_every_check(
    case: WorkspaceProviderContractCase, tmp_path: Path
) -> None:
    check_workspace_provider_contract(case, tmp_path)
