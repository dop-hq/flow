"""Extra settings and hooks an account in policy.yaml hands to its harness: the policy keys, how
the claude harness merges them into the session's settings, how the engine passes them and how
`dop plan` shows them per node."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine, build_plan
from dopflow.protocols import RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec, load_policy
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider
from dopflow_claude.harness import ClaudeHarness, merge_settings

GUARD_HOOKS = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard"}]}]}


def _settings_file(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "settings-demo",
            "tasks": {"provider": "yaml"},
            "modules": {
                "implement": {"type": "agent", "prompt": "prompts/implement.md"},
                "review": {"type": "agent", "prompt": "prompts/implement.md", "requires": "llm(review)"},
                "gate": {"type": "exec", "cmd": "true"},
            },
            "flows": {"build": [{"use": "implement"}, {"use": "review"}, {"use": "gate"}]},
        }
    )


def _policy(tmp_path: Path) -> dict[str, Any]:
    extra = _settings_file(tmp_path / "ms-impl.json", {"env": {"MS": "1"}})
    return {
        "accounts": {
            "orchestrator": {"harness": "claude", "settings": [str(extra)], "hooks": GUARD_HOOKS},
            "plain": {"harness": "claude"},
        },
        "routes": {"task": ["orchestrator"], "review": ["plain"]},
    }


# ------------------------------------------------------------------ #1 policy keys


def test_an_account_has_no_extra_settings_by_default() -> None:
    account = PolicySpec.model_validate({"accounts": {"main": {"harness": "claude"}}}).accounts["main"]
    assert account.settings == [] and account.hooks == {}


def test_load_policy_resolves_settings_paths_against_the_policy_file(tmp_path: Path) -> None:
    _settings_file(tmp_path / "extra.json", {})
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(
        yaml.safe_dump({"accounts": {"main": {"harness": "claude", "settings": ["extra.json"]}}}), encoding="utf-8"
    )
    assert load_policy(pol_file).accounts["main"].settings == [str(tmp_path / "extra.json")]


def test_load_policy_fails_on_a_missing_settings_file(tmp_path: Path) -> None:
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(
        yaml.safe_dump({"accounts": {"main": {"harness": "claude", "settings": ["gone.json"]}}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="account 'main'.*gone.json"):
        load_policy(pol_file)


def test_hooks_must_map_an_event_to_a_list_of_entries() -> None:
    with pytest.raises(ValidationError):
        PolicySpec.model_validate({"accounts": {"main": {"harness": "claude", "hooks": {"PreToolUse": "guard"}}}})


# ------------------------------------------------------------------ #1 the claude harness merges them


def test_merge_settings_merges_mappings_appends_new_list_items_and_overrides_scalars() -> None:
    base = {"permissions": {"allow": ["Bash", "Read"]}, "env": {"A": "1", "B": "2"}}
    extra = {"permissions": {"allow": ["Read", "mcp__x"], "deny": ["WebFetch"]}, "env": {"B": "3"}, "model": "x"}
    assert merge_settings(base, extra) == {
        "permissions": {"allow": ["Bash", "Read", "mcp__x"], "deny": ["WebFetch"]},
        "env": {"A": "1", "B": "3"},
        "model": "x",
    }
    assert base["env"] == {"A": "1", "B": "2"}


def test_claude_session_settings_carry_the_extra_files_and_hooks(tmp_path: Path) -> None:
    first = _settings_file(
        tmp_path / "a.json",
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "stop-a"}]}]}, "env": {"MS": "1"}},
    )
    second = _settings_file(tmp_path / "b.json", {"permissions": {"deny": ["WebFetch"]}, "env": {"MS": "2"}})
    req = SessionRequest(
        cwd=tmp_path,
        prompt="p",
        model="opus",
        artifacts_dir=tmp_path / "art",
        settings_files=[first, second],
        hooks=GUARD_HOOKS,
    )
    path, _ = ClaudeHarness().prepare(req)
    settings = json.loads(path.read_text(encoding="utf-8"))
    assert settings["hooks"] == {
        "Stop": [{"hooks": [{"type": "command", "command": "stop-a"}]}],
        **GUARD_HOOKS,
    }
    assert settings["env"]["MS"] == "2"
    assert settings["env"]["BASH_DEFAULT_TIMEOUT_MS"] == "600000"
    assert settings["permissions"]["deny"] == ["WebFetch"]
    assert "Bash" in settings["permissions"]["allow"]


def test_claude_session_without_extras_carries_no_hooks(tmp_path: Path) -> None:
    req = SessionRequest(cwd=tmp_path, prompt="p", model="opus", artifacts_dir=tmp_path / "art")
    path, _ = ClaudeHarness().prepare(req)
    assert "hooks" not in json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("content", ["{not json", "[1, 2]"])
def test_claude_session_with_an_unreadable_settings_file_ends_in_error(tmp_path: Path, content: str) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(content, encoding="utf-8")
    spawned: list[Any] = []

    async def spawner(*args: Any, **kwargs: Any) -> Any:
        spawned.append(args)
        raise AssertionError("no session starts")

    req = SessionRequest(cwd=tmp_path, prompt="p", model="opus", artifacts_dir=tmp_path / "art", settings_files=[bad])
    res = asyncio.run(ClaudeHarness(spawner=spawner).run(req))
    assert not res.ok and res.end_kind == "error"
    assert str(bad) in (res.error or "") and not spawned


# ------------------------------------------------------------------ #1 the engine passes the routed account's extras


class _Harness:
    name = "fake"
    supports_subagents = False

    def __init__(self, *, merges_settings: bool) -> None:
        self.merges_settings = merges_settings
        self.calls: list[SessionRequest] = []

    async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
        self.calls.append(req)
        return SessionResult(ok=True, session_id=f"s-{len(self.calls)}", text="done")

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _run_engine(tmp_path: Path, harness: _Harness) -> Any:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(PolicySpec.model_validate(_policy(tmp_path))),
        tasks=FakeTaskProvider([{"id": "T-1", "title": "T-1", "status": "ready"}]),
        workspace=FakeWorkspaceProvider(ws_root, shared=True),
        harness_factory=lambda name: harness,
    )
    return asyncio.run(engine.run(only_task="T-1"))


def test_run_hands_each_session_the_extras_of_its_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    harness = _Harness(merges_settings=True)
    outcome = _run_engine(tmp_path, harness)
    assert outcome.ok, outcome.error
    implement, review = harness.calls
    assert implement.settings_files == [tmp_path / "ms-impl.json"] and implement.hooks == GUARD_HOOKS
    assert review.settings_files == [] and review.hooks == {}


def test_run_refuses_extras_on_a_harness_that_merges_no_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    harness = _Harness(merges_settings=False)
    outcome = _run_engine(tmp_path, harness)
    assert not outcome.ok
    assert "merges no settings" in (outcome.error or "") and not harness.calls


# ------------------------------------------------------------------ #2 dop plan shows them per node


def test_build_plan_lists_the_extra_settings_per_node(tmp_path: Path) -> None:
    router = PolicyRouter(PolicySpec.model_validate(_policy(tmp_path)))
    steps = {s.step_id: s for s in build_plan(_workflow(), router=router).steps}
    assert steps["implement"].settings == [str(tmp_path / "ms-impl.json"), "hooks: PreToolUse"]
    assert steps["review"].settings == []
    assert steps["gate"].settings == []


def test_dop_plan_shows_the_extra_settings_per_node(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(_workflow().model_dump(mode="json", exclude_none=True)), encoding="utf-8")
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump(_policy(tmp_path)), encoding="utf-8")
    res = CliRunner().invoke(
        app,
        [
            "plan", str(wf_file), "--tasks", str(tasks), "--repo", str(tmp_path),
            "--runs-dir", str(tmp_path / "r"), "--policy", str(pol_file),
        ],
        env={"COLUMNS": "400"},
    )
    assert res.exit_code == 0, res.output
    rows = {
        step: next(line for line in res.output.splitlines() if f" {step} " in line and "build" in line)
        for step in ("implement", "review")
    }
    assert "ms-impl.json" in rows["implement"] and "hooks: PreToolUse" in rows["implement"]
    assert "ms-impl.json" not in rows["review"] and "hooks:" not in rows["review"]
