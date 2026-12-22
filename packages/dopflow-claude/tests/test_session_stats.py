"""`read_session_stats` reads what a Claude session log says the session took, for `dop feedback
--from-session`: a `claude -p` stream-json log and an interactive Claude Code transcript."""

from __future__ import annotations

import json
from pathlib import Path

from dopflow_claude.harness import ClaudeHarness, claude_session_stats

FIXTURES = Path(__file__).parent / "fixtures"


def _assistant(msg_id: str, ts: str, tokens: int) -> str:
    usage = {"input_tokens": tokens, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    message = {"id": msg_id, "model": "claude-opus-5-5", "role": "assistant", "content": [], "usage": usage}
    return json.dumps({"type": "assistant", "timestamp": ts, "message": message})


def test_a_stream_json_log_gives_duration_tokens_and_the_measured_cost() -> None:
    stats = claude_session_stats((FIXTURES / "claude_ok.jsonl").read_text().splitlines())
    assert stats is not None
    assert stats.duration_ms == 61042
    assert stats.tokens == 36 + 5920 + 467614 + 33174
    assert stats.cost_usd == 0.4774588
    assert stats.usage is not None
    assert stats.usage.input == 36
    assert stats.usage.output == 5920
    assert stats.usage.cache_read == 467614
    assert stats.usage.cache_write == 33174


def test_a_transcript_gives_tokens_and_duration_and_no_cost() -> None:
    lines = [
        json.dumps({"type": "user", "timestamp": "2026-12-17T10:00:00.000Z", "message": {"role": "user", "content": "x"}}),
        # one message written as two lines, one per content block: its usage counts once
        _assistant("m1", "2026-12-17T10:00:05.000Z", 100),
        _assistant("m1", "2026-12-17T10:00:06.000Z", 100),
        _assistant("m2", "2026-12-17T10:30:00.000Z", 40),
    ]
    stats = ClaudeHarness().read_session_stats(lines)
    assert stats is not None
    assert stats.tokens == 110 + 50
    assert stats.duration_ms == 30 * 60 * 1000
    assert stats.cost_usd is None  # a transcript reports no dollar cost: unknown, not $0
    assert stats.model == "claude-opus-5-5"


def test_lines_of_no_claude_session_give_none() -> None:
    assert claude_session_stats(["plain text", json.dumps({"turn_ms": 3})]) is None
