"""Secrets in free-text fields never reach Slack, and each field is length-capped."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Self

import pytest
from pm_runs import gate_workflow, make_project, run_task

from dopflow_pm import slack
from dopflow_pm.config import PmConfig, SlackConfig
from dopflow_pm.daemon import PmService
from dopflow_pm.evidence import (
    EvidenceCitation,
    collect_run_evidence,
    format_escalation_briefing,
    format_wave_briefing,
)
from dopflow_pm.redact import FIELD_LIMIT, OUTPUT_LIMIT, redact
from dopflow_pm.slack import SlackSocketClient

# (text carrying a secret, the part that must not survive). Assembled so no scanner trips on them.
_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
_PEM = f"-----BEGIN RSA PRIVATE KEY-----\n{_PEM_BODY}\n-----END RSA PRIVATE KEY-----"
SECRETS = [
    ("token=hunter2value", "hunter2value"),
    ('{"password": "correct horse"}', "correct horse"),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI", "wJalrXUtnFEMI"),
    ("Authorization: Bearer abc.def-ghi", "abc.def-ghi"),
    ("-H 'Authorization: Basic dXNlcjpwYXNz'", "dXNlcjpwYXNz"),
    ('{"Authorization": "opaquecredential"}', "opaquecredential"),
    ("Proxy-Authorization: Digest username=bob, response=deadbeefcafe", "deadbeefcafe"),
    ("Authorization: ApiToken zzzopaquezzz", "zzzopaquezzz"),
    ("sent bearer abcdefghij0123456789", "abcdefghij0123456789"),
    ("git clone https://bob:s3cr3tpw@example.com/x.git", "s3cr3tpw"),
    ("postgres://admin:p@ssw0rd@db:5432/app", "ssw0rd"),
    (f"key id {_AWS_KEY} rejected", _AWS_KEY),
    (f"loaded\n{_PEM}\nfailed", _PEM_BODY),
    (f"cut off -----BEGIN PRIVATE KEY-----\n{_PEM_BODY}", _PEM_BODY),
    (json.dumps({"key": _PEM}), _PEM_BODY),
    # GitHub: fine-grained and classic personal tokens, OAuth, app and refresh tokens
    ("push denied for " + "github_pat_" + "11ABCDEFG0abcdefghij_KLMNOPqrstuv", "KLMNOPqrstuv"),
    ("push denied for " + "ghp_" + "abcdefghij0123456789ABCD", "abcdefghij0123456789"),
    ("oauth " + "gho_" + "abcdefghij0123456789ABCD", "abcdefghij0123456789"),
    ("user " + "ghu_" + "abcdefghij0123456789ABCD", "abcdefghij0123456789"),
    ("server " + "ghs_" + "abcdefghij0123456789ABCD", "abcdefghij0123456789"),
    ("refresh " + "ghr_" + "abcdefghij0123456789ABCD", "abcdefghij0123456789"),
    # an installation token that carries a JWT holds dots and hyphens
    ("server " + "ghs_" + "123456_eyJhbGci.eyJpc3MiOi.c2ln-bmF0dXJl", "c2ln-bmF0dXJl"),
]


@pytest.mark.parametrize(("text", "secret"), SECRETS)
def test_redact_removes_secret(text: str, secret: str) -> None:
    cleaned = redact(text)
    assert secret not in cleaned
    assert "[REDACTED]" in cleaned
    assert redact(cleaned) == cleaned


def test_redact_keeps_ordinary_text() -> None:
    text = "task-0255-redact-every-field failed: see https://example.com/a@b and risk-assessment-of-the-lane"
    assert redact(text) == text


@pytest.mark.parametrize(("text", "secret"), SECRETS)
def test_escalation_briefing_redacts_every_field(text: str, secret: str) -> None:
    for name in ("error", "park_reason", "findings", "node", "task_id", "status"):
        value: Any = [text] if name == "findings" else text
        citation = EvidenceCitation(**{"run_id": "r-1", name: value})
        briefing = format_escalation_briefing(citation)
        assert secret not in briefing, name


@pytest.mark.parametrize(("text", "secret"), SECRETS)
def test_wave_briefing_redacts_every_field(text: str, secret: str) -> None:
    briefing = format_wave_briefing(
        round_id="w-1",
        ok=False,
        landed=False,
        error=text,
        units=[{"unit_id": text, "run_id": text, "status": text, "error": text}],
        next_wave_candidates=[text],
    )
    assert secret not in briefing


def test_briefings_cap_each_field() -> None:
    long = "x" * (FIELD_LIMIT * 4)
    too_long = "x" * (FIELD_LIMIT + 1)
    for name in ("error", "park_reason", "findings"):
        value: Any = [long] if name == "findings" else long
        briefing = format_escalation_briefing(EvidenceCitation(**{"run_id": "r-1", name: value}))
        assert too_long not in briefing, name
    wave = format_wave_briefing(
        round_id="w-1", ok=False, landed=False, error=long, units=[{"unit_id": "T", "error": long}]
    )
    assert too_long not in wave


def test_capping_does_not_split_a_secret_past_the_patterns() -> None:
    text = "x" * (FIELD_LIMIT - 12) + " https://bob:s3cr3tpw@example.com"
    briefing = format_escalation_briefing(EvidenceCitation(run_id="r-1", error=text))
    assert "s3cr" not in briefing


def test_exec_tail_redacts_pem_block_cut_by_the_tail(tmp_path: Path) -> None:
    command = (
        "printf '%s\\n' '-----BEGIN PRIVATE KEY-----'; "
        f"for i in $(seq 40); do echo {_PEM_BODY}; done; "
        "printf '%s\\n' '-----END PRIVATE KEY-----'; echo done; exit 1"
    )
    project = make_project(tmp_path, gate_workflow(command), "T-1")
    outcome = run_task(project, "T-1")
    tail = collect_run_evidence(project.runs_dir, outcome.run_id).exec_tail
    assert tail is not None
    assert _PEM_BODY not in tail
    assert "done" in tail


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_executed_proposal_reply_redacts_and_caps_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: str
) -> None:
    output = "y" * (OUTPUT_LIMIT * 2) + "\n" + "\n".join(text for text, _ in SECRETS[:13]) + "\nlast line"
    service = PmService(PmConfig(stage=2, state_dir=tmp_path / "state"), repo=tmp_path)
    completed = subprocess.CompletedProcess(["dop"], 1, **{"stdout": "", "stderr": "", stream: output})
    monkeypatch.setattr(service.gate, "approve_proposal", lambda *a, **k: completed)
    reply = service.handle_operator_message("Go resume-r-1", channel="slack:C1")
    for _, secret in SECRETS[:13]:
        assert secret not in reply
    assert "last line" in reply
    assert len(reply) < OUTPUT_LIMIT + 200


@pytest.mark.parametrize(("text", "secret"), SECRETS)
def test_every_slack_send_is_redacted(
    monkeypatch: pytest.MonkeyPatch, text: str, secret: str
) -> None:
    posted: list[str] = []
    client = SlackSocketClient(
        SlackConfig(channel="C1"),
        on_message=lambda msg, hist: text,
        post_fn=lambda ch, out, ts: posted.append(out),
    )
    client.send_briefing(text)

    bodies: list[bytes] = []

    class _Response:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"ok": true}'

    def _urlopen(req: Any, timeout: float) -> _Response:
        bodies.append(req.data)
        return _Response()

    monkeypatch.setattr(slack.urllib.request, "urlopen", _urlopen)
    slack.post_slack_message("bot", channel="C1", text=text)

    assert secret not in posted[0]
    assert secret not in json.loads(bodies[0])["text"]
