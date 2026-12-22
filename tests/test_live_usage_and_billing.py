"""Tests for account billing mode (`api` vs `subscription`), `ModelPrice.cache_write`,
and live session usage reading in `run_read` and `status_view`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunStartedEvent,
    SourceFile,
)
from dopflow.live_usage import read_live_session_stats, split_session_cost
from dopflow.protocols import SessionStats, TokenUsage
from dopflow.run_read import read_run
from dopflow.schema import AccountSpec, ModelPrice
from dopflow.status_view import _load_run_state_with_live


def test_model_price_cache_write_defaults_to_input_and_can_be_overridden() -> None:
    usage = TokenUsage(input=1_000_000, output=1_000_000, cache_read=1_000_000, cache_write=1_000_000)
    default_cw = ModelPrice(input=3.0, output=15.0, cache_read=0.3)
    assert default_cw.estimate(usage) == pytest.approx(3.0 + 15.0 + 0.3 + 3.0)

    explicit_cw = ModelPrice(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75)
    assert explicit_cw.estimate(usage) == pytest.approx(3.0 + 15.0 + 0.3 + 3.75)

    zero_cw = ModelPrice(input=3.0, output=15.0, cache_read=0.3, cache_write=0.0)
    assert zero_cw.estimate(usage) == pytest.approx(3.0 + 15.0 + 0.3)


def test_split_session_cost_respects_billing_mode() -> None:
    usage = TokenUsage(input=1_000_000, output=0, cache_read=0, cache_write=0)
    price = ModelPrice(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75)

    sub = AccountSpec(harness="claude", billing="subscription", prices={"claude-sonnet-5-5": price})
    api = AccountSpec(harness="claude", billing="api", prices={"claude-sonnet-5-5": price})

    # Subscription with runner-reported cost (Claude result): lands in estimated, never measured.
    assert split_session_cost(account=sub, runner_cost_usd=0.42, usage=usage, models=("claude-sonnet-5-5",)) == (
        None,
        0.42,
    )
    # Subscription without runner cost (live Claude or agy): estimated from prices.
    assert split_session_cost(account=sub, runner_cost_usd=None, usage=usage, models=("claude-sonnet-5-5",)) == (
        None,
        3.0,
    )
    # API with runner cost: measured, no estimate.
    assert split_session_cost(account=api, runner_cost_usd=0.42, usage=usage, models=("claude-sonnet-5-5",)) == (
        0.42,
        None,
    )
    # API without runner cost: estimated from prices.
    assert split_session_cost(account=api, runner_cost_usd=None, usage=usage, models=("claude-sonnet-5-5",)) == (
        None,
        3.0,
    )


def test_read_live_session_stats_caches_by_size_and_mtime(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "build_implement-1.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"type":"assistant"}\n', encoding="utf-8")

    calls = 0

    def fake_reader(lines: Any) -> SessionStats:
        nonlocal calls
        calls += 1
        return SessionStats(tokens=len(lines) * 10, model="claude-sonnet-5-5")

    first = read_live_session_stats(
        tmp_path,
        "logs/build_implement-1.jsonl",
        "fake-cache-test",
        stats_for=lambda _: fake_reader,
    )
    second = read_live_session_stats(
        tmp_path,
        "logs/build_implement-1.jsonl",
        "fake-cache-test",
        stats_for=lambda _: fake_reader,
    )
    assert first is not None and first.tokens == 10
    assert second is not None and second.tokens == 10
    assert calls == 1

    log.write_text('{"type":"assistant"}\n{"type":"assistant"}\n', encoding="utf-8")
    third = read_live_session_stats(
        tmp_path,
        "logs/build_implement-1.jsonl",
        "fake-cache-test",
        stats_for=lambda _: fake_reader,
    )
    assert third is not None and third.tokens == 20
    assert calls == 2


def _write_running_claude_run(runs_dir: Path, run_id: str, *, with_wait: bool = False) -> Path:
    run_dir = runs_dir / run_id
    artifacts = run_dir / "artifacts"
    logs = run_dir / "logs"
    artifacts.mkdir(parents=True)
    logs.mkdir(parents=True)

    policy = {
        "version": 1,
        "accounts": {
            "claude-sub": {
                "harness": "claude",
                "billing": "subscription",
                "prices": {
                    "claude-sonnet-5-5": {
                        "input": 3.0,
                        "output": 15.0,
                        "cache_read": 0.3,
                        "cache_write": 3.75,
                    }
                },
            }
        },
    }
    (artifacts / "policy-snap.yaml").write_text(yaml.safe_dump(policy), encoding="utf-8")

    # Live Claude stream-json log without a result event yet.
    log_lines = [
        json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-5-5", "session_id": "s1"}),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "m1",
                    "model": "claude-sonnet-5-5",
                    "content": [],
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "cache_read_input_tokens": 100_000,
                        "cache_creation_input_tokens": 10_000,
                    },
                },
            }
        ),
    ]
    (logs / "build_implement-1.jsonl").write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    j = EventJournal(run_dir)
    j.append(
        RunStartedEvent(
            run_id=run_id,
            workflow="wf",
            entry="build",
            policy_file=SourceFile(path="policy.yaml", sha256="abc", copy_path="artifacts/policy-snap.yaml"),
        )
    )
    j.append(
        NodeStartedEvent(
            node_id="build/implement",
            flow="build",
            step_id="implement",
            node_type="agent",
            task_id="TASK-1",
            attempt=1,
            account="claude-sub",
            harness="claude",
            model="sonnet",
            log_path="logs/build_implement-1.jsonl",
        )
    )
    if with_wait:
        j.append(
            NodeWaitingEvent(
                node_id="build/implement",
                task_id="TASK-1",
                reason="limit",
                tokens=5000,
                cost_usd_estimated=0.05,
                duration_ms=1000,
            )
        )
        j.append(
            NodeStartedEvent(
                node_id="build/implement",
                flow="build",
                step_id="implement",
                node_type="agent",
                task_id="TASK-1",
                attempt=1,
                account="claude-sub",
                harness="claude",
                model="sonnet",
                log_path="logs/build_implement-1.jsonl",
            )
        )
    return run_dir


def test_run_read_and_status_view_show_live_tokens_and_estimated_cost(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    run_dir = _write_running_claude_run(runs_dir, "r-live")

    expected_tokens = 1000 + 200 + 100_000 + 10_000
    expected_est = round((1000 * 3.0 + 200 * 15.0 + 100_000 * 0.3 + 10_000 * 3.75) / 1_000_000, 6)

    rr = read_run(runs_dir, "r-live")
    assert rr.tokens == expected_tokens
    assert rr.cost_usd is None
    assert rr.cost_usd_estimated == pytest.approx(expected_est)
    att = rr.attempts[0]
    assert att.tokens == expected_tokens
    assert att.cost_usd is None
    assert att.cost_usd_estimated == pytest.approx(expected_est)

    st = _load_run_state_with_live(run_dir)
    assert st.total_tokens == expected_tokens
    assert not st.has_known_cost
    assert st.has_estimated_cost
    assert st.total_cost_usd_estimated == pytest.approx(expected_est)
    assert st.usage_text is not None


def test_run_read_does_not_double_count_prior_wait_delta(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _write_running_claude_run(runs_dir, "r-wait", with_wait=True)

    live_tokens = 1000 + 200 + 100_000 + 10_000
    live_est = round((1000 * 3.0 + 200 * 15.0 + 100_000 * 0.3 + 10_000 * 3.75) / 1_000_000, 6)

    rr = read_run(runs_dir, "r-wait")
    assert rr.tokens == 5000 + live_tokens
    assert rr.cost_usd is None
    assert rr.cost_usd_estimated == pytest.approx(0.05 + live_est)


def test_load_journaled_policy_accepts_uninstalled_plugins(tmp_path: Path) -> None:
    from dopflow.live_usage import load_journaled_policy

    (tmp_path / "artifacts").mkdir()
    policy = {
        "version": 1,
        "notifiers": ["not-installed-notifier"],
        "accounts": {"a": {"harness": "claude", "billing": "subscription"}},
    }
    (tmp_path / "artifacts" / "p.yaml").write_text(yaml.safe_dump(policy), encoding="utf-8")
    events = [
        RunStartedEvent(
            run_id="r",
            workflow="wf",
            entry="build",
            policy_file=SourceFile(path="policy.yaml", sha256="abc", copy_path="artifacts/p.yaml"),
        )
    ]
    loaded = load_journaled_policy(tmp_path, events)
    assert loaded is not None
    assert loaded.accounts["a"].billing == "subscription"
