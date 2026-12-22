"""The claude adapter: stream parsing, settings, arguments and the session log decoder."""

import json
from pathlib import Path

import pytest

from dopflow_claude.harness import ClaudeHarness, build_settings, summarize_claude_stream

FIXTURES = Path(__file__).parent / "fixtures"

def test_build_settings_carries_no_hooks() -> None:
    settings = build_settings(bash_timeout_ms=1000, max_bash_timeout_ms=2000)
    assert "hooks" not in settings
    assert settings["env"]["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] == "0"


def test_claude_stream_summary_rate_and_denials() -> None:
    lines = [
        json.dumps({"type": "system", "session_id": "sess-cl-1"}),
        json.dumps(
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "allowed_warning",
                    "unifiedWindows": {"five_hour": {"utilization": 0.78, "resetsAt": 1700001000}},
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "session_id": "sess-cl-1",
                "result": "done",
                "is_error": False,
                "total_cost_usd": 0.12,
                "permission_denials": [{"tool_name": "Bash", "reason": "denied"}],
                "modelUsage": {"opus": {"inputTokens": 500, "outputTokens": 100, "cacheReadInputTokens": 200}},
            }
        ),
    ]
    res = summarize_claude_stream(lines)
    assert res.ok is True
    assert res.session_id == "sess-cl-1"
    assert res.cost_usd == 0.12
    assert res.tokens == 800
    assert res.denials == 1
    assert res.rate is not None and res.rate.five_hour_util == 0.78


def test_build_settings_sets_bash_default_and_max_timeout() -> None:
    from dopflow_claude.harness import build_settings

    env = build_settings(bash_timeout_ms=600_000, max_bash_timeout_ms=1_800_000)["env"]
    assert env["BASH_DEFAULT_TIMEOUT_MS"] == "600000"
    assert env["BASH_MAX_TIMEOUT_MS"] == "1800000"


def test_claude_session_bash_default_timeout_is_shorter_than_its_maximum(tmp_path: Path) -> None:
    from dopflow.protocols import SessionRequest
    from dopflow_claude.harness import DEFAULT_BASH_TIMEOUT_MS, MAX_BASH_TIMEOUT_MS, ClaudeHarness

    req = SessionRequest(cwd=tmp_path, prompt="p", model="m", artifacts_dir=tmp_path / "art")
    path, _ = ClaudeHarness().prepare(req)
    env = json.loads(path.read_text(encoding="utf-8"))["env"]
    default, maximum = int(env["BASH_DEFAULT_TIMEOUT_MS"]), int(env["BASH_MAX_TIMEOUT_MS"])
    assert (default, maximum) == (DEFAULT_BASH_TIMEOUT_MS, MAX_BASH_TIMEOUT_MS)
    # claude's own default of 120 s is too short for the gate; a hung call ends well before the maximum
    assert 120_000 < default < maximum == 1_800_000

    path, _ = ClaudeHarness(bash_timeout_ms=5_000, max_bash_timeout_ms=60_000).prepare(req)
    env = json.loads(path.read_text(encoding="utf-8"))["env"]
    assert (env["BASH_DEFAULT_TIMEOUT_MS"], env["BASH_MAX_TIMEOUT_MS"]) == ("5000", "60000")


def test_claude_stream_reports_model_from_init_event() -> None:
    # a system/init line recorded from a real `claude -p --output-format stream-json` run
    fixture = FIXTURES / "claude_init_event.jsonl"
    init = fixture.read_text(encoding="utf-8").strip()
    result = json.dumps({"type": "result", "session_id": "s1", "result": "ok", "is_error": False})
    assert summarize_claude_stream([init, result]).model == "claude-opus-5-5"
    assert summarize_claude_stream([result]).model is None


def _result(cost: float, tokens: int, cached: int, sid: str = "s1") -> str:
    return json.dumps(
        {
            "type": "result",
            "session_id": sid,
            "result": "ok",
            "is_error": False,
            "total_cost_usd": cost,
            "modelUsage": {"m": {"inputTokens": tokens - cached, "cacheReadInputTokens": cached}},
        }
    )


def test_resumed_claude_session_reports_only_its_delta() -> None:
    first = summarize_claude_stream([_result(0.2045, 1000, 400)])
    assert (first.tokens, first.cached_tokens, first.cost_usd) == (1000, 400, 0.2045)
    second = summarize_claude_stream(
        [_result(0.2510, 1080, 470)], prior_tokens=1000, prior_cached_tokens=400, prior_cost_usd=0.2045
    )
    assert (second.tokens, second.cached_tokens) == (80, 70)
    assert second.cost_usd == pytest.approx(0.0465)


def test_last_result_event_is_the_cumulative_total() -> None:
    res = summarize_claude_stream(
        [_result(0.30, 1500, 500), _result(0.35, 1700, 600)],
        prior_tokens=1000,
        prior_cached_tokens=400,
        prior_cost_usd=0.2,
    )
    assert (res.tokens, res.cached_tokens) == (700, 200)
    assert res.cost_usd == pytest.approx(0.15)


def test_session_totals_and_status_sum_to_last_cumulative_total() -> None:
    from dopflow.journal import (
        NodeCompletedEvent,
        SessionBoundEvent,
        reconstruct_state,
        session_totals,
    )

    cumulative = [0.2045, 0.2510, 0.2862]
    events: list = []
    prior = 0.0
    for i, cum in enumerate(cumulative):
        # each attempt starts from totals derived from the journal so far (also true after `dop resume`)
        _, _, prior = session_totals(events, "sess")
        res = summarize_claude_stream([_result(cum, 100 * (i + 1), 0)], prior_cost_usd=prior,
                                      prior_tokens=session_totals(events, "sess")[0])
        events.append(SessionBoundEvent(node_id="f/implement", task_id="T", session_id="sess"))
        events.append(
            NodeCompletedEvent(node_id="f/implement", task_id="T", tokens=res.tokens, cost_usd=res.cost_usd)
        )
    assert session_totals(events, "sess")[2] == pytest.approx(0.2862)
    assert session_totals(events, "sess")[0] == 300
    assert session_totals(events, "other") == (0, 0, 0.0)
    state = reconstruct_state(events)
    assert state.total_cost_usd == pytest.approx(0.2862)
    assert state.total_tokens == 300


def test_claude_args_pass_the_route_effort(tmp_path: Path) -> None:
    from dopflow_claude.harness import claude_args

    args = claude_args(prompt="p", model="opus", effort="low", settings_path=tmp_path / "s.json", resume=None)
    assert args[args.index("--effort") + 1] == "low"
    no_effort = claude_args(prompt="p", model="opus", effort=None, settings_path=tmp_path / "s.json", resume=None)
    assert "--effort" not in no_effort


def test_claude_args_split_the_effort_suffix_off_the_model_name(tmp_path: Path) -> None:
    from dopflow_claude.harness import claude_args

    for suffix in ("low", "medium", "high", "xhigh", "max"):
        args = claude_args(
            prompt="p", model=f"claude-opus-5-5-{suffix}", effort=None, settings_path=tmp_path / "s.json", resume=None
        )
        assert args[args.index("--model") + 1] == "claude-opus-5-5"
        assert args[args.index("--effort") + 1] == suffix
    plain = claude_args(prompt="p", model="claude-opus-5-5", effort=None, settings_path=tmp_path / "s.json", resume=None)
    assert plain[plain.index("--model") + 1] == "claude-opus-5-5"
    assert "--effort" not in plain


def test_claude_settings_path_is_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dopflow.protocols import SessionRequest
    from dopflow_claude.harness import ClaudeHarness

    monkeypatch.chdir(tmp_path)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    req = SessionRequest(cwd=worktree, prompt="p", model="opus", artifacts_dir=Path("rel/artifacts"))
    settings_path, _ = ClaudeHarness().prepare(req)
    assert settings_path.is_absolute()
    assert settings_path.is_file()


def test_claude_adapter_decodes_its_session_log() -> None:
    from dopflow_claude.harness import ClaudeHarness, decode_claude_log_line

    assert ClaudeHarness().decode_log_line('{"type":"system","subtype":"init","model":"m-1"}') == (
        "session started · m-1"
    )
    call = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls\nmore"}}]},
    }
    assert decode_claude_log_line(json.dumps(call)) == "Bash: ls"
    text = {"type": "assistant", "message": {"content": [{"type": "text", "text": "\nFirst line\nsecond"}]}}
    assert decode_claude_log_line(json.dumps(text)) == "First line"
    thinking = {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "x"}]}}
    assert decode_claude_log_line(json.dumps(thinking)) is None
    failed = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "is_error": True, "content": "boom\ntrace"}]},
    }
    assert decode_claude_log_line(json.dumps(failed)) == "tool error: boom"
    ok_result = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "fine"}]}}
    assert decode_claude_log_line(json.dumps(ok_result)) is None
    assert decode_claude_log_line('{"type":"rate_limit_event"}') is None
    assert decode_claude_log_line("not json") is None


def test_no_session_env_carries_dop_guard(tmp_path: Path) -> None:
    from dopflow.protocols import SessionRequest
    from dopflow_claude.harness import ClaudeHarness

    req = SessionRequest(cwd=tmp_path, prompt="p", model="m", env={"X": "1"}, artifacts_dir=tmp_path / "art")
    _, env = ClaudeHarness().prepare(req)
    assert "DOP_GUARD" not in env
    assert "hooks" not in json.loads((tmp_path / "art" / "claude-settings-session.json").read_text())


def test_claude_declares_default_model_and_effort() -> None:
    claude = ClaudeHarness()
    assert claude.default_model == "opus"
    assert not claude.fixes_effort("opus")
    assert claude.fixes_effort("claude-opus-5-5-high")
    assert claude.split_effort("claude-opus-5-5-high") == ("claude-opus-5-5", "high")
    assert claude.split_effort("opus") == ("opus", None)
    for tier in ("mechanical", "standard", "reasoning", None):
        assert claude.default_effort(tier) is None


def test_claude_stream_populates_usage_and_resumed_delta() -> None:
    from dopflow.protocols import TokenUsage

    # 1. modelUsage (camelCase)
    res_line = json.dumps(
        {
            "type": "result",
            "session_id": "s1",
            "result": "ok",
            "is_error": False,
            "total_cost_usd": 0.25,
            "modelUsage": {
                "claude-opus": {
                    "inputTokens": 1200,
                    "outputTokens": 350,
                    "cacheReadInputTokens": 40000,
                    "cacheCreationInputTokens": 5000,
                }
            },
        }
    )
    first = summarize_claude_stream([res_line])
    assert first.usage == TokenUsage(input=1200, output=350, cache_read=40000, cache_write=5000)

    # 2. resumed-session delta subtracts prior_usage and clamps at 0
    res_line_2 = json.dumps(
        {
            "type": "result",
            "session_id": "s1",
            "result": "ok",
            "is_error": False,
            "total_cost_usd": 0.40,
            "modelUsage": {
                "claude-opus": {
                    "inputTokens": 1500,
                    "outputTokens": 500,
                    "cacheReadInputTokens": 65000,
                    "cacheCreationInputTokens": 4000,
                }
            },
        }
    )
    second = summarize_claude_stream([res_line_2], prior_usage=first.usage)
    assert second.usage == TokenUsage(input=300, output=150, cache_read=25000, cache_write=0)

    # 2b. resumed legacy session (prior_tokens without prior_usage) omits usage instead of over-counting
    legacy_resumed = summarize_claude_stream([res_line_2], prior_tokens=1000, prior_cached_tokens=400)
    assert legacy_resumed.usage is None

    # 3. fallback to last["usage"] (snake_case) when modelUsage is absent
    usage_only = json.dumps(
        {
            "type": "result",
            "session_id": "s2",
            "result": "ok",
            "is_error": False,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 40,
                "cache_read_input_tokens": 2000,
                "cache_creation_input_tokens": 500,
            },
        }
    )
    assert summarize_claude_stream([usage_only]).usage == TokenUsage(
        input=100, output=40, cache_read=2000, cache_write=500
    )

    # 4. fallback to assistant messages when no result event arrived
    msg_line = json.dumps(
        {
            "type": "assistant",
            "session_id": "s3",
            "message": {
                "id": "m1",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 300,
                    "cache_creation_input_tokens": 40,
                },
            },
        }
    )
    assert summarize_claude_stream([msg_line], returncode=1).usage == TokenUsage(
        input=10, output=20, cache_read=300, cache_write=40
    )

    # 5. empty stream reports no usage
    assert summarize_claude_stream([], returncode=1).usage is None


def test_claude_adapter_reads_its_session_log_as_steps() -> None:
    from dopflow_claude.harness import ClaudeHarness

    def assistant(*blocks: dict, **extra: object) -> str:
        return json.dumps({"type": "assistant", "message": {"content": list(blocks)}, **extra})

    def result(call: str, content: object, **extra: object) -> str:
        block = {"type": "tool_result", "tool_use_id": call, "content": content, **extra}
        return json.dumps({"type": "user", "message": {"content": [block]}})

    steps = ClaudeHarness().read_log(
        [
            json.dumps({"type": "system", "subtype": "init", "model": "m-1", "cwd": "/lane"}),
            assistant({"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "One\n\nTwo"}),
            assistant({"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls\npwd"}}),
            assistant({"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "/lane/src/x.py"}}, parent_tool_use_id="t"),
            result("b", [{"type": "text", "text": "code"}]),
            result("a", "boom", is_error=True),
            "not json",
            json.dumps({"type": "rate_limit_event"}),
            assistant({"type": "text", "text": "Done"}),
            json.dumps({"type": "result", "subtype": "success", "num_turns": 3, "result": "Done"}),
        ]
    )
    assert [(s.kind, s.title, s.text, s.output, s.failed) for s in steps] == [
        ("session", "m-1", "", "", False),
        ("text", "", "One\n\nTwo", "", False),
        ("tool", "Bash", "ls\npwd", "boom", True),
        ("tool", "Read (subagent)", "src/x.py", "code", False),
        ("text", "", "Done", "", False),
        ("result", "success · 3 turns", "", "", False),
    ]
