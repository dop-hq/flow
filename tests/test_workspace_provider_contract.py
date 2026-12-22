"""The WorkspaceProvider contract kit (`dopflow.testing`), run for `FakeWorkspaceProvider`, and
checks that the kit catches broken workspace providers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dopflow.protocols import Workspace
from dopflow.testing import (
    WORKSPACE_PROVIDER_CONTRACT_CHECKS,
    FakeWorkspaceProvider,
    WorkspaceProviderContractCase,
    check_workspace_provider_contract,
)
from dopflow.testing.workspace_provider_contract import (
    check_acquires_and_reuses_a_lane,
    check_disposable_copy_isolates_writes_when_supported,
)

CASES = [
    WorkspaceProviderContractCase(
        name="fake-shared",
        make_provider=lambda tmp: (FakeWorkspaceProvider(tmp / "root", shared=True), "main"),
        has_commits=False,
        resets_files=False,
    ),
    WorkspaceProviderContractCase(
        name="fake-per-lane-with-copies",
        make_provider=lambda tmp: (
            FakeWorkspaceProvider(tmp / "root", shared=False, copies=True, commits=True),
            "main",
        ),
        has_commits=True,
        resets_files=False,
    ),
]


@pytest.mark.parametrize("check", WORKSPACE_PROVIDER_CONTRACT_CHECKS, ids=lambda check: check.__name__)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_fake_workspace_provider_meets_the_contract(case: WorkspaceProviderContractCase, check: Any, tmp_path: Path) -> None:
    check(case, tmp_path)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_check_workspace_provider_contract_runs_every_check(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    check_workspace_provider_contract(case, tmp_path)


def test_the_kit_catches_broken_acquire_and_leaking_copy(tmp_path: Path) -> None:
    class MissingDir(FakeWorkspaceProvider):
        def acquire(self, lane: str, base_ref: str) -> Workspace:
            return Workspace(lane=lane, path=self.root / "never-created", base_name=base_ref, base_dir=self.root)

    missing = WorkspaceProviderContractCase(
        name="missing",
        make_provider=lambda tmp: (MissingDir(tmp / "root"), "main"),
    )
    with pytest.raises(AssertionError, match="directory"):
        check_acquires_and_reuses_a_lane(missing, tmp_path / "missing")

    class LeakingCopy(FakeWorkspaceProvider):
        def checkout_copy(self, ws: Workspace, label: str) -> Workspace:
            return ws

        def remove_copy(self, copy: Workspace) -> None:
            pass

    leaking = WorkspaceProviderContractCase(
        name="leaking",
        make_provider=lambda tmp: (LeakingCopy(tmp / "root", shared=False), "main"),
    )
    with pytest.raises(AssertionError, match="different path"):
        check_disposable_copy_isolates_writes_when_supported(leaking, tmp_path / "leaking")
