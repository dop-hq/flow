"""Credential isolation: with `enforcement.isolate_credentials` on, every node below lane-push runs
without push credentials, while lane-push nodes keep them."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine, build_plan
from dopflow.lane_env import NON_INTERACTIVE_GIT, lane_environment
from dopflow.protocols import RateWindow, SessionRequest, SessionResult
from dopflow.schema import DEFAULT_CREDENTIAL_VARIABLES, PolicySpec, WorkflowSpec
from dopflow.testing import (
    FakeRunnerAdapter,
    FakeTaskProvider,
    FakeWorkspaceProvider,
    fake_runner_lines,
)

ACCOUNTS = {"main": {"harness": "claude", "model": "sonnet"}}
DEFAULTS = ["SSH_AUTH_SOCK", "SSH_ASKPASS", "GIT_ASKPASS", "GH_TOKEN", "GITHUB_TOKEN"]
CREDENTIALS = {name: f"secret-{name.lower()}" for name in DEFAULTS}
QUERY = "printf 'protocol=https\\nhost=example.com\\n\\n' | git credential fill"


def _executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# ------------------------------------------------------------------ policy.yaml


def test_default_credential_variables() -> None:
    assert list(DEFAULT_CREDENTIAL_VARIABLES) == DEFAULTS
    pol = PolicySpec.model_validate({"accounts": ACCOUNTS, "enforcement": {"isolate_credentials": True}})
    assert pol.enforcement.withheld_credentials() == DEFAULTS


def test_credential_variables_are_editable() -> None:
    pol = PolicySpec.model_validate(
        {"accounts": ACCOUNTS, "enforcement": {"isolate_credentials": True, "credential_variables": ["MY_TOKEN"]}}
    )
    assert pol.enforcement.withheld_credentials() == ["MY_TOKEN"]


# ------------------------------------------------------------------ lane environment


def test_lane_environment_withholds_variables_and_disables_credential_helpers() -> None:
    base = {**CREDENTIALS, "HOME": "/home/u", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
    env = lane_environment({"X": "1"}, base=base, prefix="/p", base_prefix="/p", dop_bin="/dop", withhold_credentials=DEFAULTS)
    assert not set(DEFAULTS) & set(env)
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("a.b", "c")
    assert (env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]) == ("credential.helper", "")
    assert env["HOME"] == "/home/u" and env["X"] == "1"


def test_lane_environment_without_isolation_is_unchanged() -> None:
    base = {**CREDENTIALS, "HOME": "/home/u"}
    kwargs: dict[str, Any] = {"base": base, "prefix": "/p", "base_prefix": "/p", "dop_bin": "/dop"}
    env = lane_environment({"X": "1"}, withhold_credentials=None, **kwargs)
    assert env == {**base, "DOP_BIN": "/dop", **NON_INTERACTIVE_GIT, "X": "1"}
    assert env == lane_environment({"X": "1"}, **kwargs)


# ------------------------------------------------------------------ dop run: agent session vs lane-push exec node


@pytest.fixture
def git_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A HOME whose ~/.gitconfig names a fake credential helper that records every request."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    home = tmp_path / "home"
    home.mkdir()
    requests = tmp_path / "helper-requests.log"
    helper = _executable(
        tmp_path / "fake-helper",
        f'#!/bin/sh\necho "$1 $DOP_PROBE" >> {requests}\n'
        'if [ "$1" = get ]; then echo username=dop-user; echo password=helper-secret; fi\n',
    )
    gitconfig = home / ".gitconfig"
    gitconfig.write_text(f"[credential]\n\thelper = {helper}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    for name in ("GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in CREDENTIALS.items():
        monkeypatch.setenv(name, value)
    return {"home": home, "gitconfig": gitconfig, "requests": requests}


def _probe(label: str, out: Path) -> str:
    """Shell that records its environment and what `git credential fill` yields under `out/label.*`."""
    return (
        f"env > {out}/{label}.env; "
        f"{QUERY.replace('git credential', f'DOP_PROBE={label} git credential')} "
        f"> {out}/{label}.cred 2>/dev/null; echo $? > {out}/{label}.rc"
    )


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, withheld: list[str] | None) -> tuple[Any, Path]:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    out = tmp_path / "probe"
    out.mkdir()
    fake_runner = _executable(
        tmp_path / "fake-runner",
        "#!/bin/sh\n"
        + _probe("agent", out)
        + "\n"
        + "".join(f"echo '{line}'\n" for line in fake_runner_lines(session_id="s-1")),
    )
    wf = WorkflowSpec.model_validate(
        {
            "name": "credentials-demo",
            "tasks": {"provider": "yaml"},
            "modules": {
                "implement": {"type": "agent", "prompt": "prompts/implement.md"},
                "gate": {"type": "exec", "cmd": _probe("gate", out)},
                "merge": {"type": "exec", "cmd": _probe("merge", out), "access": "base-write"},
                "push": {"type": "exec", "cmd": _probe("push", out), "access": "lane-push"},
            },
            "flows": {"build": [{"use": "implement"}, {"use": "gate"}, {"use": "merge"}, {"use": "push"}]},
        }
    )
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=FakeTaskProvider([{"id": "T-1", "title": "T-1", "status": "ready"}]),
        workspace=FakeWorkspaceProvider(ws_root, shared=True),
        harness_factory=lambda name: FakeRunnerAdapter(name, bin=str(fake_runner)),
        withheld=withheld,
    )
    return asyncio.run(engine.run(only_task="T-1")), out


def _env(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def test_isolated_agent_session_has_no_credentials_while_lane_push_keeps_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_home: dict[str, Path]
) -> None:
    gitconfig_before = git_home["gitconfig"].read_bytes()
    outcome, out = _run(tmp_path, monkeypatch, DEFAULTS)
    assert outcome.ok, outcome.error

    # the agent session: no credential variables, and git credential fill yields nothing
    agent_env = _env(out / "agent.env")
    assert not set(DEFAULTS) & set(agent_env)
    assert (out / "agent.rc").read_text().strip() != "0"
    assert "password" not in (out / "agent.cred").read_text()

    # exec nodes below lane-push run code the agent wrote (the gate runs its tests): no credentials
    for label in ("gate", "merge"):
        assert not set(DEFAULTS) & set(_env(out / f"{label}.env")), label
        assert "password" not in (out / f"{label}.cred").read_text(), label

    # the lane-push exec node of the same run keeps the variables and gets the helper's credentials
    push_env = _env(out / "push.env")
    assert {k: push_env.get(k) for k in DEFAULTS} == CREDENTIALS
    assert (out / "push.rc").read_text().strip() == "0"
    assert "password=helper-secret" in (out / "push.cred").read_text()

    # the fake helper was asked only by the lane-push node, never by the agent session
    asked = git_home["requests"].read_text().splitlines()
    assert "get push" in asked
    assert not any(line.endswith((" agent", " gate", " merge")) for line in asked)

    # helpers were disabled through the environment, not through the user's config files
    assert git_home["gitconfig"].read_bytes() == gitconfig_before
    assert sorted(p.name for p in git_home["home"].iterdir()) == [".gitconfig"]


def test_without_isolation_the_agent_environment_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_home: dict[str, Path]
) -> None:
    gitconfig_before = git_home["gitconfig"].read_bytes()
    outcome, out = _run(tmp_path, monkeypatch, None)
    assert outcome.ok, outcome.error
    agent_env = _env(out / "agent.env")
    assert {k: agent_env.get(k) for k in DEFAULTS} == CREDENTIALS
    assert "GIT_CONFIG_COUNT" not in agent_env
    assert "password=helper-secret" in (out / "agent.cred").read_text()
    assert git_home["gitconfig"].read_bytes() == gitconfig_before
    assert sorted(p.name for p in git_home["home"].iterdir()) == [".gitconfig"]


def test_lane_push_agent_session_keeps_its_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Harness:
        name = "fake"
        supports_subagents = False
        withholds_credentials = True

        def __init__(self) -> None:
            self.calls: list[SessionRequest] = []

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            self.calls.append(req)
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> RateWindow | None:
            return None

    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    wf = WorkflowSpec.model_validate(
        {
            "name": "agent-push",
            "tasks": {"provider": "yaml"},
            "modules": {
                "implement": {"type": "agent", "prompt": "prompts/implement.md"},
                "publish": {"type": "agent", "prompt": "prompts/implement.md", "access": "lane-push"},
            },
            "flows": {"build": [{"use": "implement"}, {"use": "publish"}]},
        }
    )
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    (tmp_path / "ws").mkdir()
    harness = _Harness()
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=FakeTaskProvider([{"id": "T-1", "title": "T-1", "status": "ready"}]),
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=True),
        harness_factory=lambda name: harness,
        withheld=["GH_TOKEN"],
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    assert [c.withheld_credentials for c in harness.calls] == [["GH_TOKEN"], None]


def test_run_refuses_an_isolated_agent_node_on_a_harness_that_cannot_withhold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Harness:
        name = "fake"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            raise AssertionError("the session must not start")

        def read_usage(self, bucket: str | None = None) -> RateWindow | None:
            return None

    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    wf = WorkflowSpec.model_validate(
        {
            "name": "agent-demo",
            "tasks": {"provider": "yaml"},
            "modules": {"implement": {"type": "agent", "prompt": "prompts/implement.md"}},
            "flows": {"build": [{"use": "implement"}]},
        }
    )
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    (tmp_path / "ws").mkdir()
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=FakeTaskProvider([{"id": "T-1", "title": "T-1", "status": "ready"}]),
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=True),
        harness_factory=lambda name: _Harness(),
        withheld=DEFAULTS,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert not outcome.ok
    assert "isolates credentials" in (outcome.error or "")


# ------------------------------------------------------------------ dop plan


def _plan_workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "plan-demo",
            "tasks": {"provider": "yaml"},
            "modules": {
                "implement": {"type": "agent", "prompt": "prompts/implement.md"},
                "push": {"type": "exec", "cmd": "true", "access": "lane-push"},
            },
            "flows": {"build": [{"use": "implement"}, {"use": "push"}]},
        }
    )


def test_build_plan_marks_isolated_agent_sessions() -> None:
    steps = {s.step_id: s.enforcement for s in build_plan(_plan_workflow(), withheld=DEFAULTS).steps}
    assert steps == {"implement": "not enforced, push credentials withheld from env", "push": "not enforced"}
    plain = {s.step_id: s.enforcement for s in build_plan(_plan_workflow()).steps}
    assert plain == {"implement": "not enforced", "push": "not enforced"}


@pytest.mark.parametrize("isolate", [True, False])
def test_dop_plan_reports_isolation_and_branch_protection(tmp_path: Path, isolate: bool) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_plan_workflow().model_dump(mode="json", exclude_none=True)), encoding="utf-8")
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(
        yaml.safe_dump({"accounts": ACCOUNTS, "enforcement": {"isolate_credentials": isolate}}), encoding="utf-8"
    )
    env_before = dict(os.environ)
    res = CliRunner().invoke(
        app,
        [
            "plan", str(wf_file), "--tasks", str(tasks), "--repo", str(tmp_path),
            "--runs-dir", str(tmp_path / "r"), "--policy", str(pol_file),
        ],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert f"isolate_credentials={'on' if isolate else 'off'}" in res.output
    assert "server-side branch protection remains the guarantee for the main branch" in res.output
    assert ("push credentials withheld from env" in res.output) is isolate
    assert ("run without git credential helpers, SSH_AUTH_SOCK" in res.output) is isolate
    assert dict(os.environ) == env_before


@pytest.mark.parametrize("entry", ["'credential.helper={helper}'", "'credential.helper'='{helper}'"])
def test_an_inherited_git_c_helper_does_not_come_back(git_home: dict[str, Path], tmp_path: Path, entry: str) -> None:
    helper = (git_home["gitconfig"].read_text().split("helper = ", 1)[1]).strip()
    base = {**os.environ, "GIT_CONFIG_PARAMETERS": entry.format(helper=helper)}
    env = lane_environment({}, base=base, prefix="/p", base_prefix="/p", dop_bin="/dop", withhold_credentials=DEFAULTS)
    proc = subprocess.run(
        ["git", "credential", "fill"], check=False, input="protocol=https\nhost=example.com\n\n",
        env=env, cwd=tmp_path, capture_output=True, text=True,
    )
    assert "password" not in proc.stdout


def test_withholding_follows_access_and_the_node_types_dopflow_spawns() -> None:
    from dopflow.sandboxes import withheld_credentials

    for node_type in ("agent", "exec"):
        for access in ("read-only", "worktree-write", "base-write"):
            assert withheld_credentials(node_type, access, DEFAULTS) == DEFAULTS, (node_type, access)
        assert withheld_credentials(node_type, "lane-push", DEFAULTS) is None
    # a node type whose process dopflow does not spawn keeps its credentials
    assert withheld_credentials("pool", "read-only", DEFAULTS) is None
    assert withheld_credentials("agent", "read-only", None) is None
