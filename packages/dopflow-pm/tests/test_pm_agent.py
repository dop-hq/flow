"""Tests for `dopflow-pm` covering ADR-0009 and TASK-0218 acceptance criteria."""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dopflow.plugin import RoundEnded, RoundStarted, UnitEnded
from dopflow_pm.config import DispatchConfig, PmConfig, SlackConfig, load_pm_config
from dopflow_pm.daemon import PmDaemon, PmService
from dopflow_pm.dispatch import (
    AccountHeadroom,
    DispatchCandidate,
    DispatchContext,
    evaluate_dispatch,
    execute_dispatch,
)
from dopflow_pm.evidence import (
    ApprovalRequiredError,
    ClassAViolationError,
    CommandGate,
    assert_class_a_path,
    collect_run_evidence,
    format_escalation_briefing,
    format_wave_briefing,
    is_read_only_command,
    parse_go,
    redact_exec_text,
)
from dopflow_pm.heartbeat import check_stalled
from dopflow_pm.memory import PmMemoryStore
from dopflow_pm.notifier import PmNotifier, classify_event
from dopflow_pm.setup_wizard import merge_policy_pm, run_setup_wizard
from dopflow_pm.slack import SlackSocketClient


def _write_events(runs_dir: Path, run_id: str, events: list[dict[str, Any]]) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "events.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return path


# ------------------------------------------------------------------ AC #1: Notifier


def test_notifier_classifies_and_forwards_events_over_socket_without_blocking(tmp_path: Path) -> None:
    inbox_path = tmp_path / "inbox.jsonl"
    received: list[dict[str, Any]] = []
    ready = threading.Event()
    done = threading.Event()

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="pm-") as sock_dir:
        sock_path = Path(sock_dir) / "pm.sock"

        def _server() -> None:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                srv.bind(str(sock_path))
                srv.listen(8)
                srv.settimeout(3.0)
                ready.set()
                while len(received) < 4:
                    try:
                        conn, _ = srv.accept()
                    except TimeoutError:
                        break
                    with conn:
                        data = conn.recv(65536).decode("utf-8")
                        for line in data.splitlines():
                            if line.strip():
                                received.append(json.loads(line))
                done.set()

        thread = threading.Thread(target=_server, daemon=True)
        thread.start()
        assert ready.wait(timeout=2.0)

        notifier = PmNotifier(socket_path=sock_path, inbox_path=inbox_path)
        assert classify_event(RoundStarted(round_id="w1", units=["T-1"])) is None
        assert classify_event(UnitEnded(unit_id="T-1", run_id="r0", status="ok", landed=True)) is None

        events = [
            UnitEnded(unit_id="T-1", run_id="r1", status="failed", error="pytest exited 1"),
            UnitEnded(unit_id="T-2", run_id="r2", status="parked", error="needs spec clarification"),
            UnitEnded(unit_id="T-3", run_id="r3", status="failed", error="review loop exhausted max attempts"),
            RoundEnded(round_id="w1", ok=False, landed=False, units=["T-1", "T-2", "T-3"]),
            RoundStarted(round_id="w1", units=["T-1"]),  # ignored
        ]
        t0 = time.monotonic()
        for ev in events:
            notifier.notify(ev)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5  # non-blocking

        assert notifier.flush(timeout=3.0)
        assert done.wait(timeout=3.0)
        thread.join(timeout=2.0)

    assert [item["trigger"] for item in received] == [
        "run_failed",
        "run_parked",
        "loop_exhausted",
        "wave_completed",
    ]


def test_resolved_socket_path_uses_xdg_runtime_dir_with_short_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep_state = tmp_path / ("very_long_segment_" * 6) / "pm-state"
    cfg = PmConfig(state_dir=deep_state)

    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    sock_xdg = cfg.resolved_socket_path()
    assert sock_xdg.parent == Path("/run/user/1000/dopflow-pm")
    assert sock_xdg.suffix == ".sock"
    assert len(sock_xdg.stem) == 12
    assert len(str(sock_xdg).encode("utf-8")) < 100

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    sock_tmp = cfg.resolved_socket_path()
    assert sock_tmp.parent == Path.home() / ".dopflow-pm" / "run"
    assert sock_tmp.name == sock_xdg.name
    assert len(str(sock_tmp).encode("utf-8")) < 100


def test_notifier_spools_to_inbox_and_never_raises_when_daemon_is_down(tmp_path: Path) -> None:
    notifier = PmNotifier(
        socket_path=tmp_path / "missing.sock",
        inbox_path=tmp_path / "inbox.jsonl",
        socket_timeout=0.1,
    )
    notifier.notify(UnitEnded(unit_id="T-9", run_id="r9", status="failed", error="boom"))
    assert notifier.flush(timeout=2.0)

    lines = (tmp_path / "inbox.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    envelope = json.loads(lines[0])
    assert envelope["trigger"] == "run_failed"
    assert envelope["event"]["run_id"] == "r9"


# ------------------------------------------------------------------ AC #2: Heartbeat


def test_heartbeat_wakes_only_on_stale_runs_and_alerts_once_per_stall_state(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    state_dir = tmp_path / "pm-state"
    now = datetime(2026, 12, 15, 20, 0, tzinfo=UTC)

    _write_events(runs_dir, "r-fresh", [{"kind": "node_started", "ts": (now - timedelta(minutes=5)).isoformat()}])
    _write_events(runs_dir, "r-stale", [{"kind": "node_started", "ts": (now - timedelta(minutes=45)).isoformat()}])
    _write_events(runs_dir, "r-parked", [{"kind": "task_parked", "ts": (now - timedelta(minutes=150)).isoformat()}])

    status_payload = {
        "units": {
            "T-fresh": {"run_id": "r-fresh", "status": "running"},
            "T-stale": {"run_id": "r-stale", "status": "running"},
            "T-parked": {"run_id": "r-parked", "status": "parked"},
        }
    }

    first = check_stalled(
        status_payload=status_payload,
        runs_dir=runs_dir,
        state_dir=state_dir,
        staleness_minutes=30.0,
        parked_staleness_minutes=120.0,
        now=now,
    )
    assert {(a.run_id, a.kind) for a in first} == {
        ("r-stale", "active_stalled"),
        ("r-parked", "parked_stalled"),
    }

    # Same stall state 10 minutes later produces ZERO duplicate alerts
    second = check_stalled(
        status_payload=status_payload,
        runs_dir=runs_dir,
        state_dir=state_dir,
        staleness_minutes=30.0,
        parked_staleness_minutes=120.0,
        now=now + timedelta(minutes=10),
    )
    assert second == []

    # If r-stale advances to a new event and stalls again later, it alerts once for the new stall state
    new_ts = (now + timedelta(minutes=15)).isoformat()
    _write_events(runs_dir, "r-fresh", [{"kind": "node_started", "ts": (now + timedelta(minutes=55)).isoformat()}])
    _write_events(runs_dir, "r-stale", [{"kind": "node_ended", "ts": new_ts}])
    third = check_stalled(
        status_payload=status_payload,
        runs_dir=runs_dir,
        state_dir=state_dir,
        staleness_minutes=30.0,
        parked_staleness_minutes=120.0,
        now=now + timedelta(minutes=60),
    )
    assert len(third) == 1
    assert third[0].run_id == "r-stale"
    assert third[0].last_event_ts == new_ts


# ------------------------------------------------------------------ AC #3: Shared memory & Slack Socket Mode


class _FakeTransport:
    def __init__(self, frames: list[str]) -> None:
        self._frames = list(frames)
        self.sent: list[str] = []
        self.closed = False

    async def recv_text(self) -> str | None:
        return self._frames.pop(0) if self._frames else None

    async def send_text(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True


def test_slack_and_terminal_harnesses_share_local_memory_and_repo_product_docs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "docs" / "product").mkdir(parents=True)
    (repo / "docs" / "product" / "ROADMAP.md").write_text(
        "# Roadmap\n\n## Active Milestone\n\n- M2-wave-autonomy\n\n## Non-Goals\n\n- Hosted SaaS control plane\n",
        encoding="utf-8",
    )
    (repo / "docs" / "product" / "DECISIONS.md").write_text(
        "# Product Decisions\n\n| Date | Decision | Reason |\n|---|---|---|\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "outside-git-pm-state"

    cfg = PmConfig(
        project="demo",
        state_dir=state_dir,
        slack=SlackConfig(enabled=True, channel="C123", allowed_user_ids=["U1"]),
    )
    seen_prompts: list[tuple[str, str]] = []

    def _fake_runner(harness: str, prompt: str) -> str:
        seen_prompts.append((harness, prompt))
        # Simulate the agent updating shared PM_STATE.md during close-out
        store = PmMemoryStore(state_dir=state_dir, repo=repo)
        store.write_state(f"# PM State\n\nLast updated via {harness}.\n")
        return f"Handled by {harness}"

    service = PmService(cfg, repo=repo, harness_runner=_fake_runner)

    # 1. Slack Socket Mode message updates shared PM_STATE.md and log/YYYY-MM.md
    posted: list[tuple[str, str, str | None]] = []
    slack_client = SlackSocketClient(
        cfg.slack,
        on_message=lambda msg, hist: service.handle_operator_message(
            msg.text, channel=f"slack:{msg.channel}", thread_history=hist
        ),
        post_fn=lambda ch, text, ts: posted.append((ch, text, ts)),
    )
    envelope = json.dumps(
        {
            "envelope_id": "env-1",
            "type": "events_api",
            "payload": {
                "event": {
                    "type": "app_mention",
                    "user": "U1",
                    "channel": "C123",
                    "text": "Plan next wave",
                    "ts": "1700000001.000100",
                }
            },
        }
    )
    transport = _FakeTransport([envelope])
    asyncio.run(slack_client.run_session(transport))

    assert json.loads(transport.sent[0]) == {"envelope_id": "env-1"}
    assert posted == [("C123", "Handled by claude", "1700000001.000100")]
    assert "Last updated via claude." in service.memory.read_state()

    # 2. Local terminal harness (`agy`) reads the exact same PM_STATE.md written by Slack
    reply_agy = service.handle_operator_message("Continue from mobile", channel="terminal:agy", harness="agy")
    assert reply_agy == "Handled by agy"
    assert "Last updated via claude." in seen_prompts[1][1]
    assert "Last updated via agy." in service.memory.read_state()

    # Episodic log has both Slack and terminal entries outside repo
    logs = service.memory.search_logs("operator_message")
    assert len(logs) == 2
    assert not (repo / "PM_STATE.md").exists()

    # DECISIONS.md requires explicit operator Go
    with pytest.raises(PermissionError):
        service.memory.append_decision(decision="Drop X", reason="Scope", operator_go=False)
    service.memory.append_decision(decision="Keep Option A", reason="Zero infra", operator_go=True)
    assert "Keep Option A" in service.memory.read_decisions()


# ------------------------------------------------------------------ AC #4: Class A evidence & Go gate


def test_class_a_evidence_boundary_citations_and_go_gate(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    state_dir = tmp_path / "pm-state"

    # Class C runner session logs MUST be rejected
    with pytest.raises(ClassAViolationError):
        assert_class_a_path(runs_dir / "r-1" / "logs" / "implement.jsonl")

    # Redaction strips secrets from exec logs
    redacted = redact_exec_text("token=supersecret\nxoxb-12345-abc\nok line\n")
    assert "supersecret" not in redacted
    assert "xoxb-12345-abc" not in redacted
    assert "ok line" in redacted

    _write_events(
        runs_dir,
        "r-fail",
        [
            {"kind": "node_started", "node": "build/test", "task_id": "TASK-0218", "ts": "2026-12-15T19:00:00+00:00"},
            {
                "kind": "node_ended",
                "node": "build/test",
                "exit_code": 1,
                "error": "pytest failed",
                "outputs": {"review.findings": [{"severity": "high", "file": "src/a.py", "line": 12, "body": "bug"}]},
                "ts": "2026-12-15T19:02:00+00:00",
            },
            {"kind": "run_ended", "status": "failed", "error": "pytest failed", "ts": "2026-12-15T19:02:01+00:00"},
        ],
    )
    citation = collect_run_evidence(runs_dir, "r-fail")
    briefing, proposals = format_escalation_briefing(citation, non_goals=["Hosted SaaS"])
    assert "run_id=`r-fail`" in briefing
    assert "node=`build/test`" in briefing
    assert "exit_code=`1`" in briefing
    assert "[high] src/a.py:12 bug" in briefing

    wave_brief = format_wave_briefing(
        round_id="w-10",
        ok=True,
        landed=True,
        units=[{"unit_id": "TASK-0001", "run_id": "r-u1", "status": "ok", "landed": True}],
        next_wave_candidates=["TASK-0002"],
    )
    assert "run_id=w-10" in wave_brief
    assert "TASK-0001" in wave_brief

    # CommandGate blocks state-changing commands without Stage 2+ and explicit Go
    gate = CommandGate(state_dir, repo=tmp_path)
    gate.record_proposals(proposals)
    assert is_read_only_command(["dop", "status", "--json"])
    assert not is_read_only_command(["dop", "resume", "r-fail"])
    assert parse_go("Go resume-r-fail") == "resume-r-fail"
    assert parse_go("No, hold on") is None

    with pytest.raises(ApprovalRequiredError):
        gate.execute(["dop", "resume", "r-fail"], operator_reply="Go", stage=1)
    with pytest.raises(ApprovalRequiredError):
        gate.execute(["dop", "resume", "r-fail"], operator_reply="maybe later", stage=2)


# ------------------------------------------------------------------ AC #6: Stage 3 bounded dispatch


def _base_dispatch_context(**overrides: Any) -> DispatchContext:
    defaults: dict[str, Any] = {
        "active_milestone": "M2",
        "non_goals": ["hosted SaaS control plane"],
        "ready_count": 0,
        "active_count": 0,
        "active_in_verification": False,
        "active_modules": set(),
        "base_green": True,
        "last_wave_green": True,
        "unresolved_escalation": False,
        "accounts": [
            AccountHeadroom(name="claude-sub", opt_in=False, headroom=0.45),
            AccountHeadroom(name="claude-api", opt_in=True, headroom=0.95),
        ],
        "candidates": [
            DispatchCandidate(
                task_id="TASK-101",
                title="Add metric",
                status="To Do",
                milestone="M2",
                acceptance_criteria_count=2,
                modules=["metrics"],
            ),
            DispatchCandidate(
                task_id="TASK-102",
                title="Add parser",
                status="To Do",
                milestone="M2",
                acceptance_criteria_count=3,
                modules=["parser"],
            ),
            DispatchCandidate(
                task_id="TASK-103",
                title="Hosted SaaS control plane",
                status="To Do",
                milestone="M2",
                acceptance_criteria_count=2,
                modules=["saas"],
            ),
            DispatchCandidate(
                task_id="TASK-104",
                title="Missing criteria",
                status="To Do",
                milestone="M2",
                acceptance_criteria_count=0,
                modules=["other"],
            ),
        ],
    }
    defaults.update(overrides)
    return DispatchContext(**defaults)


def test_stage3_dispatch_enforces_opt_in_wip_budget_quota_stop_on_red_and_notifies(tmp_path: Path) -> None:
    state_dir = tmp_path / "pm-state"
    now = datetime(2026, 12, 15, 20, 0, tzinfo=UTC)

    # Disabled by default (Stage 1)
    default_cfg = PmConfig()
    assert not evaluate_dispatch(default_cfg, _base_dispatch_context(), state_dir=state_dir, now=now).allowed

    stage3_cfg = PmConfig(
        stage=3,
        dispatch=DispatchConfig(
            enabled=True,
            wip_cap=2,
            batch_cap=2,
            budget_per_window=2,
            budget_window_hours=24.0,
            min_quota_headroom=0.20,
            start_wave=True,
        ),
    )

    # Stop-on-red blocks dispatch
    red_decision = evaluate_dispatch(
        stage3_cfg, _base_dispatch_context(last_wave_green=False), state_dir=state_dir, now=now
    )
    assert not red_decision.allowed
    assert "Stop-on-red" in red_decision.reason

    # Only opt_in account having headroom is rejected (never auto-dispatch onto opt_in)
    opt_in_only = _base_dispatch_context(
        accounts=[
            AccountHeadroom(name="claude-sub", opt_in=False, headroom=0.05),
            AccountHeadroom(name="claude-api", opt_in=True, headroom=0.95),
        ]
    )
    quota_decision = evaluate_dispatch(stage3_cfg, opt_in_only, state_dir=state_dir, now=now)
    assert not quota_decision.allowed
    assert "non-opt_in" in quota_decision.reason

    # Happy path: promotes dispatch-ready tasks (skips Non-Goal TASK-103 and 0-AC TASK-104), notifies operator
    promoted: list[str] = []
    notices: list[str] = []
    waves_started: list[bool] = []
    decision = execute_dispatch(
        stage3_cfg,
        _base_dispatch_context(),
        state_dir=state_dir,
        promote_fn=promoted.append,
        notify_fn=notices.append,
        start_wave_fn=lambda: waves_started.append(True),
        now=now,
    )
    assert decision.allowed
    assert promoted == ["TASK-101", "TASK-102"]
    assert waves_started == [True]
    assert len(notices) == 1
    assert "TASK-101" in notices[0] and "TASK-102" in notices[0]
    assert "Remaining dispatch budget: 0" in notices[0]

    # Budget exhausted on second call within window
    exhausted = evaluate_dispatch(stage3_cfg, _base_dispatch_context(), state_dir=state_dir, now=now)
    assert not exhausted.allowed
    assert "budget" in exhausted.reason.lower()


def test_policy_config_loading_and_daemon_inbox_drain(tmp_path: Path) -> None:
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "version: 1\naccounts: {}\npm:\n  project: demo\n  stage: 2\n  staleness_minutes: 15\n",
        encoding="utf-8",
    )
    cfg = load_pm_config(policy_path=policy_path)
    assert cfg.project == "demo"
    assert cfg.stage == 2
    assert cfg.staleness_minutes == 15.0

    # Daemon drains spooled inbox events and produces briefings
    state_dir = tmp_path / "pm-state"
    cfg = cfg.model_copy(update={"state_dir": state_dir})
    briefings: list[str] = []
    service = PmService(cfg, repo=tmp_path, notify_fn=briefings.append)
    inbox = cfg.resolved_inbox_path(tmp_path)
    inbox.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_text(
        json.dumps(
            {
                "trigger": "wave_completed",
                "event": {"round_id": "w-99", "ok": True, "landed": True, "units": ["TASK-0010"]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    daemon = PmDaemon(service)
    drained = daemon.drain_inbox()
    assert len(drained) == 1
    assert "w-99" in briefings[0]


def test_setup_wizard_guides_slack_config_preserves_policy_and_never_writes_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOP_PM_STATE_DIR", str(tmp_path / "pm-state"))
    import yaml

    repo = tmp_path / "myproj"
    repo.mkdir()
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "accounts": {"claude-sub": {"harness": "claude"}},
                "burst": {"enabled": True},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    prompts = iter(
        [
            "myproj",  # project
            "2",  # stage
            "agy",  # harness
            "20",  # staleness_minutes
            "90",  # parked_staleness_minutes
            "",  # Slack 1/4 (manifest)
            "xapp-secret-token",  # Slack 2/4 (xapp-)
            "xoxb-secret-token",  # Slack 3/4 (install / xoxb-)
            "C0123456789",  # channel_id
            "U0123456789",  # user_id
        ]
    )
    confirms = iter(
        [
            True,  # configure Slack
            True,  # add pm to notifiers
            True,  # write policy.yaml
        ]
    )
    output: list[str] = []

    result = run_setup_wizard(
        repo=repo,
        policy_path=policy_path,
        prompt_fn=lambda *_args, **_kw: next(prompts),
        confirm_fn=lambda *_args, **_kw: next(confirms),
        echo_fn=output.append,
        verify_app_token_fn=lambda tok: f"wss://fake/{tok[:4]}",
        verify_bot_token_fn=lambda _tok: "dopflow-pm@acme",
    )

    assert result.wrote_policy is True
    assert result.slack_verified is True
    assert result.state_path.is_file()
    assert (tmp_path / "pm-state").stat().st_mode & 0o777 == 0o700
    assert result.slack_env_path is not None and result.slack_env_path.is_file()
    assert (result.slack_env_path.stat().st_mode & 0o777) == 0o600

    # SlackConfig loads tokens automatically from slack.env when env vars are unset
    loaded_cfg = load_pm_config(policy_path=policy_path)
    assert loaded_cfg.slack.app_token() == "xapp-secret-token"
    assert loaded_cfg.slack.bot_token() == "xoxb-secret-token"

    saved_text = policy_path.read_text(encoding="utf-8")
    # Raw Slack secrets must NEVER be written into policy.yaml
    assert "xapp-secret-token" not in saved_text
    assert "xoxb-secret-token" not in saved_text

    saved = yaml.safe_load(saved_text)
    assert saved["accounts"] == {"claude-sub": {"harness": "claude"}}
    assert saved["burst"] == {"enabled": True}
    assert "pm" in saved["notifiers"]
    assert saved["pm"]["stage"] == 2
    assert saved["pm"]["runner"]["harness"] == "agy"
    assert saved["pm"]["slack"]["enabled"] is True
    assert saved["pm"]["slack"]["channel"] == "C0123456789"
    assert saved["pm"]["slack"]["allowed_user_ids"] == ["U0123456789"]

    # merge_policy_pm deduplicates 'pm' in notifiers
    merged_again = merge_policy_pm(saved, pm_block=saved["pm"], enable_notifier=True)
    assert merged_again["notifiers"].count("pm") == 1

