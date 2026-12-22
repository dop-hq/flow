"""`tasks.options`: the task provider validates its own options, and `dop validate` reports a bad one
with its path in workflow.yaml."""

from __future__ import annotations

from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict, Field
from typer.testing import CliRunner

from dopflow import plugins
from dopflow.cli import app
from dopflow.plugins import build_task_provider
from dopflow.protocols import CONTRACT_VERSION, CanonicalStatus
from dopflow.schema import TaskConfig, load_workflow
from dopflow.testing import FakeTaskProvider

BASE = "version: 1\nname: t\nentry: b\nmodules: {m: {type: exec, cmd: 'true'}}\nflows: {b: [{use: m}]}\n"


class _OptionsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    board: Path | None = None
    status_map: dict[CanonicalStatus, str] = Field(default_factory=dict)
    check_criteria: bool = True


class _FakeOptionsProvider(FakeTaskProvider):
    name = "fake-opts"
    contract_version = CONTRACT_VERSION
    options_model: ClassVar[type[BaseModel]] = _OptionsModel

    def __init__(self, options: _OptionsModel, blocked_label: str | None) -> None:
        super().__init__(name="fake-opts")
        self.options = options
        self.blocked_label = blocked_label

    @classmethod
    def from_workflow(
        cls, wf: Any, *, workflow_path: Path, tasks_path: Path | None, repo: Path
    ) -> _FakeOptionsProvider:
        return cls(_OptionsModel.model_validate(wf.tasks.options), wf.tasks.blocked_label)


class _FakeNoOptionsProvider(FakeTaskProvider):
    name = "fake-plain"
    contract_version = CONTRACT_VERSION

    @classmethod
    def from_workflow(
        cls, wf: Any, *, workflow_path: Path, tasks_path: Path | None, repo: Path
    ) -> _FakeNoOptionsProvider:
        return cls(name="fake-plain")


@pytest.fixture
def _fake_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    real = plugins.entry_points

    def fake(*, group: str) -> list[EntryPoint]:
        eps = list(real(group=group))
        if group == plugins.TASK_PROVIDER_GROUP:
            eps += [
                EntryPoint(name="fake-opts", value=f"{__name__}:_FakeOptionsProvider", group=group),
                EntryPoint(name="fake-plain", value=f"{__name__}:_FakeNoOptionsProvider", group=group),
            ]
        return eps

    monkeypatch.setattr(plugins, "entry_points", fake)


def _validate(tmp_path: Path, tasks: str) -> tuple[int, str]:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(f"tasks: {tasks}\n{BASE}", encoding="utf-8")
    result = CliRunner().invoke(app, ["validate", str(wf)], env={"COLUMNS": "300"})
    return result.exit_code, " ".join(result.output.split())


def test_core_task_config_holds_no_provider_specific_option() -> None:
    assert not {"board", "status_map", "check_criteria", "tier_field"} & set(TaskConfig.model_fields)
    assert {"provider", "options", "blocked_label", "conflict_rule", "comments", "transitions"} <= set(
        TaskConfig.model_fields
    )


def test_valid_provider_options_pass(tmp_path: Path, _fake_providers: None) -> None:
    code, out = _validate(
        tmp_path,
        "{provider: fake-opts, blocked_label: blocked, "
        "options: {board: ., status_map: {blocked: Blocked}, check_criteria: false}}",
    )
    assert code == 0, out


@pytest.mark.parametrize(
    ("tasks", "path"),
    [
        ("{provider: fake-opts, options: {bord: .}}", "tasks.options.bord"),
        ("{provider: fake-opts, options: {check_criteria: maybe}}", "tasks.options.check_criteria"),
        ("{provider: fake-opts, options: {status_map: {finished: Done}}}", "tasks.options.status_map.finished"),
    ],
)
def test_validate_reports_a_bad_provider_option_with_its_path(
    tmp_path: Path, _fake_providers: None, tasks: str, path: str
) -> None:
    code, out = _validate(tmp_path, tasks)
    assert code == 1, out
    assert "workflow invalid" in out
    assert path in out
    assert "fake-opts" in out


def test_a_provider_without_options_rejects_any(tmp_path: Path, _fake_providers: None) -> None:
    code, out = _validate(tmp_path, "{provider: fake-plain, options: {board: .}}")
    assert code == 1, out
    assert "tasks.options.board" in out
    assert "takes no options" in out


@pytest.mark.parametrize("key", ["board", "status_map", "check_criteria"])
def test_a_provider_option_outside_tasks_options_names_where_it_goes(
    tmp_path: Path, _fake_providers: None, key: str
) -> None:
    value = {"board": ".", "status_map": "{}", "check_criteria": "false"}[key]
    code, out = _validate(tmp_path, f"{{provider: fake-opts, {key}: {value}}}")
    assert code == 1, out
    assert f"tasks.options.{key}" in out


def test_an_unknown_core_task_setting_fails(tmp_path: Path, _fake_providers: None) -> None:
    code, out = _validate(tmp_path, "{provider: fake-plain, tier_field: tier}")
    assert code == 1, out
    assert "tier_field" in out


def test_options_reach_the_provider(tmp_path: Path, _fake_providers: None) -> None:
    wf = tmp_path / "wf" / "workflow.yaml"
    wf.parent.mkdir()
    wf.write_text(
        "tasks: {provider: fake-opts, blocked_label: waiting, options: "
        "{board: ../elsewhere, status_map: {in_review: Review}, check_criteria: false}}\n" + BASE,
        encoding="utf-8",
    )
    provider = build_task_provider(load_workflow(wf), workflow_path=wf, tasks_path=None, repo=tmp_path / "repo")
    assert isinstance(provider, _FakeOptionsProvider)
    assert provider.options.board == Path("../elsewhere")
    assert provider.options.status_map == {"in_review": "Review"}
    assert provider.options.check_criteria is False
    assert provider.blocked_label == "waiting"


def _example_workflows() -> list[Path]:
    from tracked_files import tracked

    return [p for p in tracked("dopflow.yaml", "examples/*.yaml") if "flows:" in p.read_text(encoding="utf-8")]


@pytest.mark.parametrize("workflow", _example_workflows(), ids=lambda p: p.name)
def test_every_example_workflow_validates(workflow: Path) -> None:
    result = CliRunner().invoke(app, ["validate", str(workflow)], env={"COLUMNS": "300"})
    assert result.exit_code == 0, result.output
