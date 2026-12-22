"""Tests for the required Slack allowlist in dopflow-pm."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from dopflow_pm.config import PmConfig, SlackConfig
from dopflow_pm.daemon import PmDaemon, PmService
from dopflow_pm.slack import SlackSocketClient


class _FakeTransport:
    def __init__(self, incoming: list[str]) -> None:
        self._incoming = list(incoming)
        self.sent: list[str] = []
        self.closed = False

    async def recv_text(self) -> str | None:
        if not self._incoming:
            return None
        return self._incoming.pop(0)

    async def send_text(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True


def _envelope(channel: str, user: str, text: str = "status", *, ev_type: str = "message") -> str:
    return json.dumps(
        {
            "envelope_id": "env-1",
            "type": "events_api",
            "payload": {
                "event": {
                    "type": ev_type,
                    "user": user,
                    "channel": channel,
                    "text": text,
                    "ts": "1700000001.000100",
                }
            },
        }
    )


@pytest.mark.parametrize("allowed_user_ids", [[], ["", "   "]])
def test_daemon_refuses_to_start_slack_without_allowed_user_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allowed_user_ids: list[str],
) -> None:
    started_slack = False

    async def _fake_run_forever(self: SlackSocketClient, stop_event: asyncio.Event | None = None) -> None:
        nonlocal started_slack
        started_slack = True

    monkeypatch.setattr(SlackSocketClient, "run_forever", _fake_run_forever)

    cfg = PmConfig(
        project="demo",
        state_dir=tmp_path / "state",
        socket_path=tmp_path / "daemon.sock",
        slack=SlackConfig(enabled=True, channel="C123", allowed_user_ids=allowed_user_ids),
    )
    service = PmService(cfg, repo=tmp_path)
    daemon = PmDaemon(service)

    with pytest.raises(ValueError, match="pm\\.slack\\.allowed_user_ids"):
        asyncio.run(daemon.run())

    assert not started_slack
    assert not daemon.socket_path.exists()


def test_slack_client_run_forever_refuses_empty_allowlist() -> None:
    client = SlackSocketClient(
        SlackConfig(enabled=True, channel="C123", allowed_user_ids=[]),
        on_message=lambda msg, hist: "reply",
    )
    with pytest.raises(ValueError, match="pm\\.slack\\.allowed_user_ids"):
        asyncio.run(client.run_forever())


@pytest.mark.parametrize(
    ("channel", "ev_type"),
    [
        ("C123", "message"),
        ("C123", "app_mention"),
        ("D999", "message"),
    ],
)
def test_unlisted_user_is_ignored_in_channel_and_dm(channel: str, ev_type: str) -> None:
    handled: list[str] = []
    posted: list[tuple[str, str, str | None]] = []
    client = SlackSocketClient(
        SlackConfig(enabled=True, channel="C123", allowed_user_ids=["U_ALLOWED"]),
        on_message=lambda msg, hist: (handled.append(msg.user) or "reply"),
        post_fn=lambda ch, text, ts: posted.append((ch, text, ts)),
    )

    transport = _FakeTransport([_envelope(channel, "U_STRANGER", ev_type=ev_type)])
    asyncio.run(client.run_session(transport))

    assert handled == []
    assert posted == []


@pytest.mark.parametrize("channel", ["C123", "D999"])
def test_allowed_user_is_accepted_in_channel_and_dm(channel: str) -> None:
    handled: list[tuple[str, str]] = []
    posted: list[tuple[str, str, str | None]] = []
    client = SlackSocketClient(
        SlackConfig(enabled=True, channel="C123", allowed_user_ids=["U_ALLOWED"]),
        on_message=lambda msg, hist: (handled.append((msg.channel, msg.user)) or "ok"),
        post_fn=lambda ch, text, ts: posted.append((ch, text, ts)),
    )

    transport = _FakeTransport([_envelope(channel, "U_ALLOWED")])
    asyncio.run(client.run_session(transport))

    assert handled == [(channel, "U_ALLOWED")]
    assert posted == [(channel, "ok", "1700000001.000100")]


def test_empty_allowlist_ignores_all_messages() -> None:
    handled: list[str] = []
    client = SlackSocketClient(
        SlackConfig(enabled=True, channel="C123", allowed_user_ids=[]),
        on_message=lambda msg, hist: (handled.append(msg.user) or "reply"),
        post_fn=lambda ch, text, ts: None,
    )

    transport = _FakeTransport([_envelope("C123", "U_ANY"), _envelope("D999", "U_ANY")])
    asyncio.run(client.run_session(transport))

    assert handled == []
