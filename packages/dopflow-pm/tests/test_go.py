"""Only a message that is exactly `Go <proposal_id>` approves a proposal."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from dopflow_pm import evidence
from dopflow_pm.config import PmConfig, SlackConfig
from dopflow_pm.daemon import PmService
from dopflow_pm.evidence import ApprovalRequiredError, ProposedAction, parse_go
from dopflow_pm.slack import SlackSocketClient

_BOT = "UBOT"


@pytest.mark.parametrize(
    "reply",
    [
        "Go resume-x",
        "go resume-x",
        "  GO resume-x \n",
        "Go resume-x.",
        "Go resume-x!",
        f"<@{_BOT}> Go resume-x",
        f"<@{_BOT}|dopflow-pm> go resume-x.",
    ],
)
def test_exact_go_names_the_proposal(reply: str) -> None:
    assert parse_go(reply, bot_user_id=_BOT) == "resume-x"


@pytest.mark.parametrize(
    "reply",
    [
        "please do not go resume-x yet",
        "Should I go close-x?",
        "wait, never go close-x",
        "Go close-x?",
        "> Go close-x",
        "&gt; Go close-x",
        '"Go close-x"',
        "`Go close-x`",
        "Go close-x now",
        "Go close-x, then stop",
        "Go close-x\nGo resume-x",
        "Go",
        "gone close-x",
        "<@UOTHER> Go close-x",
        f"<@{_BOT}> <@{_BOT}> Go close-x",
        "",
    ],
)
def test_other_replies_name_no_proposal(reply: str) -> None:
    assert parse_go(reply, bot_user_id=_BOT) is None


def test_mention_is_not_accepted_without_a_known_bot() -> None:
    assert parse_go(f"<@{_BOT}> Go resume-x") is None


def _service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[PmService, list[list[str]]]:
    executed: list[list[str]] = []

    def _run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        executed.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="done", stderr="")

    monkeypatch.setattr(evidence.subprocess, "run", _run)
    service = PmService(
        PmConfig(stage=2, state_dir=tmp_path / "state"),
        repo=tmp_path,
        harness_runner=lambda harness, prompt: "answered",
    )
    service.gate.record_proposals(
        [
            ProposedAction(proposal_id="resume-x", label="Resume", argv=["dop", "resume", "x"]),
            ProposedAction(proposal_id="close-x", label="Close", argv=["dop", "close", "x"]),
        ]
    )
    return service, executed


@pytest.mark.parametrize(
    "reply",
    [
        "please do not go resume-x yet",
        "Should I go close-x?",
        "wait, never go close-x",
        "Go close-x?",
        "> Go close-x",
    ],
)
def test_stage2_executes_nothing_without_an_exact_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    service, executed = _service(tmp_path, monkeypatch)
    assert service.handle_operator_message(reply, channel="slack:C1") == "answered"
    assert executed == []
    assert {p.proposal_id for p in service.gate.list_proposals()} == {"resume-x", "close-x"}


def test_gate_refuses_a_go_for_another_proposal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, executed = _service(tmp_path, monkeypatch)
    with pytest.raises(ApprovalRequiredError):
        service.gate.approve_proposal("close-x", operator_reply="Go resume-x", stage=2)
    assert executed == []


def test_slack_mention_of_the_bot_approves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, executed = _service(tmp_path, monkeypatch)
    client = SlackSocketClient(
        SlackConfig(channel="C1", allowed_user_ids=["U1"]),
        on_message=service.handle_slack_message,
        post_fn=lambda channel, text, thread_ts: None,
    )

    class _Transport:
        async def send_text(self, payload: str) -> None:
            return None

        async def recv_text(self) -> str | None:
            return None

        async def close(self) -> None:
            return None

    envelope = {
        "envelope_id": "env-1",
        "type": "events_api",
        "payload": {
            "authorizations": [{"user_id": _BOT, "is_bot": True}],
            "event": {"type": "app_mention", "channel": "C1", "user": "U1", "text": f"<@{_BOT}> Go resume-x", "ts": "1.0"},
        },
    }
    asyncio.run(client.handle_envelope(json.dumps(envelope), _Transport()))
    assert executed == [[sys.executable, "-P", "-m", "dopflow", "resume", "x"]]
