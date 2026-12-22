"""The contract version of `dopflow.protocols`: every registry refuses an adapter built against
an incompatible version when it loads it, `dop run` stops before its first node, and `dop plan`
shows the loaded adapters with their versions."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

import dopflow.harnesses as harnesses_mod
from dopflow import plugins, sandboxes
from dopflow.cli import app
from dopflow.harnesses import build_harness, register_harness, unregister_harness
from dopflow.plugins import (
    TASK_PROVIDER_GROUP,
    WORKSPACE_PROVIDER_GROUP,
    ContractMismatch,
    check_contract,
    contract_compatible,
)
from dopflow.protocols import CONTRACT_VERSION
from dopflow.schema import WorkflowSpec

MAJOR, MINOR = (int(part) for part in CONTRACT_VERSION.split("."))
NEXT_MAJOR = f"{MAJOR + 1}.0"
NEWER_MINOR = f"{MAJOR}.{MINOR + 1}"


def _adapter(version: str | None) -> type:
    """An adapter class built against contract `version` (None: one that declares none)."""
    return type("_Adapter", (), {} if version is None else {"contract_version": version})


class _EntryPoint:
    def __init__(self, name: str, target: object) -> None:
        self.name = name
        self._target = target

    def load(self) -> object:
        return self._target


def _with_entry_point(monkeypatch: pytest.MonkeyPatch, module: Any, group: str, name: str, target: object) -> None:
    """Install `target` as `name` in entry point `group`, as `module` reads the entry points."""

    def fake(*, group: str) -> list[Any]:
        return [*entry_points(group=group), *([_EntryPoint(name, target)] if group == installed_in else [])]

    installed_in = group
    monkeypatch.setattr(module, "entry_points", fake)


# ------------------------------------------------------------------ the version rule


def test_protocols_declares_a_major_minor_contract_version() -> None:
    assert MAJOR >= 1 and MINOR >= 0


@pytest.mark.parametrize(
    ("declared", "ok"),
    [
        (CONTRACT_VERSION, True),
        (f"{MAJOR}.0", True),
        (NEWER_MINOR, False),
        (NEXT_MAJOR, False),
        (f"{MAJOR - 1}.9", False),
        ("1", False),
        ("one.zero", False),
    ],
)
def test_an_adapter_runs_on_the_same_major_and_no_newer_minor(declared: str, ok: bool) -> None:
    assert contract_compatible(declared) is ok


def test_the_refusal_names_adapter_its_version_and_the_core_version() -> None:
    with pytest.raises(ContractMismatch) as exc:
        check_contract("runner adapter", "future", _adapter(NEXT_MAJOR))
    msg = str(exc.value)
    assert "runner adapter 'future'" in msg and NEXT_MAJOR in msg and CONTRACT_VERSION in msg


def test_an_adapter_that_declares_no_version_is_refused() -> None:
    with pytest.raises(ContractMismatch, match=r"task provider 'bare' declares no contract version"):
        check_contract("task provider", "bare", _adapter(None))


def test_every_adapter_installed_with_dopflow_declares_the_core_version() -> None:
    groups = (TASK_PROVIDER_GROUP, WORKSPACE_PROVIDER_GROUP, harnesses_mod.HARNESS_GROUP, sandboxes.SANDBOX_GROUP)
    for group in groups:
        for ep in entry_points(group=group):
            assert getattr(ep.load(), "contract_version", None) == CONTRACT_VERSION, ep


# ------------------------------------------------------------------ each registry checks on load


@pytest.mark.parametrize("version", [NEXT_MAJOR, NEWER_MINOR])
def test_the_task_provider_registry_refuses_an_incompatible_provider(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    _with_entry_point(monkeypatch, plugins, TASK_PROVIDER_GROUP, "future", _adapter(version))
    # the workflow schema loads the provider to validate `tasks.options`, so the refusal comes there
    with pytest.raises(ContractMismatch, match=rf"task provider 'future' is built against contract {version}"):
        WorkflowSpec.model_validate(
            {"name": "w", "tasks": {"provider": "future"}, "modules": {"m": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "m"}]}}
        )


def test_the_workspace_provider_registry_refuses_an_incompatible_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_entry_point(monkeypatch, plugins, WORKSPACE_PROVIDER_GROUP, "dir", _adapter(NEXT_MAJOR))
    with pytest.raises(ContractMismatch, match=r"workspace provider 'dir' is built against contract"):
        plugins.build_workspace_provider(tmp_path)


def test_the_sandbox_registry_refuses_an_incompatible_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_entry_point(monkeypatch, sandboxes, sandboxes.SANDBOX_GROUP, "future", _adapter(NEXT_MAJOR))
    with pytest.raises(ContractMismatch, match=r"sandbox provider 'future' is built against contract"):
        sandboxes.load_sandbox("future")


def test_the_harness_registry_refuses_an_incompatible_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_entry_point(monkeypatch, harnesses_mod, harnesses_mod.HARNESS_GROUP, "future", _adapter(NEXT_MAJOR))
    with pytest.raises(ContractMismatch, match=r"runner adapter 'future' is built against contract"):
        build_harness("future")


def test_the_harness_registry_refuses_an_incompatible_registration() -> None:
    with pytest.raises(ContractMismatch, match=r"runner adapter 'future'"):
        register_harness("future", _adapter(NEXT_MAJOR))
    unregister_harness("future")


# ------------------------------------------------------------------ dop run and dop plan


def _files(tmp_path: Path, policy: dict[str, Any] | None) -> list[str]:
    wf = {
        "name": "contract-demo",
        "tasks": {"provider": "yaml"},
        "modules": {"first": {"type": "exec", "cmd": "touch first-node-ran"}},
        "flows": {"build": [{"use": "first"}]},
    }
    (tmp_path / "workflow.yaml").write_text(yaml.safe_dump(wf), encoding="utf-8")
    (tmp_path / "tasks.yaml").write_text(
        yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8"
    )
    args = [
        str(tmp_path / "workflow.yaml"), "--tasks", str(tmp_path / "tasks.yaml"),
        "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"),
    ]
    if policy is not None:
        (tmp_path / "policy.yaml").write_text(yaml.safe_dump(policy), encoding="utf-8")
        args += ["--policy", str(tmp_path / "policy.yaml")]
    return args


@pytest.mark.parametrize(
    "policy", [None, {"accounts": {"main": {"harness": "future", "models": {"default": "m"}}}}]
)
def test_dop_run_with_a_harness_of_another_major_version_stops_before_the_first_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any] | None
) -> None:
    _with_entry_point(monkeypatch, harnesses_mod, harnesses_mod.HARNESS_GROUP, "future", _adapter(NEXT_MAJOR))
    args = ["run", *_files(tmp_path, policy), "--only", "T-1"]
    if policy is None:
        args += ["--harness", "future"]
    res = CliRunner().invoke(app, args, env={"COLUMNS": "300"})
    assert res.exit_code == 1, res.output
    assert "run setup failed" in res.output
    assert f"runner adapter 'future' is built against contract {NEXT_MAJOR}" in res.output
    assert f"dopflow core is at contract {CONTRACT_VERSION}" in res.output
    assert not (tmp_path / "first-node-ran").exists()
    assert not list((tmp_path / "runs").glob("*/events.jsonl"))


def test_dop_plan_shows_the_loaded_adapters_with_their_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plugins, "_LOADED", {})
    _with_entry_point(monkeypatch, harnesses_mod, harnesses_mod.HARNESS_GROUP, "current", _adapter(CONTRACT_VERSION))
    res = CliRunner().invoke(app, ["plan", *_files(tmp_path, None), "--harness", "current"], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    line = next(line for line in res.output.splitlines() if line.startswith("Adapters"))
    assert line == (
        f"Adapters (contract {CONTRACT_VERSION}): task provider yaml {CONTRACT_VERSION}, "
        f"workspace provider dir {CONTRACT_VERSION}, runner adapter current {CONTRACT_VERSION}"
    )
