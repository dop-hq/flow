"""The daemon answers a failing message and goes on, ends loudly when a task dies, delivers
spooled events once, handles a mention once and keeps its event loop free."""

from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pm_runs import gate_workflow, make_project, run_task

from dopflow.plugin import UnitEnded
from dopflow_pm import evidence, slack
from dopflow_pm.config import PmConfig, SlackConfig
from dopflow_pm.daemon import DaemonError, PmDaemon, PmService
from dopflow_pm.evidence import ProposedAction
from dopflow_pm.notifier import PmNotifier
from dopflow_pm.slack import SlackSocketClient

_BOT = "UBOT"


class Transport:
    def __init__(self, frames: list[str]) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []

    async def recv_text(self) -> str | None:
        await asyncio.sleep(0)
        return self.frames.pop(0) if self.frames else None

    async def send_text(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        return None


def _frame(text: str, ts: str, *, kind: str = "message", thread_ts: str | None = None) -> str:
    event = {"type": kind, "channel": "C1", "user": "U1", "text": text, "ts": ts}
    if thread_ts:
        event["thread_ts"] = thread_ts
    return json.dumps(
        {
            "envelope_id": f"env-{kind}-{ts}",
            "type": "events_api",
            "payload": {"authorizations": [{"user_id": _BOT, "is_bot": True}], "event": event},
        }
    )


def _service(
    tmp_path: Path, *, harness: Callable[[str, str], str] | None = None, stage: int = 2, **config: Any
) -> PmService:
    cfg = PmConfig(stage=stage, state_dir=tmp_path / "state", **config)
    return PmService(cfg, repo=tmp_path, harness_runner=harness or (lambda _h, _p: "answered"))


def _client(service: PmService) -> tuple[SlackSocketClient, list[str]]:
    posted: list[str] = []
    client = SlackSocketClient(
        SlackConfig(channel="C1", allowed_user_ids=["U1"]),
        on_message=service.handle_slack_message,
        post_fn=lambda _channel, text, _thread: posted.append(text),
    )
    return client, posted


# ------------------------------------------------------------------ errors in one message


@pytest.mark.parametrize(
    ("stage", "text", "answer"),
    [
        (2, "Go resume-typo", "No pending proposal `resume-typo`"),
        (1, "Go resume-x", "Stage 1"),
    ],
)
def test_a_go_that_cannot_run_is_answered(tmp_path: Path, stage: int, text: str, answer: str) -> None:
    service = _service(tmp_path, stage=stage)
    service.gate.record_proposals([ProposedAction(proposal_id="resume-x", label="R", argv=["dop", "resume", "x"])])
    client, posted = _client(service)

    asyncio.run(client.run_session(Transport([_frame(text, "1.0"), _frame("and now?", "2.0", thread_ts="1.0")])))

    assert answer in posted[0]
    assert posted[1] == "answered"


def test_a_failing_harness_session_is_answered_and_the_next_message_too(tmp_path: Path) -> None:
    def harness(_harness: str, prompt: str) -> str:
        if "break" in prompt.rsplit("=== CURRENT TRIGGER ===", 1)[1]:
            raise subprocess.TimeoutExpired(["claude"], 300)
        return "answered"

    client, posted = _client(_service(tmp_path, harness=harness))

    asyncio.run(client.run_session(Transport([_frame("break", "1.0"), _frame("hello", "2.0", thread_ts="1.0")])))

    assert "timed out" in posted[0]
    assert posted[1] == "answered"


def test_a_harness_that_exits_non_zero_is_reported_as_failed(tmp_path: Path) -> None:
    cfg = PmConfig(state_dir=tmp_path / "state", runner={"command": ["false"]})
    client, posted = _client(PmService(cfg, repo=tmp_path))

    asyncio.run(client.run_session(Transport([_frame("hello", "1.0")])))

    assert "exit" in posted[0] and "Could not handle" in posted[0]


def test_a_failing_post_does_not_end_the_session(tmp_path: Path) -> None:
    posted: list[str] = []

    def post(_channel: str, text: str, _thread: str | None) -> None:
        if not posted:
            posted.append("failed")
            raise OSError("network down")
        posted.append(text)

    client = SlackSocketClient(
        SlackConfig(channel="C1", allowed_user_ids=["U1"]),
        on_message=_service(tmp_path).handle_slack_message,
        post_fn=post,
    )

    asyncio.run(client.run_session(Transport([_frame("one", "1.0"), _frame("two", "2.0")])))

    assert posted == ["failed", "answered"]


def test_the_slack_client_reconnects_after_a_network_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-t")
    attempts: list[int] = []

    async def scenario() -> None:
        stop = asyncio.Event()

        def open_url(_token: str) -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError("network unreachable")
            loop.call_soon_threadsafe(stop.set)
            raise OSError("still down")

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(slack, "open_socket_url", open_url)
        monkeypatch.setattr(slack, "RECONNECT_SECONDS", 0.01)
        client, _ = _client(_service(tmp_path))
        await asyncio.wait_for(client.run_forever(stop), timeout=60)

    asyncio.run(scenario())

    assert len(attempts) == 2


def test_a_rejected_token_ends_the_slack_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-t")

    def open_url(_token: str) -> str:
        raise slack.SlackAuthError("Slack apps.connections.open failed: invalid_auth")

    monkeypatch.setattr(slack, "open_socket_url", open_url)
    client, _ = _client(_service(tmp_path))

    with pytest.raises(slack.SlackAuthError):
        asyncio.run(asyncio.wait_for(client.run_forever(), timeout=60))


# ------------------------------------------------------------------ the daemon


@pytest.fixture
def sock_dir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="pm-") as directory:
        yield Path(directory)


def _slack_config() -> dict[str, Any]:
    return {"enabled": True, "channel": "C1", "allowed_user_ids": ["U1"]}


@pytest.fixture
def slack_posts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Slack enabled with tokens; every `chat.postMessage` lands in the returned list."""
    posted: list[str] = []
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-t")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-t")

    async def connected(_self: SlackSocketClient, stop: asyncio.Event) -> None:
        await stop.wait()

    monkeypatch.setattr(SlackSocketClient, "run_forever", connected)
    monkeypatch.setattr(slack, "post_slack_message", lambda _token, **kw: posted.append(kw["text"]))
    return posted


async def _until(condition: Callable[[], bool], timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met"
        await asyncio.sleep(0.02)


def _failed(run_id: str) -> UnitEnded:
    return UnitEnded(unit_id="T-1", run_id=run_id, status="failed", error="pytest exited 1")


def test_events_spooled_while_the_daemon_was_down_reach_slack_once(
    tmp_path: Path, sock_dir: Path, slack_posts: list[str]
) -> None:
    project = make_project(tmp_path, gate_workflow("exit 3"), "T-1")
    cfg = PmConfig(
        state_dir=tmp_path / "state",
        socket_path=sock_dir / "pm.sock",
        slack=_slack_config(),
        heartbeat_interval_seconds=0.05,
    )
    inbox = cfg.resolved_inbox_path(project.repo)
    notifier = PmNotifier(socket_path=cfg.socket_path, inbox_path=inbox)
    run_task(project, "T-1", notifiers=[notifier])
    notifier.notify(_failed("while-down"))
    assert notifier.flush()
    assert inbox.is_file()

    async def scenario() -> None:
        stop = asyncio.Event()
        daemon = asyncio.create_task(PmDaemon(PmService(cfg, repo=project.repo)).run(stop))
        await _until(lambda: any("while-down" in m for m in slack_posts))
        notifier.notify(_failed("while-up"))  # over the socket
        await asyncio.to_thread(notifier.flush)
        await _until(lambda: any("while-up" in m for m in slack_posts))
        with inbox.open("a", encoding="utf-8") as fh:  # the notifier's fallback while the daemon runs
            envelope = {"trigger": "run_failed", "event": _failed("spooled-later").model_dump(mode="json")}
            fh.write(json.dumps(envelope) + "\n")
        await _until(lambda: any("spooled-later" in m for m in slack_posts))
        with inbox.open("a", encoding="utf-8") as fh:  # one more drain of the inbox, to see no repeat
            envelope = {"trigger": "run_failed", "event": _failed("last").model_dump(mode="json")}
            fh.write(json.dumps(envelope) + "\n")
        await _until(lambda: any("run_id=`last`" in m for m in slack_posts))
        stop.set()
        await daemon

    asyncio.run(scenario())

    for run_id in ("while-down", "while-up", "spooled-later"):
        assert len([m for m in slack_posts if run_id in m]) == 1


def test_an_event_slack_refused_is_posted_again_once(
    tmp_path: Path, slack_posts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def post(_token: str, **kw: Any) -> None:
        calls.append(kw["text"])
        if len(calls) == 1:
            raise RuntimeError("Slack chat.postMessage failed")
        slack_posts.append(kw["text"])

    monkeypatch.setattr(slack, "post_slack_message", post)
    service = _service(tmp_path, slack=_slack_config())
    client = SlackSocketClient(service.config.slack, on_message=service.handle_slack_message)
    service.use_slack(client)
    daemon = PmDaemon(service)
    notifier = PmNotifier(socket_path=tmp_path / "none.sock", inbox_path=daemon.inbox_path)
    notifier.notify(_failed("r-1"))
    notifier.notify(_failed("r-2"))
    assert notifier.flush()

    daemon.drain_inbox()
    daemon.drain_inbox()
    daemon.drain_inbox()

    assert [m.count("run_id=`r-1`") for m in slack_posts] == [1, 0]
    assert len(slack_posts) == 2


def test_an_unreadable_envelope_is_set_aside(tmp_path: Path) -> None:
    sent: list[str] = []
    service = _service(tmp_path)
    service._notify_fn = sent.append
    daemon = PmDaemon(service)
    daemon.inbox_path.parent.mkdir(parents=True)
    good = {"trigger": "run_failed", "event": _failed("r-ok").model_dump(mode="json")}
    daemon.inbox_path.write_text(
        '{"trigger": "run_failed", "event": {"unit_id": 1}}\nnot json\n' + json.dumps(good) + "\n",
        encoding="utf-8",
    )

    daemon.drain_inbox()

    assert len(sent) == 1 and "r-ok" in sent[0]
    rejected = daemon.inbox_path.with_name("inbox.rejected.jsonl").read_text(encoding="utf-8")
    assert len(rejected.splitlines()) == 2


def test_a_failing_heartbeat_is_reported_and_keeps_beating(
    tmp_path: Path, sock_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    beats: list[int] = []

    def status() -> dict[str, Any]:
        beats.append(1)
        raise FileNotFoundError("dop")

    sent: list[str] = []
    cfg = PmConfig(state_dir=tmp_path / "state", socket_path=sock_dir / "pm.sock", heartbeat_interval_seconds=0.02)
    service = PmService(cfg, repo=tmp_path, notify_fn=sent.append, status_fn=status)

    async def scenario() -> None:
        stop = asyncio.Event()
        daemon = asyncio.create_task(PmDaemon(service).run(stop))
        await _until(lambda: len(beats) >= 3)
        assert not daemon.done()
        stop.set()
        await daemon

    asyncio.run(scenario())

    assert "heartbeat" in capsys.readouterr().err
    assert len([m for m in sent if "heartbeat" in m]) == 1


@pytest.mark.parametrize("raises", [True, False])
def test_a_dead_task_ends_the_daemon_loudly(
    tmp_path: Path, sock_dir: Path, monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    async def dies(_self: SlackSocketClient, _stop: asyncio.Event) -> None:
        if raises:
            raise RuntimeError("socket mode broke")

    monkeypatch.setattr(SlackSocketClient, "run_forever", dies)
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-t")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-t")
    cfg = PmConfig(state_dir=tmp_path / "state", socket_path=sock_dir / "pm.sock", slack=_slack_config())
    daemon = PmDaemon(PmService(cfg, repo=tmp_path, status_fn=dict))

    with pytest.raises(DaemonError, match="slack"):
        asyncio.run(asyncio.wait_for(daemon.run(), timeout=60))
    assert not cfg.resolved_socket_path(tmp_path).exists()


@pytest.mark.parametrize("missing", ["SLACK_APP_TOKEN", "SLACK_BOT_TOKEN"])
def test_a_missing_slack_token_stops_the_daemon_before_it_listens(
    tmp_path: Path, sock_dir: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-t")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-t")
    monkeypatch.delenv(missing)
    cfg = PmConfig(state_dir=tmp_path / "state", socket_path=sock_dir / "pm.sock", slack=_slack_config())

    with pytest.raises(DaemonError, match=missing):
        asyncio.run(PmDaemon(PmService(cfg, repo=tmp_path)).run())


# ------------------------------------------------------------------ once, and off the event loop


def test_a_mention_that_slack_sends_twice_is_handled_once(tmp_path: Path) -> None:
    sessions: list[str] = []

    def harness(_harness: str, prompt: str) -> str:
        sessions.append(prompt)
        return "answered"

    client, posted = _client(_service(tmp_path, harness=harness))
    text = f"<@{_BOT}> plan the next wave"

    asyncio.run(
        client.run_session(
            Transport([_frame(text, "1.0", kind="app_mention"), _frame(text, "1.0"), _frame(text, "1.0")])
        )
    )

    assert len(sessions) == 1 and posted == ["answered"]


async def _ticks_during(coroutine: Any, ticked: threading.Event) -> int:
    """Run `coroutine` and count the turns of the event loop beside it; `ticked` is set at ten."""
    ticks = 0
    task = asyncio.create_task(coroutine)
    while not task.done():
        ticks += 1
        if ticks >= 10:
            ticked.set()
        await asyncio.sleep(0.02)
    await task
    return ticks


def test_the_event_loop_runs_during_a_harness_session(tmp_path: Path) -> None:
    ticked = threading.Event()

    def harness(_harness: str, _prompt: str) -> str:
        assert ticked.wait(timeout=60)  # ends only while the event loop runs beside it
        return "answered"

    client, posted = _client(_service(tmp_path, harness=harness))

    ticks = asyncio.run(_ticks_during(client.run_session(Transport([_frame("hi", "1.0")])), ticked))

    assert ticks >= 10 and posted == ["answered"]


def test_the_event_loop_runs_during_a_go_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticked = threading.Event()

    def run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert ticked.wait(timeout=60)  # ends only while the event loop runs beside it
        return subprocess.CompletedProcess(argv, 0, stdout="done", stderr="")

    monkeypatch.setattr(evidence.subprocess, "run", run)
    service = _service(tmp_path)
    service.gate.record_proposals([ProposedAction(proposal_id="close-x", label="C", argv=["dop", "close", "x"])])
    client, posted = _client(service)

    ticks = asyncio.run(_ticks_during(client.run_session(Transport([_frame("Go close-x", "1.0")])), ticked))

    assert ticks >= 10 and posted[0].startswith("Executed")


def test_the_socket_is_read_while_a_session_runs(tmp_path: Path) -> None:
    release = threading.Event()
    posted: list[str] = []

    def harness(_harness: str, prompt: str) -> str:
        if "slow one" in prompt.rsplit("=== CURRENT TRIGGER ===", 1)[1]:
            assert release.wait(timeout=60)
            return "slow"
        return "quick"

    def post(_channel: str, text: str, _thread: str | None) -> None:
        posted.append(text)
        release.set()  # the slow session ends once another message was answered

    client = SlackSocketClient(
        SlackConfig(channel="C1", allowed_user_ids=["U1"]),
        on_message=_service(tmp_path, harness=harness).handle_slack_message,
        post_fn=post,
    )

    asyncio.run(client.run_session(Transport([_frame("slow one", "1.0"), _frame("quick one", "2.0")])))

    assert posted == ["quick", "slow"]
