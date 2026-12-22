"""Test support for packages that build on dopflow: fake runner, task and workspace providers, and
the contract test kits for `RunnerAdapter`, `TaskProvider` and `WorkspaceProvider`. Importing this
package needs no test framework."""

from dopflow.testing.fake_adapter import (
    EndOrder,
    FakeRunnerAdapter,
    fake_runner_lines,
    pool_end_order,
)
from dopflow.testing.fake_providers import FakeStatusRule, FakeTaskProvider, FakeWorkspaceProvider
from dopflow.testing.runner_contract import (
    CONTRACT_CHECKS,
    Recording,
    RecordingSpawner,
    RunnerContractCase,
    SpawnCall,
    check_runner_contract,
)
from dopflow.testing.task_provider_contract import (
    TASK_PROVIDER_CONTRACT_CHECKS,
    TaskProviderContractCase,
    check_task_provider_contract,
)
from dopflow.testing.workspace_provider_contract import (
    WORKSPACE_PROVIDER_CONTRACT_CHECKS,
    WorkspaceProviderContractCase,
    check_workspace_provider_contract,
)

__all__ = [
    "CONTRACT_CHECKS",
    "TASK_PROVIDER_CONTRACT_CHECKS",
    "WORKSPACE_PROVIDER_CONTRACT_CHECKS",
    "EndOrder",
    "FakeRunnerAdapter",
    "FakeStatusRule",
    "FakeTaskProvider",
    "FakeWorkspaceProvider",
    "Recording",
    "RecordingSpawner",
    "RunnerContractCase",
    "SpawnCall",
    "TaskProviderContractCase",
    "WorkspaceProviderContractCase",
    "check_runner_contract",
    "check_task_provider_contract",
    "check_workspace_provider_contract",
    "fake_runner_lines",
    "pool_end_order",
]
