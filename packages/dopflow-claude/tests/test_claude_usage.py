"""The claude adapter reads an account's rate windows through `claude -p /usage`."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import dopflow.harnesses
from dopflow.protocols import RateWindow
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow_claude import harness as claude_mod
from dopflow_claude import usage as claude_usage
from dopflow_claude.harness import ClaudeHarness
from dopflow_claude.usage import (
    USAGE_CACHE_SECONDS,
    ClaudeUsageReader,
    UsageUnreadable,
    parse_claude_usage,
    usage_text,
)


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


# conftest's autouse fixture replaces read_usage; these tests run the real one
READ_USAGE = ClaudeHarness.read_usage

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 11, 10, 0, tzinfo=BERLIN).timestamp()

# `claude -p "/usage" --output-format stream-json --verbose`, Claude Code 2.1.345, 2026-12-11
USAGE_TEXT = (
    "Current session: 39% used · resets Dec 11, 12:50pm (Europe/Berlin)\n"
    "Current week (all models): 57% used · resets Dec 15, 11pm (Europe/Berlin)\n"
    "Current week (Fable): 0% used · resets Dec 15, 11pm (Europe/Berlin)\n"
)
USAGE_STREAM = "\n".join(
    json.dumps(ev)
    for ev in (
        {"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-opus-5-5"},
        {
            "type": "assistant",
            "session_id": "s-1",
            "message": {
                "id": "m-1",
                "model": "<synthetic>",
                "role": "assistant",
                "content": [{"type": "text", "text": USAGE_TEXT}],
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": USAGE_TEXT,
            "total_cost_usd": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0},
            "session_id": "s-1",
        },
    )
)

EXPECTED = RateWindow(
    five_hour_util=0.39,
    five_hour_resets_at=int(datetime(2026, 12, 11, 12, 50, tzinfo=BERLIN).timestamp()),
    seven_day_util=0.57,
    seven_day_resets_at=int(datetime(2026, 12, 15, 23, 0, tzinfo=BERLIN).timestamp()),
)


class Probe:
    def __init__(self, *answers: tuple[int, str] | BaseException) -> None:
        self.answers = list(answers)
        self.calls = 0

    def __call__(self) -> tuple[int, str]:
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _harness(monkeypatch: pytest.MonkeyPatch, probe: Probe) -> ClaudeHarness:
    monkeypatch.setattr(ClaudeHarness, "read_usage", READ_USAGE)
    h = ClaudeHarness(usage_probe=probe)
    h.usage_reader = ClaudeUsageReader(probe, clock=lambda: NOW)
    return h


def _router(harness: ClaudeHarness) -> PolicyRouter:
    spec = PolicySpec.model_validate(
        {
            "accounts": {"claude-sub": {"harness": "claude", "stop_at": {"five_hour": 0.8, "seven_day": 0.85}}},
            "routes": {"task": ["claude-sub"]},
        }
    )
    return PolicyRouter(spec, clock=lambda: NOW, adapter_of=lambda name: harness)


def test_the_recorded_usage_answer_reads_as_the_5h_and_7d_windows() -> None:
    assert usage_text(USAGE_STREAM) == USAGE_TEXT
    assert parse_claude_usage(usage_text(USAGE_STREAM), now=NOW) == EXPECTED


def test_segments_between_utilization_and_reset_are_skipped() -> None:
    text = (
        "Current session: 39% used · 30m of 5h · resets Dec 11, 12:50pm (Europe/Berlin)\n"
        "Current week (all models): 57% used · day 3 of 7 · resets Dec 15, 11pm (Europe/Berlin)\n"
    )
    assert parse_claude_usage(text, now=NOW) == EXPECTED


def test_a_reset_date_past_new_year_reads_as_next_year() -> None:
    now = datetime(2026, 12, 30, 9, 0, tzinfo=BERLIN).timestamp()
    text = USAGE_TEXT.replace("Dec 15, 11pm", "Jan 2, 9am")
    window = parse_claude_usage(text, now=now)
    assert window is not None
    assert window.seven_day_resets_at == int(datetime(2027, 1, 2, 9, 0, tzinfo=BERLIN).timestamp())


def test_read_usage_returns_the_windows_of_claude_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = Probe((0, USAGE_STREAM))
    assert _harness(monkeypatch, probe).read_usage() == EXPECTED


def test_the_answer_is_cached_per_account_for_the_named_time() -> None:
    assert USAGE_CACHE_SECONDS == 60.0
    probe = Probe((0, USAGE_STREAM))
    now = [NOW]
    reader = ClaudeUsageReader(probe, clock=lambda: now[0])
    assert reader.read("") == EXPECTED
    now[0] += USAGE_CACHE_SECONDS - 1
    assert reader.read("") == EXPECTED
    assert probe.calls == 1
    assert reader.read("other") == EXPECTED  # another account probes on its own
    assert probe.calls == 2
    now[0] += 1
    reader.read("")
    assert probe.calls == 3


def test_the_router_reads_the_probe_until_a_session_reports_a_window(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = Probe((0, USAGE_STREAM))
    router = _router(_harness(monkeypatch, probe))
    assert router.rate_of("claude-sub") == EXPECTED
    status = router.account_statuses()[0]
    assert (status.five_hour_util, status.seven_day_util) == (0.39, 0.57)
    reported = RateWindow(five_hour_util=0.5, seven_day_util=0.6)
    router.report_rate("claude-sub", reported)
    assert router.rate_of("claude-sub") == reported
    assert probe.calls == 1


@pytest.mark.parametrize(
    ("answer", "quoted"),
    [
        ((0, json.dumps({"type": "result", "result": "Usage is not available for API keys"})),
         "Usage is not available for API keys"),
        ((1, "Error: not logged in"), "Error: not logged in"),
        (subprocess.TimeoutExpired(["claude"], 30.0), "timed out after 30 s"),
    ],
    ids=["unrecognised", "non-zero-exit", "timeout"],
)
def test_a_failed_probe_reads_as_unknown_with_one_warning_naming_the_account(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: tuple[int, str] | BaseException,
    quoted: str,
) -> None:
    probe = Probe(answer)
    harness = _harness(monkeypatch, probe)
    with pytest.raises(UsageUnreadable, match=re.escape(quoted)):
        READ_USAGE(ClaudeHarness(usage_probe=probe))
    router = _router(harness)
    with caplog.at_level(logging.WARNING, logger="dopflow.routing"):
        assert router.rate_of("claude-sub") is None
        status = router.account_statuses()[0]
    assert status.five_hour_util is None and not status.blocked
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "claude-sub" in warnings[0] and quoted in warnings[0]


def test_each_account_sharing_a_failed_probe_gets_its_own_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    probe = Probe((1, "Error: not logged in"))
    harness = _harness(monkeypatch, probe)
    account = {"harness": "claude"}
    spec = PolicySpec.model_validate(
        {"accounts": {"claude-a": account, "claude-b": account}, "routes": {"task": ["claude-a", "claude-b"]}}
    )
    router = PolicyRouter(spec, clock=lambda: NOW, adapter_of=lambda name: harness)
    with caplog.at_level(logging.WARNING, logger="dopflow.routing"):
        for _ in range(2):
            assert router.rate_of("claude-a") is None
            assert router.rate_of("claude-b") is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "claude-a" in warnings[0] and "claude-b" in warnings[1]
    assert probe.calls == 1  # the failure is cached like an answer


def test_the_probe_runs_with_the_session_settings_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        cwd = Path(str(kw["cwd"]))
        settings = argv[argv.index("--settings") + 1]
        seen.update(
            argv=argv,
            cwd_files=sorted(p.name for p in cwd.iterdir()),
            settings=json.loads(Path(settings).read_text(encoding="utf-8")),
            env=kw.get("env"),
            stdin=kw.get("stdin"),
        )
        return subprocess.CompletedProcess(argv, 0, USAGE_STREAM, "")

    monkeypatch.setattr(claude_usage.subprocess, "run", run)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/accounts/claude-sub")
    monkeypatch.setattr(ClaudeHarness, "read_usage", READ_USAGE)
    harness = ClaudeHarness(bin="/opt/claude")
    assert harness.read_usage() is not None
    argv = seen["argv"]
    assert isinstance(argv, list)
    assert argv[:3] == ["/opt/claude", "-p", "/usage"]
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert "--strict-mcp-config" in argv and "--model" not in argv
    # the working directory holds only the settings file: no project settings, no hooks
    assert seen["cwd_files"] == ["claude-settings-usage.json"]
    settings = seen["settings"]
    assert isinstance(settings, dict) and "hooks" not in settings
    assert seen["env"] is None  # dop's environment: the account's CLAUDE_CONFIG_DIR
    assert seen["stdin"] == subprocess.DEVNULL


def test_dop_plan_shows_claude_sub_utilization_before_any_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from dopflow import cli

    probe = Probe((0, USAGE_STREAM))
    monkeypatch.setattr(ClaudeHarness, "read_usage", READ_USAGE)
    monkeypatch.setattr(claude_mod, "default_usage_probe", lambda bin, settings: probe)
    monkeypatch.setattr(dopflow.harnesses, "_DECLARED", {})
    pol = tmp_path / "policy.yaml"
    pol.write_text(
        json.dumps(
            {
                "accounts": {
                    "claude-sub": {"harness": "claude", "stop_at": {"five_hour": 0.8, "seven_day": 0.85}}
                },
                "routes": {"task": ["claude-sub"]},
            }
        ),
        encoding="utf-8",
    )
    wf = tmp_path / "wf.yaml"
    wf.write_text(json.dumps(_workflow().model_dump(mode="json")), encoding="utf-8")
    res = CliRunner().invoke(
        cli.app,
        ["plan", str(wf), "--policy", str(pol), "--only", "TASK-7", "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs")],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    row = next(line for line in res.output.splitlines() if "claude-sub" in line and "/" in line)
    assert "39% / 80%" in row and "57% / 85%" in row
