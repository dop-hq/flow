"""Slack Socket Mode frontend (outbound WebSocket only, no listening port).

Uses Python's standard library (`asyncio`, `ssl`, `urllib.request`) for zero external runtime
dependencies while supporting real Slack Socket Mode (`apps.connections.open`, envelope ACKs,
`events_api`, `disconnect` reconnect, and `chat.postMessage`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import ssl
import struct
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from dopflow_pm.config import SlackConfig
from dopflow_pm.redact import redact


@dataclass(frozen=True)
class SlackMessage:
    """One inbound operator message received over Slack Socket Mode."""

    channel: str
    user: str
    text: str
    ts: str
    thread_ts: str | None = None
    bot_user_id: str | None = None


def _bot_user_id(payload: dict[str, Any]) -> str | None:
    """Return the bot's own member ID from an Events API payload's `authorizations`."""
    authorizations = payload.get("authorizations")
    for item in authorizations if isinstance(authorizations, list) else []:
        if isinstance(item, dict) and item.get("is_bot") and isinstance(item.get("user_id"), str):
            return str(item["user_id"])
    return None


class SocketTransport(Protocol):
    """Minimal async text WebSocket transport (injectable for offline tests)."""

    async def recv_text(self) -> str | None: ...
    async def send_text(self, payload: str) -> None: ...
    async def close(self) -> None: ...


def open_socket_url(app_token: str, *, timeout: float = 15.0) -> str:
    """Request an outbound `wss://` Socket Mode URL from Slack's `apps.connections.open`."""
    req = urllib.request.Request(
        "https://slack.com/api/apps.connections.open",
        data=b"",
        headers={
            "Authorization": f"Bearer {app_token}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or not data.get("ok") or not isinstance(data.get("url"), str):
        raise RuntimeError(f"Slack apps.connections.open failed: {data}")
    return str(data["url"])


def post_slack_message(
    bot_token: str,
    *,
    channel: str,
    text: str,
    thread_ts: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Post a message to Slack via `chat.postMessage`, with secrets in `text` redacted."""
    body: dict[str, Any] = {"channel": channel, "text": redact(text)}
    if thread_ts:
        body["thread_ts"] = thread_ts
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {bot_token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(f"Slack chat.postMessage failed: {data}")
    return data


class StdlibWebSocketTransport:
    """Minimal RFC 6455 outbound TLS WebSocket client over Python's `asyncio` streams."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    @classmethod
    async def connect(cls, wss_url: str) -> StdlibWebSocketTransport:
        parsed = urlparse(wss_url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        ssl_ctx = ssl.create_default_context() if parsed.scheme == "wss" else None
        reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        writer.write(handshake.encode("ascii"))
        await writer.drain()

        status_line = await reader.readline()
        if b"101" not in status_line:
            writer.close()
            raise RuntimeError(f"WebSocket handshake failed: {status_line!r}")
        while True:
            header_line = await reader.readline()
            if header_line in (b"\r\n", b"\n", b""):
                break
        return cls(reader, writer)

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._writer.write(bytes(header) + masked)
        await self._writer.drain()

    async def send_text(self, payload: str) -> None:
        await self._send_frame(0x1, payload.encode("utf-8"))

    async def recv_text(self) -> str | None:
        while True:
            try:
                head = await self._reader.readexactly(2)
            except asyncio.IncompleteReadError:
                return None
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            mask_key = await self._reader.readexactly(4) if masked else b""
            data = await self._reader.readexactly(length)
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping -> pong
                await self._send_frame(0xA, data)
                continue
            if opcode == 0x1:  # text
                return data.decode("utf-8", errors="replace")

    async def close(self) -> None:
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except OSError:
            pass


class SlackSocketClient:
    """Stateless Slack Socket Mode frontend sharing memory with local terminal harnesses."""

    def __init__(
        self,
        config: SlackConfig,
        *,
        on_message: Callable[[SlackMessage, list[str]], str | None],
        post_fn: Callable[[str, str, str | None], Any] | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.config = config
        self._on_message = on_message
        self._post_fn = post_fn
        self._state_dir = state_dir
        self._threads: dict[str, deque[str]] = {}

    def _send_reply(self, channel: str, text: str, thread_ts: str | None) -> None:
        """Send one message to Slack; every outbound text passes here and is redacted."""
        text = redact(text)
        if self._post_fn is not None:
            self._post_fn(channel, text, thread_ts)
            return
        bot_token = self.config.bot_token(state_dir=self._state_dir)
        if bot_token:
            post_slack_message(bot_token, channel=channel, text=text, thread_ts=thread_ts)

    def send_briefing(self, text: str, *, channel: str | None = None) -> None:
        """Send an outbound briefing (escalation, wave, heartbeat, dispatch) to Slack."""
        target = channel or self.config.channel
        if not target:
            return
        self._send_reply(target, text, None)

    def _record_thread(self, thread_key: str, entry: str) -> list[str]:
        window = self._threads.setdefault(thread_key, deque(maxlen=self.config.thread_window))
        history = list(window)
        window.append(entry)
        return history

    async def handle_envelope(self, raw_text: str, transport: SocketTransport) -> bool:
        """Process one Socket Mode envelope; returns `False` on `disconnect`."""
        try:
            envelope = json.loads(raw_text)
        except json.JSONDecodeError:
            return True
        if not isinstance(envelope, dict):
            return True

        envelope_id = envelope.get("envelope_id")
        if isinstance(envelope_id, str) and envelope_id:
            await transport.send_text(json.dumps({"envelope_id": envelope_id}))

        msg_type = envelope.get("type")
        if msg_type == "disconnect":
            return False
        if msg_type != "events_api":
            return True

        payload = envelope.get("payload")
        event = payload.get("event") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or not isinstance(event, dict):
            return True
        if event.get("bot_id") or event.get("subtype"):
            return True

        ev_type = event.get("type")
        if ev_type not in {"message", "app_mention"}:
            return True

        allowed = self.config.resolved_allowed_user_ids()
        user = str(event.get("user") or "")
        if not allowed or user not in allowed:
            return True

        channel = str(event.get("channel") or "")
        if self.config.channel and channel != self.config.channel and not channel.startswith("D"):
            return True

        text = str(event.get("text") or "").strip()
        ts = str(event.get("ts") or "")
        thread_ts = str(event.get("thread_ts") or ts) if ts else None
        if not text:
            return True

        thread_key = thread_ts or channel
        history = self._record_thread(thread_key, f"operator({user}): {text}")
        msg = SlackMessage(
            channel=channel,
            user=user,
            text=text,
            ts=ts,
            thread_ts=thread_ts,
            bot_user_id=_bot_user_id(payload),
        )
        reply = self._on_message(msg, history)
        if reply:
            self._record_thread(thread_key, f"pm: {reply}")
            self._send_reply(channel, reply, thread_ts)
        return True

    async def run_session(self, transport: SocketTransport) -> None:
        """Read envelopes from `transport` until EOF or `disconnect`."""
        try:
            while True:
                raw = await transport.recv_text()
                if raw is None:
                    break
                keep_going = await self.handle_envelope(raw, transport)
                if not keep_going:
                    break
        finally:
            await transport.close()

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Maintain an outbound-only Slack Socket Mode connection with reconnect."""
        if not self.config.resolved_allowed_user_ids():
            raise ValueError(
                "pm.slack.allowed_user_ids must be non-empty before starting Slack Socket Mode"
            )
        app_token = self.config.app_token(state_dir=self._state_dir)
        if not app_token:
            raise RuntimeError(
                f"Missing Slack app token in env var {self.config.app_token_env} or slack.env"
            )
        while stop_event is None or not stop_event.is_set():
            wss_url = await asyncio.to_thread(open_socket_url, app_token)
            transport = await StdlibWebSocketTransport.connect(wss_url)
            await self.run_session(transport)
            if stop_event is not None and stop_event.is_set():
                break
            await asyncio.sleep(2.0)
