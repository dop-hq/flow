"""Which failed claude sessions count as an account limit."""

import json

import pytest

from dopflow_claude.harness import summarize_claude_stream

LIMIT_MESSAGES = [
    "You've hit your session limit · resets 3:45pm",
    "You've hit your weekly limit · resets Mon 12:00am",
    "You've hit your Opus limit · resets 3:45pm",
    "You've hit your Sonnet limit · resets 3:45pm",
    "You've hit your usage limit · resets 3am",
    "You’ve hit your session limit · resets 3:45pm",
    "You've hit your monthly spend limit · raise it at https://claude.ai/settings/usage?from=cc_cli_limit_message",
    "You've hit your individual spend limit · ask your admin for a higher limit",
    "You've hit your org's monthly spend limit · visit https://claude.ai/admin-settings/usage to raise it",
    "You've hit your team's shared budget · ask your admin to raise it at https://claude.ai/admin-settings/usage",
    ("You've hit your channel's monthly spend limit · an org owner or channel manager can raise it"
     " in the channel's Claude settings"),
    "You've hit your individual usage limit · your session limit resets 3:45pm",
    "Credit balance is too low",
    "Credit balance too low · Add funds: https://platform.claude.com/settings/billing",
    "Usage credits ran out before the response was finished.",
    "Out of usage credits · waiting for auto-reload",
    "spend limit reached · resets Dec 1",
    "spend limit reached (daily; resets 2026-08-09 00:00 UTC)",
    ("This request exceeds your group's budget. Ask your organization's admins to raise it,"
     " or try again after it resets on November 1 at 00:00 UTC."),
    "API Error: This request exceeds your group's budget. Ask your organization's admins to raise it.",
]

OTHER_MESSAGES = [
    "Context limit reached · /compact or /clear to continue",
    "Context limit reached · /clear to continue",
    "Prompt is too long",
    "Input is too long for requested model.",
    "API Error: Server is temporarily limiting requests (not your usage limit)",
    ("API Error: Request rejected (429) · this may be a temporary capacity issue."
     " If it persists, check https://status.claude.com."),
    "API Error: Repeated 529 Overloaded errors. The API is at capacity — this is usually temporary.",
    "Opus is experiencing high load, please use /model to switch to Sonnet",
    "API Error: Usage credits required for 1M context · run /usage-credits to turn them on",
    "spend limit unavailable",
    "Could not update your spend limit: server said no",
]


def _failed(message: str) -> list[str]:
    """A `claude -p` session that ends on an error message of Claude Code's own."""
    return [
        json.dumps(
            {
                "type": "assistant",
                "message": {"model": "<synthetic>", "content": [{"type": "text", "text": message}]},
                "error": "rate_limit",
            }
        ),
        json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": message}),
    ]


@pytest.mark.parametrize("message", LIMIT_MESSAGES)
def test_documented_limit_message_is_a_limit(message: str) -> None:
    assert summarize_claude_stream(_failed(message), returncode=1).end_kind == "limit"
    assert summarize_claude_stream([], returncode=1, stderr=f"warn\n{message}\n").end_kind == "limit"


@pytest.mark.parametrize("message", OTHER_MESSAGES)
def test_context_and_server_messages_are_no_limit(message: str) -> None:
    assert summarize_claude_stream(_failed(message), returncode=1).end_kind == "error"


ANSWER = (
    "I handle HTTP 429, the quota and the rate limit of the API.\n"
    "The CLI prints: You've hit your session limit · resets 3pm"
)


def _answer(*, is_error: bool) -> list[str]:
    return [
        json.dumps(
            {"type": "assistant", "message": {"model": "m", "content": [{"type": "text", "text": ANSWER}]}}
        ),
        json.dumps({"type": "result", "is_error": is_error, "result": ANSWER}),
    ]


@pytest.mark.parametrize(("returncode", "is_error", "kind"), [
    (1, False, "error"),
    (1, True, "error"),
    (-15, False, "cancelled"),
    (130, True, "cancelled"),
])
def test_answer_text_is_no_limit_signal(returncode: int, is_error: bool, kind: str) -> None:
    res = summarize_claude_stream(_answer(is_error=is_error), returncode=returncode)
    assert res.end_kind == kind


def _rate(rate_type: str, status: str, **extra: object) -> str:
    info = {"status": status, "rateLimitType": rate_type, "resetsAt": 1800000000, **extra}
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": info})


@pytest.mark.parametrize("rate_type", ["seven_day_opus", "seven_day_sonnet", "overage", "new_window"])
def test_reset_of_an_unknown_window_type_is_taken_over(rate_type: str) -> None:
    res = summarize_claude_stream([_rate(rate_type, "rejected")], returncode=1)
    assert res.end_kind == "limit"
    assert res.rate is not None
    assert (res.rate.five_hour_resets_at, res.rate.seven_day_resets_at) == (None, 1800000000)


def test_rejected_unknown_window_wins_over_the_unified_windows_resets() -> None:
    windows = {
        "five_hour": {"utilization": 0.2, "resetsAt": 1700000000},
        "seven_day": {"utilization": 0.3, "resetsAt": 1700500000},
    }
    res = summarize_claude_stream([_rate("seven_day_opus", "rejected", unifiedWindows=windows)])
    assert res.rate is not None
    assert (res.rate.five_hour_resets_at, res.rate.seven_day_resets_at) == (None, 1800000000)
    assert (res.rate.five_hour_util, res.rate.seven_day_util) == (0.2, 0.3)


def test_allowed_unknown_window_keeps_the_known_resets() -> None:
    windows = {"seven_day": {"utilization": 0.3, "resetsAt": 1700500000}}
    res = summarize_claude_stream([_rate("overage", "allowed", unifiedWindows=windows)])
    assert res.rate is not None and res.rate.seven_day_resets_at == 1700500000
