"""The dopflow-yaml distribution registers its provider in `dopflow.task_providers`."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path

import pytest

from dopflow.plugins import build_task_provider
from dopflow.schema import WorkflowSpec
from dopflow_yaml.provider import YamlTaskProvider


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "w",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"m": {"type": "exec", "cmd": "true"}},
            "flows": {"build": [{"use": "m"}]},
        }
    )


def test_the_distribution_registers_the_yaml_task_provider() -> None:
    [ep] = [ep for ep in entry_points(group="dopflow.task_providers") if ep.name == "yaml"]
    assert ep.dist is not None and ep.dist.name == "dopflow-yaml"
    assert ep.load() is YamlTaskProvider


def test_yaml_provider_finds_tasks_yaml_beside_the_workflow(tmp_path: Path) -> None:
    (tmp_path / "tasks.yaml").write_text("tasks: []\n", encoding="utf-8")
    provider = build_task_provider(
        _wf(), workflow_path=tmp_path / "workflow.yaml", tasks_path=None, repo=tmp_path / "repo"
    )
    assert isinstance(provider, YamlTaskProvider)
    assert provider.path == tmp_path / "tasks.yaml"


def test_yaml_provider_without_tasks_yaml_is_none(tmp_path: Path) -> None:
    provider = build_task_provider(
        _wf(), workflow_path=tmp_path / "workflow.yaml", tasks_path=None, repo=tmp_path
    )
    assert provider is None


def test_yaml_provider_refuses_an_explicit_tasks_path_that_does_not_exist(tmp_path: Path) -> None:
    (tmp_path / "tasks.yaml").write_text("tasks: []\n", encoding="utf-8")
    missing = tmp_path / "other.yaml"
    with pytest.raises(FileNotFoundError, match="other.yaml"):
        build_task_provider(_wf(), workflow_path=tmp_path / "workflow.yaml", tasks_path=missing, repo=tmp_path)
    assert not missing.exists()


def test_yaml_provider_takes_an_explicit_tasks_path_over_the_one_beside_the_workflow(tmp_path: Path) -> None:
    (tmp_path / "tasks.yaml").write_text("tasks: []\n", encoding="utf-8")
    other = tmp_path / "other.yaml"
    other.write_text("tasks: []\n", encoding="utf-8")
    provider = build_task_provider(
        _wf(), workflow_path=tmp_path / "workflow.yaml", tasks_path=other, repo=tmp_path
    )
    assert isinstance(provider, YamlTaskProvider) and provider.path == other
