"""The example plugin: contract checks, entry-point registration, and a workflow that runs on it."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import yaml

from dopflow.plugin import StatusRule
from dopflow.testing import (
    TASK_PROVIDER_CONTRACT_CHECKS,
    TaskProviderContractCase,
)
from dopflow_example_plugin.notifier import LogNotifier
from dopflow_example_plugin.provider import JsonTaskProvider


def _make(tmp_dir: Path, _status_rule: StatusRule) -> JsonTaskProvider:
    path = tmp_dir / "tasks.json"
    path.write_text(json.dumps({"tasks": [{"id": "TASK-1", "title": "First", "status": "ready"}]}))
    return JsonTaskProvider(path)


CASE = TaskProviderContractCase(name="example-json", make_provider=_make)


@pytest.mark.parametrize("check", TASK_PROVIDER_CONTRACT_CHECKS, ids=lambda c: c.__name__)
def test_the_provider_meets_the_task_provider_contract(check: Any, tmp_path: Path) -> None:
    check(CASE, tmp_path)


def test_the_distribution_registers_both_sockets() -> None:
    [notifier] = [ep for ep in entry_points(group="dopflow.notifiers") if ep.name == "example-log"]
    [provider] = [ep for ep in entry_points(group="dopflow.task_providers") if ep.name == "example-json"]
    assert notifier.dist is not None and notifier.dist.name == "dopflow-example-plugin"
    assert provider.dist is not None and provider.dist.name == "dopflow-example-plugin"
    assert notifier.load() is LogNotifier
    assert provider.load() is JsonTaskProvider


def test_the_plugin_imports_only_the_public_module() -> None:
    sources = sorted((Path(__file__).parents[1] / "src").rglob("*.py"))
    assert sources
    for source in sources:
        for line in source.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith(("import dopflow", "from dopflow")) and not stripped.startswith(
                ("from dopflow.plugin import", "from dopflow_example_plugin")
            ):
                raise AssertionError(f"{source.name} imports beyond dopflow.plugin: {stripped}")


def test_a_workflow_runs_on_the_example_task_provider_and_notifier(tmp_path: Path) -> None:
    (tmp_path / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "TASK-1", "title": "Say hello", "status": "ready"}]})
    )
    (tmp_path / "workflow.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "hello",
                "entry": "build",
                "tasks": {"provider": "example-json", "transitions": {"success": {"to": "done"}}},
                "modules": {"hello": {"type": "exec", "cmd": "echo hello"}},
                "flows": {"build": [{"use": "hello"}]},
            }
        )
    )
    (tmp_path / "policy.yaml").write_text(yaml.safe_dump({"version": 1, "notifiers": ["example-log"]}))
    log = tmp_path / "events.jsonl"
    dop = shutil.which("dop", path=str(Path(sys.executable).parent))
    assert dop is not None
    result = subprocess.run(
        [
            dop, "run", "workflow.yaml", "--policy", "policy.yaml", "--only", "TASK-1", "--harness", "claude",
            "--tasks", "tasks.json", "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"),
        ],
        check=False,
        cwd=tmp_path,
        env={"PATH": str(Path(sys.executable).parent), "HOME": str(tmp_path), "DOP_EXAMPLE_LOG": str(log)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [json.loads(line)["kind"] for line in log.read_text().splitlines()] == [
        "verify_results",
        "unit_ended",
    ]
    board = json.loads((tmp_path / "tasks.json").read_text())
    assert board["tasks"][0]["status"] == "done"
