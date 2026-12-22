"""policy.yaml names billable access to a runner `accounts:` (an arm names its `account:`) and the
journal records a node's `account`; the older names `pools:`, `pool:` and `pool` keep working."""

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
from dopflow.engine import StepEngine
from dopflow.journal import EventJournal, RunStartedEvent, SessionBoundEvent, parse_event
from dopflow.protocols import RouteRequest, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec, load_policy

REPO = Path(__file__).resolve().parents[1]

ACCOUNTS = {"seat-a": {"harness": "claude"}, "seat-b": {"harness": "agy"}}
ARMS = {"a": {"account": "seat-a"}, "b": {"account": "seat-b"}}


# ------------------------------------------------------------------ #1 policy.yaml


def test_accounts_load_without_warning() -> None:
    spec = PolicySpec.model_validate({"accounts": ACCOUNTS, "routes": {"task": ["seat-a", "seat-b"]}})
    assert list(spec.accounts) == ["seat-a", "seat-b"]
    assert spec.deprecated_terms == []
    assert PolicyRouter(spec).candidates_for(RouteRequest(kind="task")) == ["seat-a", "seat-b"]


def test_pools_load_as_accounts_and_are_named_deprecated() -> None:
    spec = PolicySpec.model_validate({"pools": ACCOUNTS, "routes": {"task": ["seat-b"]}})
    assert list(spec.accounts) == ["seat-a", "seat-b"]
    assert spec.pools is None
    assert spec.deprecated_terms == [("pools:", "accounts:", "policy.yaml")]
    assert PolicyRouter(spec).candidates_for(RouteRequest(kind="task")) == ["seat-b"]
    assert "pools" not in spec.model_dump()


def test_a_policy_with_accounts_and_pools_is_rejected() -> None:
    with pytest.raises(ValidationError, match="both accounts: and pools:"):
        PolicySpec.model_validate({"accounts": ACCOUNTS, "pools": ACCOUNTS})


def test_an_arm_pool_reads_as_account_and_both_are_rejected() -> None:
    exp = {"applies_to": "task", "arms": {"a": {"pool": "seat-a"}, "b": {"account": "seat-b"}}}
    spec = PolicySpec.model_validate({"accounts": ACCOUNTS, "experiments": {"e": exp}})
    assert spec.experiments["e"].arms["a"].account == "seat-a"
    assert spec.deprecated_terms == [("pool:", "account:", "arm a of experiment e of policy.yaml")]
    both = {"applies_to": "task", "arms": {"a": {"pool": "seat-a", "account": "seat-a"}, "b": ARMS["b"]}}
    with pytest.raises(ValidationError, match="both account: and pool:"):
        PolicySpec.model_validate({"accounts": ACCOUNTS, "experiments": {"e": both}})


def test_dop_validate_warns_about_pools(tmp_path: Path) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: build\nmodules:\n  hello:\n    type: exec\n    cmd: echo\n"
        "flows:\n  build:\n    - use: hello\n",
        encoding="utf-8",
    )
    old = tmp_path / "old.yaml"
    old.write_text("pools:\n  seat-a: {harness: claude}\n", encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(old)], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    assert "pools: is deprecated, use accounts:" in res.output
    assert "policy ok: 1 accounts" in res.output

    both = tmp_path / "both.yaml"
    both.write_text(
        "accounts:\n  seat-a: {harness: claude}\npools:\n  seat-a: {harness: claude}\n", encoding="utf-8"
    )
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(both)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    assert "both accounts: and pools:" in res.output


def test_the_example_policy_uses_accounts() -> None:
    raw = yaml.safe_load((REPO / "examples/policy.yaml").read_text(encoding="utf-8"))
    assert "accounts" in raw and "pools" not in raw
    for exp in raw.get("experiments", {}).values():
        assert all("account" in arm and "pool" not in arm for arm in exp["arms"].values())
    assert load_policy(REPO / "examples/policy.yaml").deprecated_terms == []


# ------------------------------------------------------------------ #2 journal


class _Harness:
    supports_subagents = False

    def __init__(self, name: str, calls: list[SessionRequest]) -> None:
        self.name = name
        self.calls = calls

    async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
        self.calls.append(req)
        return SessionResult(ok=True, session_id=req.resume_session_id or "fresh", text="done")

    def read_usage(self, bucket: str | None = None) -> None:
        return None


def _workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {"impl": {"type": "agent", "prompt": "x", "requires": "llm(task:standard)"}},
            "flows": {"build": [{"use": "impl"}]},
        }
    )


def _policy() -> PolicySpec:
    # the route prefers seat-a: a resumed node keeps seat-b only through its sticky account
    return PolicySpec.model_validate({"accounts": ACCOUNTS, "routes": {"task": ["seat-a", "seat-b"]}})


def test_an_old_node_started_reads_pool_as_account() -> None:
    ev = parse_event(
        {"event": "node_started", "node_id": "build/impl", "flow": "build", "step_id": "impl",
         "node_type": "agent", "pool": "seat-b", "harness": "agy", "model": "m"}
    )
    assert ev.account == "seat-b"


def test_a_journal_with_pool_resumes_on_its_sticky_account(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    j = EventJournal(runs_dir / "20261209T070000Z-old00001")
    j.append(RunStartedEvent(run_id=j.run_id, workflow="t", entry="build", only_task="TASK-9"))
    legacy = {
        "ts": "2026-12-09T07:00:01+00:00", "event": "node_started", "node_id": "build/impl",
        "flow": "build", "step_id": "impl", "module": "impl", "node_type": "agent",
        "task_id": "TASK-9", "attempt": 1, "pool": "seat-b", "harness": "agy", "model": "m-old",
    }
    with j.events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(legacy) + "\n")
    j.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-9", session_id="sess-old"))

    calls: list[SessionRequest] = []
    used: list[str] = []

    def factory(name: str) -> _Harness:
        used.append(name)
        return _Harness(name, calls)

    engine = StepEngine(_workflow(), runs_dir=runs_dir, router=PolicyRouter(_policy()), workflow_dir=tmp_path,
                        harness_factory=factory)
    outcome = asyncio.run(engine.run(only_task="TASK-9"))
    assert outcome.ok, outcome.error
    assert used == ["agy"]
    assert [c.resume_session_id for c in calls] == ["sess-old"]
    assert [c.model for c in calls] == ["m-old"]
    lines = [json.loads(line) for line in j.events_path.read_text(encoding="utf-8").splitlines()]
    resumed = [e for e in lines if e["event"] == "node_started"][-1]
    assert resumed["account"] == "seat-b" and "pool" not in resumed


def test_a_new_journal_writes_account(tmp_path: Path) -> None:
    calls: list[SessionRequest] = []
    engine = StepEngine(_workflow(), runs_dir=tmp_path / "runs", router=PolicyRouter(_policy()),
                        workflow_dir=tmp_path, harness_factory=lambda name: _Harness(name, calls))
    outcome = asyncio.run(engine.run(only_task="TASK-7"))
    assert outcome.ok, outcome.error
    started = [json.loads(line) for line in outcome.events_path.read_text().splitlines()]
    started = [e for e in started if e["event"] == "node_started"]
    assert [e["account"] for e in started] == ["seat-a"]
    assert all("pool" not in e for e in started)


# ------------------------------------------------------------------ #3 dop plan, dop status


def test_dop_plan_and_status_say_account(tmp_path: Path) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text(json.dumps(_workflow().model_dump(mode="json")), encoding="utf-8")
    pol = tmp_path / "policy.yaml"
    pol.write_text(json.dumps(_policy().model_dump(mode="json")), encoding="utf-8")
    runs_dir = tmp_path / "runs"
    plan = CliRunner().invoke(
        app,
        ["plan", str(wf), "--policy", str(pol), "--only", "TASK-7", "--repo", str(tmp_path),
         "--runs-dir", str(runs_dir)],
        env={"COLUMNS": "300"},
    )
    assert plan.exit_code == 0, plan.output
    assert "Accounts & Quotas" in plan.output and "Account" in plan.output
    assert "Pools" not in plan.output  # "pool step concurrency" names the control step

    engine = StepEngine(_workflow(), runs_dir=runs_dir, router=PolicyRouter(_policy()), workflow_dir=tmp_path,
                        harness_factory=lambda name: _Harness(name, []))
    assert asyncio.run(engine.run(only_task="TASK-7")).ok
    status = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)], env={"COLUMNS": "300"})
    assert status.exit_code == 0, status.output
    assert "· seat-a" in status.output
    assert "pool" not in status.output.lower()
