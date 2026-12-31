"""A resumed agy attempt holds its own figures: agy reports the conversation's totals.

The `agy_resumed_<n>.jsonl` fixtures hold the usage events recorded from one conversation over
three attempts.
"""

from __future__ import annotations

import json
from pathlib import Path

from dopflow.plugin import SessionResult, TokenUsage
from dopflow_agy.harness import agy_session_stats, summarize_agy_stream

FIXTURES = Path(__file__).parent / "fixtures"


def _lines(attempt: int) -> list[str]:
    return (FIXTURES / f"agy_resumed_{attempt}.jsonl").read_text(encoding="utf-8").splitlines()


def _totals(line: str) -> TokenUsage:
    u = json.loads(line)["result"]["usage"]
    return TokenUsage(
        input=u["input_tokens"], output=u["output_tokens"], thinking=u["thinking_tokens"],
        cache_read=u["cache_read_tokens"],
    )


def _add(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    return TokenUsage(**{k: getattr(a, k) + getattr(b, k) for k in TokenUsage.model_fields})


def _attempts() -> list[SessionResult]:
    results: list[SessionResult] = []
    tokens = cached = 0
    usage: TokenUsage | None = None
    for n in (1, 2, 3):
        res = summarize_agy_stream(
            _lines(n), prior_tokens=tokens, prior_cached_tokens=cached, prior_usage=usage
        )
        assert res.usage is not None
        tokens += res.tokens
        cached += res.cached_tokens
        usage = res.usage if usage is None else _add(usage, res.usage)
        results.append(res)
    return results


def test_three_attempts_add_up_to_the_conversation_total() -> None:
    first, second, third = _attempts()
    total = _totals(_lines(3)[-1])
    assert first.usage is not None and second.usage is not None and third.usage is not None
    assert _add(_add(first.usage, second.usage), third.usage) == total
    assert first.tokens + second.tokens + third.tokens == total.input + total.cache_read + total.output
    assert first.cached_tokens + second.cached_tokens + third.cached_tokens == total.cache_read
    # attempt 2 books what its own steps used
    assert second.usage == TokenUsage(input=21661, output=1909, thinking=732, cache_read=680688)


def test_the_first_attempt_books_the_figures_agy_reports() -> None:
    res = summarize_agy_stream(_lines(1))
    total = _totals(_lines(1)[-1])
    assert res.usage == total
    assert res.tokens == total.input + total.cache_read + total.output
    assert res.cached_tokens == total.cache_read


def test_an_attempt_without_a_result_books_the_sum_of_its_steps() -> None:
    cut = _lines(2)[:-1]
    prior = _totals(_lines(1)[-1])
    fresh = summarize_agy_stream(cut, returncode=1)
    resumed = summarize_agy_stream(
        cut, returncode=1, prior_tokens=10**7, prior_cached_tokens=10**7, prior_usage=prior
    )
    assert fresh.usage == TokenUsage(input=21661, output=1909, thinking=732, cache_read=680688)
    assert (resumed.usage, resumed.tokens, resumed.cached_tokens) == (fresh.usage, fresh.tokens, 680688)


def test_priors_beyond_the_conversation_total_leave_the_steps() -> None:
    """A journal can hold totals counted more than once; the attempt still books what its steps used."""
    res = summarize_agy_stream(_lines(2), prior_tokens=10**8, prior_cached_tokens=10**8)
    assert res.usage is not None
    assert (res.tokens, res.cached_tokens) == (21661 + 1909 + 680688, 680688)


def test_a_split_that_misses_journaled_tokens_leaves_the_steps() -> None:
    """A journal can hold an attempt with tokens and no usage split."""
    prior = _totals(_lines(1)[-1])
    res = summarize_agy_stream(
        _lines(3), prior_tokens=2961515, prior_cached_tokens=2760581, prior_usage=prior
    )
    assert res.usage == TokenUsage(input=156376, output=15503, thinking=2483, cache_read=2551752)


def test_the_stats_of_a_resumed_attempts_log_hold_its_own_figures() -> None:
    stats = agy_session_stats(_lines(2))
    assert stats is not None and stats.tokens == 21661 + 1909 + 680688
    first = agy_session_stats(_lines(1))
    assert first is not None and first.usage == _totals(_lines(1)[-1])
