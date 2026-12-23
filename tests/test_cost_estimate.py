"""An estimated dollar cost for sessions whose runner reports tokens only: a price per model in the
policy, the estimate journaled apart from `cost_usd`, and reports that keep it apart."""

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_engine_and_cli import FakeHarness
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    session_totals,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, TokenUsage
from dopflow.routing import PolicyRouter
from dopflow.schema import ModelPrice, PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

runner = CliRunner()
MODEL = "gemini-4-neon-medium"
PRICE = {"input": 1.25, "output": 10.0, "cache_read": 0.125}
# a runner that reports tokens only: input 23534, output 2496 (thinking 1696), cache reads 46888
USAGE = TokenUsage(input=23534, output=2496, thinking=1696, cache_read=46888)
ESTIMATE = round((23534 * 1.25 + 2496 * 10.0 + 46888 * 0.125) / 1_000_000, 6)


def _policy(prices: dict | None) -> PolicySpec:
    agy: dict = {"harness": "agy", "models": {"task": MODEL}}
    if prices is not None:
        agy["prices"] = prices
    return PolicySpec.model_validate(
        {
            "accounts": {"agy-gemini": agy, "claude-sub": {"harness": "claude", "models": {"task": "opus"}}},
            "routes": {"task:standard": ["agy-gemini"]},
        }
    )


# ------------------------------------------------------------------ AC 1: prices in the policy


def test_an_account_declares_prices_per_model() -> None:
    pol = _policy({MODEL: PRICE, "gemini-4-neon-high": {**PRICE, "thinking": 3.5}})
    acct = pol.accounts["agy-gemini"]
    assert acct.price_of(MODEL) == ModelPrice(**PRICE)
    assert acct.price_of(None, "unknown-model", "gemini-4-neon-high").thinking == 3.5
    assert acct.price_of("unknown-model") is None
    assert pol.accounts["claude-sub"].prices == {}


@pytest.mark.parametrize(
    "price",
    [
        {"input": 1.25, "output": 10.0},  # cache_read missing
        {**PRICE, "input": -1},
        {**PRICE, "output": "ten"},
        {**PRICE, "cache_read": True},
        {**PRICE, "output": float("inf")},
        {**PRICE, "unknown_key": 1.0},  # unknown key
        10.0,
    ],
)
def test_a_malformed_price_fails_validation(price: object) -> None:
    with pytest.raises(ValidationError):
        _policy({MODEL: price})


def test_dop_validate_rejects_a_malformed_price(tmp_path: Path) -> None:
    wf = Path(__file__).resolve().parents[1] / "examples" / "build.yaml"
    pol = tmp_path / "policy.yaml"
    pol.write_text(
        "accounts:\n  agy-gemini:\n    harness: agy\n    prices:\n"
        f"      {MODEL}: {{ input: -1, output: 10, cache_read: 0.1 }}\n",
        encoding="utf-8",
    )
    res = runner.invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    assert "policy invalid" in res.output and "prices" in res.output
    pol.write_text(
        "accounts:\n  agy-gemini:\n    harness: agy\n    prices:\n"
        f"      {MODEL}: {{ input: 1.25, output: 10, cache_read: 0.125 }}\n",
        encoding="utf-8",
    )
    res = runner.invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output


def test_thinking_costs_the_output_price_unless_priced_apart() -> None:
    usage = TokenUsage(input=1_000_000, output=1_000_000, thinking=400_000, cache_read=1_000_000)
    assert ModelPrice(**PRICE).estimate(usage) == 1.25 + 10.0 + 0.125
    assert ModelPrice(**PRICE, thinking=2.0).estimate(usage) == 1.25 + 6.0 + 0.8 + 0.125


# ------------------------------------------------------------------ AC 2: the estimate in the journal


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "est",
            "tasks": {"provider": "yaml"},
            "modules": {"impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do work"}},
            "flows": {"build": [{"use": "impl"}]},
        }
    )


def _run(tmp_path: Path, prices: dict | None, *, cost_usd: float | None = None) -> list:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(
            ok=True,
            session_id="s-1",
            text="done",
            model=MODEL,
            tokens=USAGE.input + USAGE.output + USAGE.cache_read,
            cached_tokens=USAGE.cache_read,
            usage=USAGE,
            cost_usd=cost_usd,
        )

    engine = StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(_policy(prices)),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, handler),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    return [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeCompletedEvent)]


def test_agy_node_with_a_price_journals_an_estimate_apart_from_cost_usd(tmp_path: Path) -> None:
    [done] = _run(tmp_path, {MODEL: PRICE})
    assert done.cost_usd is None
    assert done.cost_usd_estimated == ESTIMATE
    state = EventJournal(next((tmp_path / "runs").iterdir())).reconstruct()
    assert (state.has_known_cost, state.has_estimated_cost) == (False, True)
    assert state.cost_text == f"~${ESTIMATE:.4f} est."


def test_agy_node_without_a_price_journals_no_estimate(tmp_path: Path) -> None:
    [done] = _run(tmp_path, {"other-model": PRICE})
    assert done.cost_usd is None and done.cost_usd_estimated is None


def test_a_measured_cost_gets_no_estimate(tmp_path: Path) -> None:
    [done] = _run(tmp_path, {MODEL: PRICE}, cost_usd=0.5)
    assert done.cost_usd == 0.5 and done.cost_usd_estimated is None


# ------------------------------------------------------------------ AC 3: dop report


def _record(runs: Path, run_id: str) -> None:
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))
    for node, harness, sid, cost, est in [
        ("build/implement", "claude", "s-claude", 0.5, None),
        ("build/review", "agy", "s-agy", None, 0.04),
        ("build/commit-message", "agy", "s-agy-2", None, None),
    ]:
        j.append(NodeStartedEvent(node_id=node, flow="build", step_id=node, module=node, node_type="agent",
                                  task_id="T-1", harness=harness, account=harness, model="m"))
        j.append(SessionBoundEvent(node_id=node, task_id="T-1", session_id=sid))
        j.append(NodeCompletedEvent(node_id=node, task_id="T-1", tokens=10, duration_ms=100, cost_usd=cost,
                                    cost_usd_estimated=est))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=300))


def test_report_marks_the_estimate_and_keeps_the_totals_apart(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa")
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["tasks"][0]["cost_usd"] == {
        "nodes": {"build/implement": 0.5},
        "total": 0.5,
        "estimated": {"build/review": 0.04},
        "estimated_total": 0.04,
        "unknown": ["build/commit-message"],
    }
    assert (data["cost_usd"], data["cost_usd_estimated"], data["cost_unknown_nodes"]) == (0.5, 0.04, 1)
    text = runner.invoke(app, ["report", "--runs-dir", str(runs)]).output
    assert "  cost $0.5000 + ~$0.0400 est. (+1 nodes of unknown cost)" in text
    assert "    build/review: ~$0.0400 est." in text
    assert "    build/commit-message: unknown" in text
    _record(runs, "20260102T000000Z-bbbbbbbb")
    both = ["report", "20260101T000000Z-aaaaaaaa", "20260102T000000Z-bbbbbbbb", "--runs-dir", str(runs), "--json"]
    total = json.loads(runner.invoke(app, both).output)["total"]
    assert (total["cost_usd"], total["cost_usd_estimated"], total["cost_unknown_nodes"]) == (1.0, 0.08, 2)


def test_status_shows_the_estimate_apart_from_the_measured_cost(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa")
    state = EventJournal(runs / "20260101T000000Z-aaaaaaaa").reconstruct()
    assert state.cost_text == "$0.5000 + ~$0.0400 est."
    out = runner.invoke(app, ["status", "--runs-dir", str(runs)], env={"COLUMNS": "300"}).output
    assert "cost=$0.5000 + ~$0.0400 est." in out


# ------------------------------------------------------------------ resumed sessions


@pytest.mark.parametrize("billing", ["subscription", "api"])
def test_a_session_resumed_twice_counts_each_cost_once(tmp_path: Path, billing: str) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "est",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do work"},
                "gate": {"type": "exec", "cmd": "gate"},
            },
            "flows": {
                "build": [{"use": "impl"}, {"use": "gate", "on_fail": {"goto": "impl", "session": "resume", "max": 2}}]
            },
        }
    )
    policy = PolicySpec.model_validate(
        {
            "accounts": {"claude-sub": {"harness": "claude", "billing": billing, "models": {"task": "opus"}}},
            "routes": {"task:standard": ["claude-sub"]},
        }
    )
    # the runner reports the cost of the whole session so far; the adapter returns this attempt's delta
    cumulative = iter([0.20, 0.25, 0.30])
    priors: list[float] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        priors.append(req.prior_cost_usd)
        return SessionResult(ok=True, session_id="s-1", text="done", cost_usd=next(cumulative) - req.prior_cost_usd)

    gate = iter([1, 1, 0])

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(next(gate))

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(policy),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert priors == pytest.approx([0.0, 0.20, 0.25])

    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(tmp_path / "runs"), "--json"]).output)
    measured, estimated = (0.30, 0) if billing == "api" else (0, 0.30)
    assert data["cost_usd"] == pytest.approx(measured)
    assert data["cost_usd_estimated"] == pytest.approx(estimated)


def test_report_counts_both_parts_of_a_session_and_marks_the_estimate(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    j = EventJournal(runs / "20260101T000000Z-aaaaaaaa")
    j.append(RunStartedEvent(run_id=j.run_id, workflow="wf", entry="build", only_task="T-1"))
    for cost, est in [(None, 0.1), (0.2, None)]:
        j.append(NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", module="implement",
                                  node_type="agent", task_id="T-1", harness="claude", account="a", model="m"))
        j.append(SessionBoundEvent(node_id="build/implement", task_id="T-1", session_id="s-1"))
        j.append(NodeCompletedEvent(node_id="build/implement", task_id="T-1", cost_usd=cost, cost_usd_estimated=est))
    j.append(RunCompletedEvent(run_id=j.run_id, ok=True))

    assert session_totals(j.read_events(), "s-1")[2] == pytest.approx(0.3)
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    cost = data["tasks"][0]["cost_usd"]
    assert (cost["total"], cost["estimated_total"], cost["unknown"]) == (0.2, 0.1, [])
    assert "$0.2000 + ~$0.1000 est." in runner.invoke(app, ["report", "--runs-dir", str(runs)]).output
