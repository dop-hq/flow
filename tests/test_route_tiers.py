"""A `--route <kind>` value replaces the route of every tier of its kind, a `--route <kind>:<tier>`
value that of one tier, and a key no node of the workflow asks for prints a warning."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.protocols import RouteRequest
from dopflow.routing import PolicyRouter
from dopflow.schema import RouteOverride, WorkflowSpec, load_policy

EXAMPLE_POLICY = Path(__file__).parents[1] / "examples" / "policy.yaml"
TIERS = ("mechanical", "standard", "reasoning")


def _router(*routes: str, prefer: str | None = None) -> PolicyRouter:
    spec = load_policy(EXAMPLE_POLICY)
    override = RouteOverride.parse(spec, routes=list(routes), prefer=prefer)
    return PolicyRouter(spec, adapter_of=lambda harness: None, route_override=override)


@pytest.mark.parametrize("tier", TIERS)
def test_a_kind_replaces_the_route_of_every_tier_of_the_kind(tier: str) -> None:
    router = _router("review=claude-sub:most-headroom")
    req = RouteRequest(kind="review", tier=tier)
    assert router.resolve_route(req) == (f"review:{tier}", ["claude-sub"], "most-headroom")
    assert router.all_candidates_for(req) == ["claude-sub"]
    # other kinds keep the policy's routes
    assert router.route_for(RouteRequest(kind="task", tier="standard"))[0] == ["agy-gemini", "claude-sub", "agy-claude"]


def test_a_kind_without_a_prefer_keeps_each_tiers_own() -> None:
    router = _router("task=claude-sub")
    assert router.route_for(RouteRequest(kind="task", tier="mechanical")) == (["claude-sub"], "least-headroom")
    assert router.route_for(RouteRequest(kind="task", tier="reasoning")) == (["claude-sub"], "most-headroom")


def test_a_kind_and_tier_replaces_only_that_tier_beside_a_kind_and_star() -> None:
    router = _router("*=agy-gemini", "review=claude-sub", "review:standard=agy-claude:order")
    assert router.route_for(RouteRequest(kind="review", tier="standard")) == (["agy-claude"], "order")
    assert router.route_for(RouteRequest(kind="review", tier="mechanical"))[0] == ["claude-sub"]
    assert router.route_for(RouteRequest(kind="review", tier="reasoning"))[0] == ["claude-sub"]
    assert router.route_for(RouteRequest(kind="task", tier="standard"))[0] == ["agy-gemini"]
    alone = _router("review:standard=agy-claude")
    assert alone.route_for(RouteRequest(kind="review", tier="standard"))[0] == ["agy-claude"]
    assert alone.route_for(RouteRequest(kind="review", tier="reasoning"))[0] == ["claude-sub", "agy-claude", "agy-gemini"]


def _workflow(tmp_path: Path) -> Path:
    spec = WorkflowSpec.model_validate(
        {
            "name": "tiers",
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:{{task.tier}})", "prompt": "do work"},
                "review": {"type": "agent", "requires": "llm(review:{{task.tier}})", "prompt": "review work"},
                "fix": {"type": "agent", "requires": "llm(repair)", "prompt": "fix work"},
                "check": {"type": "exec", "cmd": "true"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "check", "on_fail": {"call": "fix", "max": 1}},
                    {"use": "review"},
                ]
            },
        }
    )
    path = tmp_path / "wf.yaml"
    path.write_text(json.dumps(spec.model_dump(mode="json", exclude_unset=True)), encoding="utf-8")
    return path


def _plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> Any:
    monkeypatch.setattr(PolicyRouter, "_live_window", lambda self, name, account: None)
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(
        json.dumps({"tasks": [{"id": "T-1", "title": "one", "status": "ready", "labels": ["tier:standard"]}]}),
        encoding="utf-8",
    )
    return CliRunner().invoke(
        app,
        ["plan", str(_workflow(tmp_path)), "--policy", str(EXAMPLE_POLICY), "--tasks", str(tasks),
         "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"), *args],
        env={"COLUMNS": "300"},
    )


def test_dop_plan_shows_the_documented_example_on_every_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res = _plan(tmp_path, monkeypatch, "--route", "review=claude-sub:most-headroom")
    assert res.exit_code == 0, res.output
    rows = {
        line.split("│")[1].strip(): line for line in res.output.splitlines() if line.startswith("│ review:")
    }
    assert set(rows) == {f"review:{tier}" for tier in TIERS}
    for row in rows.values():
        assert "claude-sub (--route)" in row and "most-headroom (--route)" in row and "agy-claude" not in row
    assert "warning: --route" not in res.output


def test_a_key_no_node_asks_for_prints_a_warning_that_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    used = ["*", "review", "review:standard", "task:reasoning", "repair"]
    unused = ["reveiw", "review:trivial", "repair:standard"]
    args = [a for key in [*used, *unused] for a in ("--route", f"{key}=claude-sub")]
    res = _plan(tmp_path, monkeypatch, *args)
    assert res.exit_code == 0, res.output
    warned = [line for line in res.output.splitlines() if line.startswith("warning: --route")]
    assert [line.split()[2] for line in warned] == [f"{key}:" for key in unused], res.output


@pytest.mark.parametrize("command", ["run", "resume"])
def test_run_and_resume_warn_about_an_unused_key_and_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setattr(PolicyRouter, "_live_window", lambda self, name, account: None)
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(json.dumps({"tasks": []}), encoding="utf-8")
    res = CliRunner().invoke(
        app,
        [command, str(_workflow(tmp_path)), "--policy", str(EXAMPLE_POLICY), "--tasks", str(tasks),
         "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"), "--route", "reveiw=claude-sub"],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert res.output.count("warning: --route reveiw:") == 1
