"""The agy adapter: stream parsing, hook cleanup and the usage reader."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow_agy.harness import (
    AgyHarness,
    parse_agy_command_output,
    remove_stale_agy_hook,
    summarize_agy_stream,
)
from dopflow_agy.usage import AgyUsageReader, UsageUnreadable, parse_agy_usage, parse_reset_seconds

FIXTURES = Path(__file__).parent / "fixtures"
READ_USAGE = AgyHarness.read_usage  # the real one: conftest replaces it in every test

def test_quirk_b_agy_output_envelope_with_and_without_duration() -> None:
    short = "Command exited with code 0.\n\nCommand output:\n5 passed in 0.4s\n"
    r1 = parse_agy_command_output(short)
    assert r1.kind == "ok"
    assert r1.exit_code == 0
    assert r1.body == "5 passed in 0.4s\n"

    long_ok = "Duration: 14.8s\nCommand exited with code 0.\n\nCommand output:\n42 passed in 14.5s\n"
    r2 = parse_agy_command_output(long_ok)
    assert r2.kind == "ok"
    assert r2.exit_code == 0
    assert r2.body == "42 passed in 14.5s\n"

    long_fail = "Duration: 22.1s\nCommand exited with code 2.\n\nCommand output:\nFAILED test_x.py\n"
    r3 = parse_agy_command_output(long_fail)
    assert r3.kind == "failed"
    assert r3.exit_code == 2
    assert r3.body == "FAILED test_x.py\n"

    no_body = "Duration: 11.0s\nCommand exited with code 0."
    r4 = parse_agy_command_output(no_body)
    assert r4.kind == "ok"
    assert r4.exit_code == 0
    assert r4.body == ""


def test_quirk_c_agy_hook_denial_never_counts_as_failed_exec() -> None:
    lines = [
        json.dumps({"event": "init", "conversation_id": "conv-1"}),
        # Denied by pre-tool hook
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "run_command",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 1,
                    "step_type": "tool",
                    "state": "ERROR",
                    "tool_name": "run_command",
                    "tool_info": {"error": {"message": "Tool call denied by pre-tool hook: forbidden"}},
                },
            }
        ),
        # Second variant: Permission denied
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "write_file",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "step_type": "tool",
                    "state": "ERROR",
                    "tool_name": "write_file",
                    "tool_info": {"error": {"message": "Permission denied"}},
                },
            }
        ),
        # Real passing command (>10s with Duration header)
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "run_command",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "step_type": "tool",
                    "state": "DONE",
                    "tool_name": "run_command",
                    "tool_info": {
                        "output": "Duration: 12.0s\nCommand exited with code 0.\n\nCommand output:\nok\n"
                    },
                },
            }
        ),
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-1",
                    "status": "DONE",
                    "response": "all done",
                    "usage": {"input_tokens": 1000, "cache_read_tokens": 400, "output_tokens": 200},
                },
            }
        ),
    ]
    res = summarize_agy_stream(lines)
    assert res.ok is True
    assert res.session_id == "conv-1"
    assert res.denials == 2
    assert res.exec_runs == 1
    assert res.exec_failures == 0
    assert res.tokens == 1600
    assert res.cached_tokens == 400


def test_agy_usage_parser_placeholder_and_60s_cache() -> None:
    raw = (
        "\x1b[32mGemini Models         Five Hour Limit Remaining  85%    2026-12-08 23:00 CET\x1b[0m\n"
        "Gemini Models         Weekly Limit Remaining     60.5%  2026-12-14 10:00 CET\n"
        "Claude and GPT models Five Hour Limit Remaining  100%   1970-01-01 00:00 UTC\n"
        "Claude and GPT models Weekly Limit Remaining     0%     2026-12-15 12:00 UTC\n"
    )
    parsed = parse_agy_usage(raw)
    assert parsed["gemini"].status == "allowed"
    assert parsed["gemini"].five_hour_util == 0.15
    assert parsed["gemini"].seven_day_util == 0.395
    assert parsed["gemini"].five_hour_resets_at is not None

    assert parsed["claude"].status == "rejected"
    assert parsed["claude"].five_hour_util == 0.0
    assert parsed["claude"].five_hour_resets_at is None  # 1970-01-01 placeholder
    assert parsed["claude"].seven_day_util == 1.0
    assert parse_reset_seconds("1970-01-01 01:00 CET") is None

    calls = 0
    now = [1000.0]

    def fake_cmd() -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return 0, raw

    reader = AgyUsageReader(fake_cmd, ttl_s=60.0, clock=lambda: now[0])
    assert reader.read("gemini") is not None
    assert reader.read("claude") is not None
    assert calls == 1  # cached
    now[0] += 61.0
    assert reader.read("gemini") is not None
    assert calls == 2  # refreshed after 60s


def test_agy_removes_stale_dopflow_hook_key_and_keeps_others(tmp_path: Path) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps({"dopflow": {"PreToolUse": []}, "other": {"PreToolUse": [1]}}), encoding="utf-8"
    )
    remove_stale_agy_hook(tmp_path)
    assert json.loads(hooks_file.read_text(encoding="utf-8")) == {"other": {"PreToolUse": [1]}}


def test_agy_leaves_hooks_json_untouched_without_dopflow_key(tmp_path: Path) -> None:
    hooks_file = tmp_path / "hooks.json"
    raw = '{"other":   {"x": 1}}'
    hooks_file.write_text(raw, encoding="utf-8")
    remove_stale_agy_hook(tmp_path)
    assert hooks_file.read_text(encoding="utf-8") == raw

    missing = tmp_path / "cfg"
    remove_stale_agy_hook(missing)
    assert not missing.exists()


def test_agy_stream_reports_model_from_init_event_and_no_cost() -> None:
    # a session log recorded from a real `agy -p … --output-format stream-json` run, trimmed
    fixture = FIXTURES / "agy_stream.jsonl"
    lines = fixture.read_text(encoding="utf-8").splitlines()
    res = summarize_agy_stream(lines)
    assert res.ok and res.model == "gemini-4-neon-medium"
    assert res.cost_usd is None
    assert res.tokens == 23534 + 46888 + 2496 and res.cached_tokens == 46888
    assert summarize_agy_stream(lines[1:]).model is None


def test_agy_stream_keeps_a_model_reported_after_init() -> None:
    init = json.dumps({"event": "init", "conversation_id": "c1", "init": {"model": "gemini-a"}})
    result = json.dumps(
        {"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "model": "gemini-b"}}
    )
    assert summarize_agy_stream([init, result]).model == "gemini-b"


def test_agy_hook_cleanup_survives_unwritable_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text('{"dopflow": {}}', encoding="utf-8")

    def boom(self: Path, *a: object, **k: object) -> int:
        raise OSError("read-only")

    monkeypatch.setattr(Path, "write_text", boom)
    remove_stale_agy_hook(tmp_path)


def test_agy_hook_cleanup_keeps_a_symlinked_hooks_json(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "hooks.json"
    real.parent.mkdir()
    real.write_text('{"dopflow": {}, "other": 1}', encoding="utf-8")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "hooks.json").symlink_to(real)
    remove_stale_agy_hook(cfg)
    assert (cfg / "hooks.json").is_symlink()
    assert json.loads(real.read_text(encoding="utf-8")) == {"other": 1}


AGY_USAGE_REAL = (
    "Gemini Models\tFive Hour Limit Remaining\t92%\t2026-12-11T03:41:07Z\n"
    "Gemini Models\tWeekly Limit Remaining\t18%\t2026-12-14T14:13:31Z\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n"
    "Claude and GPT models\tWeekly Limit Remaining\t75%\t2026-12-16T08:00:00Z\n"
)


def test_agy_usage_keeps_iso_reset_times_and_reads_unused_five_hour_as_zero() -> None:
    from datetime import UTC, datetime

    def ts(s: str) -> int:
        return int(datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp())

    parsed = parse_agy_usage(AGY_USAGE_REAL)
    assert parsed["gemini"].five_hour_resets_at == ts("2026-12-11T03:41:07")
    assert parsed["gemini"].seven_day_resets_at == ts("2026-12-14T14:13:31")
    assert parsed["gemini"].seven_day_util == 0.82
    assert parsed["claude"].seven_day_resets_at == ts("2026-12-16T08:00:00")
    assert parsed["claude"].five_hour_util == 0.0
    assert parsed["claude"].five_hour_resets_at is None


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
    return PolicySpec.model_validate(
        {
            "accounts": {
                "agy-gemini": {"harness": "agy", "quota_bucket": "gemini", "stop_at": {"five_hour": 0.9, "seven_day": 0.8}},
                "agy-claude": {"harness": "agy", "quota_bucket": "claude", "stop_at": {"five_hour": 0.9, "seven_day": 0.92}},
            },
            "routes": {"task": ["agy-gemini", "agy-claude"]},
        }
    )


def test_plan_status_shows_wait_and_zero_for_agy_account(monkeypatch: pytest.MonkeyPatch) -> None:
    from dopflow.routing import RESET_MARGIN_SECONDS, PolicyRouter

    pol = _policy()
    parsed = parse_agy_usage(AGY_USAGE_REAL)
    gemini = parsed["gemini"]
    now = float(gemini.seven_day_resets_at or 0) - 3600
    monkeypatch.setattr(AgyHarness, "read_usage", lambda self, bucket=None: parsed.get(bucket or ""))
    router = PolicyRouter(pol, clock=lambda: now)
    by_name = {s.name: s for s in router.account_statuses()}
    st = by_name["agy-gemini"]
    assert st.blocked
    assert st.wait_seconds == 3600 + RESET_MARGIN_SECONDS
    claude = by_name["agy-claude"]
    assert claude.five_hour_util == 0.0


def test_dop_plan_shows_wait_and_zero_for_agy_accounts(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from dopflow import cli, routing

    pol = _policy()
    pol_path = tmp_path / "policy.yaml"
    pol_path.write_text(json.dumps(pol.model_dump(mode="json")), encoding="utf-8")
    parsed = parse_agy_usage(AGY_USAGE_REAL)
    monkeypatch.setattr(AgyHarness, "read_usage", lambda self, bucket=None: parsed.get(bucket or ""))
    reset = parse_agy_usage(AGY_USAGE_REAL)["gemini"].seven_day_resets_at
    assert reset is not None
    router_cls = routing.PolicyRouter
    monkeypatch.setattr(routing, "PolicyRouter", lambda pol, **kw: router_cls(pol, clock=lambda: reset - 3600.0, **kw))
    wf = tmp_path / "wf.yaml"
    wf.write_text(json.dumps(_workflow().model_dump(mode="json")), encoding="utf-8")
    res = CliRunner().invoke(
        cli.app,
        ["plan", str(wf), "--policy", str(pol_path), "--only", "TASK-7", "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs")],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    gemini = next(line for line in res.output.splitlines() if "agy-gemini" in line)
    assert re.search(r"blocked \(7d quota 82% .*\) · wait 1h02m", gemini)
    claude = next(line for line in res.output.splitlines() if "agy-claude" in line)
    assert "0% /" in claude


def test_no_session_env_carries_dop_guard(tmp_path: Path) -> None:
    import asyncio

    from dopflow.harnesses.base import ProcessResult
    from dopflow.protocols import SessionRequest

    req = SessionRequest(cwd=tmp_path, prompt="p", model="m", env={"X": "1"}, artifacts_dir=tmp_path / "art")
    seen: list[dict[str, str]] = []

    async def fake(argv, *, cwd, env, on_line=None, withhold_credentials=None):  # type: ignore[no-untyped-def]
        seen.append(dict(env))
        return ProcessResult(returncode=0, lines=[], stderr="")

    asyncio.run(AgyHarness(spawner=fake, config_dir=tmp_path / "gem").run(req))
    assert seen and "DOP_GUARD" not in seen[0]


def test_agy_adapter_reports_the_token_split_of_its_result_event() -> None:
    from dopflow.protocols import TokenUsage

    res = summarize_agy_stream((FIXTURES / "agy_stream.jsonl").read_text(encoding="utf-8").splitlines())
    assert res.cost_usd is None
    assert res.usage == TokenUsage(input=23534, output=2496, thinking=1696, cache_read=46888)


def test_agy_declares_default_model_and_effort() -> None:
    agy = AgyHarness()
    assert agy.default_model == "gemini-4-neon-medium"
    assert agy.fixes_effort("claude-opus-5-5-high")
    assert agy.fixes_effort("gemini-orchestrator")
    assert not agy.fixes_effort("gemini-4-neon")
    assert agy.default_effort("mechanical") == "low"
    assert agy.default_effort("standard") == "medium"
    assert agy.default_effort("reasoning") == "high"
    assert agy.default_effort(None) is None
    assert agy.default_effort("other") is None


def test_agy_adapter_reads_its_session_log_as_steps() -> None:
    def step(index: int, step_type: str, state: str = "ACTIVE", **fields: object) -> str:
        return json.dumps(
            {"event": "step_update", "step_update": {"step_index": index, "step_type": step_type, "state": state, **fields}}
        )

    command = {"name": "run_command", "parameters": {"CommandLine": "pytest"}}
    output = "Command exited with code 1.\n\nCommand output:\n1 failed\r\n"
    read = {"name": "read_file", "parameters": {"Path": "/lane/a.py", "StartLine": 1, "EndLine": 9}}
    steps = AgyHarness().read_log(
        [
            json.dumps({"event": "init", "init": {"model": "g-1", "cwd": "/lane"}}),
            step(0, "user_input", "DONE"),
            step(1, "agent_response", text_delta="I run "),
            step(1, "agent_response", text_delta="the tests."),
            step(1, "agent_response", "DONE"),
            step(2, "tool", tool_name="run_command", tool_info=command),
            step(2, "tool", "DONE", tool_name="run_command", tool_info={**command, "output": output}),
            step(3, "tool", "DONE", tool_name="read_file", tool_info={**read, "output": "9 lines"}),
            step(4, "tool", "ERROR", tool_name="read_file", tool_info={**read, "error": {"message": "no file"}}),
            step(5, "tool", tool_name="run_command", tool_info=command),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "num_turns": 2, "response": "I run the tests."}}),
        ]
    )
    assert [(s.kind, s.title, s.text, s.output, s.failed) for s in steps] == [
        ("session", "g-1", "", "", False),
        ("text", "", "I run the tests.", "", False),
        ("tool", "run_command", "pytest", "1 failed\n", True),
        ("tool", "read_file", "a.py:1-9", "9 lines", False),
        ("tool", "read_file", "a.py:1-9", "no file", True),
        ("tool", "run_command", "pytest", "", False),
        ("result", "success · 2 turns", "", "", False),
    ]


def _agy_step(tokens_in: int, tokens_out: int) -> str:
    return json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "step_type": "agent_response",
                "state": "DONE",
                "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out},
            },
        }
    )


def test_agy_session_stats_init_only_is_unknown() -> None:
    from dopflow_agy.harness import agy_session_stats

    lines = [json.dumps({"event": "init", "conversation_id": "c"})]
    assert agy_session_stats(lines) is None
    assert AgyHarness().read_session_stats(lines) is None
    assert agy_session_stats([]) is None


def test_agy_session_stats_live_step_update_reports_usage() -> None:
    lines = [json.dumps({"event": "init", "conversation_id": "c"}), _agy_step(100, 20)]
    stats = AgyHarness().read_session_stats(lines)
    assert stats is not None
    assert stats.cost_usd is None
    assert stats.tokens == 120
    assert stats.usage is not None
    assert stats.usage.input == 100
    assert stats.usage.output == 20


def test_agy_session_stats_result_event() -> None:
    from dopflow_agy.harness import agy_session_stats

    lines = [
        json.dumps({"event": "init", "conversation_id": "c"}),
        json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "completed",
                    "duration_seconds": 2.5,
                    "usage": {"input_tokens": 300, "output_tokens": 50},
                },
            }
        ),
    ]
    stats = agy_session_stats(lines)
    assert stats is not None
    assert stats.tokens == 350
    assert stats.duration_ms == 2500
    assert stats.usage is not None and stats.usage.input == 300


@pytest.mark.parametrize(("status", "returncode", "kind"), [
    ("ERROR", 1, "error"),
    ("CANCELED", -15, "cancelled"),
    ("SUCCESS", 130, "cancelled"),
])
def test_agy_answer_text_is_no_limit_signal(status: str, returncode: int, kind: str) -> None:
    result = {"status": status, "response": "Handle 429, the quota and the rate limit."}
    res = summarize_agy_stream([json.dumps({"event": "result", "result": result})], returncode=returncode)
    assert res.end_kind == kind


@pytest.mark.parametrize("failure", ["exit", "timeout", "missing", "unrecognised"])
def test_failed_agy_quota_read_raises_and_is_cached(failure: str) -> None:
    calls = 0
    now = [1000.0]

    def command() -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if failure == "timeout":
            raise subprocess.TimeoutExpired("agy usage", 15)
        if failure == "missing":
            raise FileNotFoundError("agy")
        return (1, "boom") if failure == "exit" else (0, "boom")

    reader = AgyUsageReader(command, ttl_s=60.0, clock=lambda: now[0])
    for bucket in ("gemini", "claude", "gemini"):
        with pytest.raises(UsageUnreadable, match="agy usage"):
            reader.read(bucket)
    assert calls == 1
    now[0] += 61.0
    with pytest.raises(UsageUnreadable):
        reader.read("gemini")
    assert calls == 2


def test_router_warns_about_a_failed_agy_quota_read(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dopflow.routing import PolicyRouter

    monkeypatch.setattr(AgyHarness, "read_usage", READ_USAGE)
    reader = AgyUsageReader(lambda: (1, "not logged in"))
    router = PolicyRouter(_policy(), adapter_of=lambda name: AgyHarness(usage_reader=reader))
    assert router.rate_of("agy-gemini") is None
    assert "not logged in" in caplog.text
