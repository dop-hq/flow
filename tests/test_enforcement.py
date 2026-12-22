"""Access-level enforcement: the `enforcement` section of policy.yaml, how `dop plan` shows it and
how `dop run` applies it."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow import sandboxes
from dopflow.cli import app
from dopflow.engine import StepEngine, build_plan
from dopflow.protocols import CONTRACT_VERSION, RateWindow, SessionRequest, SessionResult
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

ACCOUNTS = {"main": {"harness": "claude", "model": "sonnet"}}


def _workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "enforce-demo",
            "tasks": {"provider": "yaml"},
            "modules": {
                "check": {"type": "exec", "cmd": "echo ${FAKEBOX:-none} > check.txt", "access": "read-only"},
                "work": {"type": "exec", "cmd": "echo ${FAKEBOX:-none} > work.txt"},
                "push": {"type": "exec", "cmd": "echo ${FAKEBOX:-none} > push.txt", "access": "lane-push"},
            },
            "flows": {"build": [{"use": "check"}, {"use": "work"}, {"use": "push"}]},
        }
    )


class FakeSandbox:
    """Confines read-only and worktree-write nodes; leaves lane-push to another provider."""

    name = "fakebox"
    contract_version = CONTRACT_VERSION

    def __init__(self) -> None:
        self.wrapped: list[tuple[list[str], str, Path]] = []

    def enforces(self, access: str) -> bool:
        return access in {"read-only", "worktree-write"}

    def wrap(self, argv: list[str], *, access: str, cwd: Path) -> list[str]:
        """Marks the confined process with FAKEBOX=<access> instead of confining it."""
        self.wrapped.append((list(argv), access, cwd))
        return ["env", f"FAKEBOX={access}", *argv]


class _EntryPoint:
    def __init__(self, name: str, target: Any) -> None:
        self.name = name
        self._target = target

    def load(self) -> Any:
        return self._target


@pytest.fixture
def fakebox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install `fakebox` under the entry_points group dopflow.sandboxes."""

    def _entry_points(*, group: str) -> list[_EntryPoint]:
        return [_EntryPoint("fakebox", FakeSandbox)] if group == sandboxes.SANDBOX_GROUP else []

    monkeypatch.setattr(sandboxes, "entry_points", _entry_points)


def _plan_cli(tmp_path: Path, policy: dict[str, Any] | None) -> str:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow().model_dump(mode="json", exclude_none=True)), encoding="utf-8")
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    args = ["plan", str(wf_file), "--tasks", str(tasks), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")]
    if policy is not None:
        pol_file = tmp_path / "policy.yaml"
        pol_file.write_text(yaml.safe_dump(policy), encoding="utf-8")
        args += ["--policy", str(pol_file)]
    res = CliRunner().invoke(app, args, env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    return res.output


def _row(output: str, step: str) -> str:
    return next(line for line in output.splitlines() if f" {step} " in line and "build" in line)


# ------------------------------------------------------------------ #1 no enforcement: nothing changes


def test_policy_without_enforcement_section_selects_no_sandbox() -> None:
    pol = PolicySpec.model_validate({"accounts": ACCOUNTS})
    assert pol.enforcement.sandbox == "none"
    assert pol.enforcement.isolate_credentials is False
    assert sandboxes.load_sandbox("none") is None


@pytest.mark.parametrize("policy", [None, {"accounts": ACCOUNTS}, {"accounts": ACCOUNTS, "enforcement": {"sandbox": "none"}}])
def test_plan_marks_every_access_level_not_enforced_without_a_sandbox(
    tmp_path: Path, policy: dict[str, Any] | None
) -> None:
    env_before = dict(os.environ)
    output = _plan_cli(tmp_path, policy)
    assert "sandbox=none" in output
    assert "read-only: not enforced" in _row(output, "check")
    assert "worktree-write: not enforced" in _row(output, "work")
    assert "lane-push: not enforced" in _row(output, "push")
    assert dict(os.environ) == env_before
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["workflow.yaml", "tasks.yaml", *(["policy.yaml"] if policy is not None else [])]
    )


def test_build_plan_without_sandbox_marks_every_node_not_enforced() -> None:
    steps = build_plan(_workflow()).steps
    assert {s.enforcement for s in steps} == {"not enforced"}


def test_credentials_are_not_isolated_without_the_setting() -> None:
    pol = PolicySpec.model_validate({"accounts": ACCOUNTS})
    assert pol.enforcement.withheld_credentials() is None


# ------------------------------------------------------------------ #2 providers come from entry points


def test_registered_sandbox_is_selectable(fakebox: None) -> None:
    assert sandboxes.available_sandboxes() == ["none", "fakebox"]
    pol = PolicySpec.model_validate({"accounts": ACCOUNTS, "enforcement": {"sandbox": "fakebox"}})
    assert pol.enforcement.sandbox == "fakebox"
    assert isinstance(sandboxes.load_sandbox("fakebox"), FakeSandbox)


def test_unknown_sandbox_fails_validation_naming_the_installed_ones(fakebox: None) -> None:
    with pytest.raises(ValidationError) as err:
        PolicySpec.model_validate({"accounts": ACCOUNTS, "enforcement": {"sandbox": "regex-guard"}})
    message = str(err.value)
    assert "unknown sandbox provider 'regex-guard'" in message
    assert "installed: none, fakebox" in message


def test_unknown_enforcement_key_fails_validation() -> None:
    with pytest.raises(ValidationError):
        PolicySpec.model_validate({"accounts": ACCOUNTS, "enforcement": {"git_hooks": True}})


# ------------------------------------------------------------------ #3 plan names the enforcing provider


def test_build_plan_names_the_provider_for_the_levels_it_enforces(fakebox: None) -> None:
    steps = {s.step_id: s for s in build_plan(_workflow(), sandbox=sandboxes.load_sandbox("fakebox")).steps}
    assert steps["check"].enforcement == "fakebox"
    assert steps["work"].enforcement == "fakebox"
    assert steps["push"].enforcement == "not enforced"


def test_dop_plan_names_the_enforcing_provider_per_node(tmp_path: Path, fakebox: None) -> None:
    output = _plan_cli(tmp_path, {"accounts": ACCOUNTS, "enforcement": {"sandbox": "fakebox"}})
    assert "sandbox=fakebox" in output
    assert "read-only: fakebox" in _row(output, "check")
    assert "worktree-write: fakebox" in _row(output, "work")
    assert "lane-push: not enforced" in _row(output, "push")


# ------------------------------------------------------------------ dop run applies what dop plan shows


def _tasks(path: Path) -> FakeTaskProvider:
    items = [{"id": "T-1", "title": "T-1", "status": "ready"}]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


def _run_engine(tmp_path: Path, wf: WorkflowSpec, *, sandbox: Any = None, harness: Any = None) -> tuple[Any, Path]:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_tasks(tmp_path / "tasks.yaml"),
        workspace=FakeWorkspaceProvider(ws_root, shared=True),
        harness_factory=lambda name: harness,
        sandbox=sandbox,
    )
    return asyncio.run(engine.run(only_task="T-1")), ws_root


def _marks(ws_root: Path) -> dict[str, str]:
    return {n: (ws_root / f"{n}.txt").read_text(encoding="utf-8").strip() for n in ("check", "work", "push")}


def test_run_without_sandbox_wraps_no_command(tmp_path: Path) -> None:
    outcome, ws_root = _run_engine(tmp_path, _workflow())
    assert outcome.ok, outcome.error
    assert _marks(ws_root) == {"check": "none", "work": "none", "push": "none"}


def test_run_wraps_exactly_the_exec_nodes_the_plan_names_the_sandbox_for(tmp_path: Path) -> None:
    box = FakeSandbox()
    outcome, ws_root = _run_engine(tmp_path, _workflow(), sandbox=box)
    assert outcome.ok, outcome.error
    assert _marks(ws_root) == {"check": "read-only", "work": "worktree-write", "push": "none"}
    planned = {s.step_id: s.enforcement for s in build_plan(_workflow(), sandbox=box).steps}
    assert planned == {"check": "fakebox", "work": "fakebox", "push": "not enforced"}
    argv, access, cwd = box.wrapped[0]
    assert argv[:2] == ["/bin/sh", "-c"] and access == "read-only" and cwd == ws_root


class _Harness:
    name = "fake"
    supports_subagents = False

    def __init__(self, *, applies_sandbox: bool) -> None:
        self.applies_sandbox = applies_sandbox
        self.calls: list[SessionRequest] = []

    async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
        self.calls.append(req)
        return SessionResult(ok=True, session_id="s-1", text="done")

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _agent_workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "agent-demo",
            "tasks": {"provider": "yaml"},
            "modules": {"implement": {"type": "agent", "prompt": "prompts/implement.md"}},
            "flows": {"build": [{"use": "implement"}]},
        }
    )


def test_run_hands_agent_sessions_the_sandbox_wrapper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    harness = _Harness(applies_sandbox=True)
    outcome, _ = _run_engine(tmp_path, _agent_workflow(), sandbox=FakeSandbox(), harness=harness)
    assert outcome.ok, outcome.error
    assert harness.calls[0].confined(["claude", "-p"]) == ["env", "FAKEBOX=worktree-write", "claude", "-p"]


def test_run_refuses_a_sandboxed_agent_node_on_a_harness_that_applies_no_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    harness = _Harness(applies_sandbox=False)
    outcome, _ = _run_engine(tmp_path, _agent_workflow(), sandbox=FakeSandbox(), harness=harness)
    assert not outcome.ok
    assert "sandbox 'fakebox'" in (outcome.error or "") and not harness.calls


def test_dop_run_applies_the_policy_selected_sandbox(tmp_path: Path, fakebox: None) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow().model_dump(mode="json", exclude_none=True)), encoding="utf-8")
    _tasks(tmp_path / "tasks.yaml")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump({"accounts": ACCOUNTS, "enforcement": {"sandbox": "fakebox"}}), encoding="utf-8")
    res = CliRunner().invoke(
        app,
        [
            "run", str(wf_file), "--only", "T-1", "--tasks", str(tmp_path / "tasks.yaml"),
            "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r"), "--policy", str(pol_file),
        ],
    )
    assert res.exit_code == 0, res.output
    assert _marks(tmp_path) == {"check": "read-only", "work": "worktree-write", "push": "none"}
