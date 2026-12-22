"""The yaml task provider meets the TaskProvider contract kit (`dopflow.testing`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from dopflow.plugin import StatusRule
from dopflow.testing import (
    TASK_PROVIDER_CONTRACT_CHECKS,
    TaskProviderContractCase,
    check_task_provider_contract,
)
from dopflow_yaml.provider import YamlTaskProvider


def _make_yaml(tmp_dir: Path, _status_rule: StatusRule) -> YamlTaskProvider:
    tasks_file = tmp_dir / "tasks.yaml"
    tasks_file.write_text(
        yaml.safe_dump({"tasks": [{"id": "TASK-1", "title": "First task", "status": "ready"}]}),
        encoding="utf-8",
    )
    return YamlTaskProvider(tasks_file)


CASE = TaskProviderContractCase(
    name="yaml",
    make_provider=_make_yaml,
    ready_task_id="TASK-1",
    uses_status_rule=False,
    has_from_workflow=True,
)


@pytest.mark.parametrize("check", TASK_PROVIDER_CONTRACT_CHECKS, ids=lambda check: check.__name__)
def test_yaml_meets_the_task_provider_contract(check: Any, tmp_path: Path) -> None:
    check(CASE, tmp_path)


def test_check_task_provider_contract_runs_every_check(tmp_path: Path) -> None:
    check_task_provider_contract(CASE, tmp_path)
