"""`dop run`, `dop resume` and `dop plan` take `--stop-at <account>=<thresholds>`: it replaces the
account's `stop_at` thresholds for one run, over its time-limited overrides, for the windows it names."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_route_override import _board, _files, _plan, _policy
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.protocols import RateWindow
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, RouteOverride, StopAtOverride

NOW = 1_700_000_000.0


def _override(*stop_at: str, spec: PolicySpec | None = None) -> RouteOverride:
    return RouteOverride.parse(spec or _policy(), stop_at=list(stop_at))


def _router(override: RouteOverride | None, spec: PolicySpec | None = None) -> PolicyRouter:
    return PolicyRouter(spec or _policy(), clock=lambda: NOW, adapter_of=lambda harness: None, route_override=override)


@pytest.mark.parametrize(
    ("value", "five_hour", "seven_day"),
    [
        ("acct-a=100", 1.0, 1.0),
        ("acct-a=100%", 1.0, 1.0),
        ("acct-a=0.9", 0.9, 0.9),
        ("acct-a=5h:100%,7d:97", 1.0, 0.97),
        ("acct-a=7d:99", None, 0.99),
        ("acct-a=five_hour:80", 0.8, None),
        (" acct-a = 5H : 100 % ", 1.0, None),
    ],
)
def test_stop_at_values_parse_into_the_windows_they_name(value: str, five_hour: float | None, seven_day: float | None) -> None:
    assert _override(value).stop_at == {"acct-a": StopAtOverride(five_hour=five_hour, seven_day=seven_day)}


@pytest.mark.parametrize(
    ("value", "needle"),
    [
        ("acct-a", "is not <account>=<percent>"),
        ("acct-a=", "is not <account>=<percent>"),
        ("nope=100", "unknown account 'nope' (accounts: acct-a, acct-b, acct-c)"),
        ("acct-a=1d:100", "unknown window '1d' (windows: 5h, 7d)"),
        ("acct-a=5h:100,5h:90", "sets the window five_hour twice"),
        ("acct-a=100,7d:90", "sets the window seven_day twice"),
        ("acct-a=101", "threshold must be <= 100%"),
        ("acct-a=0", "threshold must be > 0"),
        ("acct-a=lots", "acct-a=lots"),
    ],
)
def test_a_stop_at_value_the_policy_does_not_allow_is_refused(value: str, needle: str) -> None:
    with pytest.raises(ValueError, match="--stop-at") as exc:
        _override(value)
    assert needle in str(exc.value)


def test_an_account_given_twice_is_refused() -> None:
    with pytest.raises(ValueError, match="the account 'acct-a' is given twice"):
        _override("acct-a=100", "acct-a=7d:90")


def test_the_override_replaces_the_named_windows_and_beats_time_limited_entries() -> None:
    spec = PolicySpec.model_validate(
        {
            "accounts": {
                "acct-a": {
                    "harness": "claude",
                    "stop_at": {
                        "five_hour": 0.8,
                        "seven_day": 0.85,
                        "overrides": [{"five_hour": 0.9, "seven_day": 0.95, "until": "2999-01-01"}],
                    },
                },
                "acct-b": {"harness": "claude", "stop_at": {"five_hour": 0.8, "seven_day": 0.85}},
            }
        }
    )
    router = _router(_override("acct-a=5h:100", spec=spec), spec)
    assert router.spec.accounts["acct-a"].stop_at.at(NOW) == (1.0, 0.95)
    assert router.spec.accounts["acct-b"].stop_at.at(NOW) == (0.8, 0.85)
    # the policy itself is untouched
    assert spec.accounts["acct-a"].stop_at.at(NOW) == (0.9, 0.95)


def test_star_sets_every_account_and_an_accounts_own_entry_wins_window_by_window() -> None:
    router = _router(_override("*=5h:99,7d:98", "acct-b=7d:100"))
    assert router.spec.accounts["acct-a"].stop_at.at(NOW) == (0.99, 0.98)
    assert router.spec.accounts["acct-b"].stop_at.at(NOW) == (0.99, 1.0)


def test_an_account_past_its_policy_threshold_is_picked_under_a_higher_stop_at() -> None:
    spec = PolicySpec.model_validate({"accounts": {"acct-a": {"harness": "claude", "stop_at": {"five_hour": 0.9}}}})
    window = RateWindow(five_hour_util=0.95, five_hour_resets_at=int(NOW) + 3600)
    plain = _router(None, spec)
    plain.report_rate("acct-a", window)
    assert plain.account_statuses()[0].blocked
    raised = _router(_override("acct-a=5h:100", spec=spec), spec)
    raised.report_rate("acct-a", window)
    status = raised.account_statuses()[0]
    assert not status.blocked and status.stop_five_hour == 1.0


def test_describe_names_the_stop_at_entries() -> None:
    assert _override("acct-a=5h:100,7d:97.5").describe() == "--stop-at acct-a=5h:100%,7d:97.5%"


def test_dop_plan_shows_the_thresholds_of_the_override(tmp_path: Path) -> None:
    res = _plan(tmp_path, "--stop-at", "acct-a=5h:100,7d:99")
    assert res.exit_code == 0, res.output
    assert "Route override for this run: --stop-at acct-a=5h:100%,7d:99%" in " ".join(res.output.split())
    row = next(line for line in res.output.splitlines() if line.startswith("│ acct-a"))
    assert "/ 100%" in row and "/ 99%" in row


def test_a_bad_stop_at_stops_the_command(tmp_path: Path) -> None:
    res = _plan(tmp_path, "--stop-at", "nope=100")
    assert res.exit_code == 1
    assert "unknown account 'nope'" in " ".join(res.output.split())


def test_run_and_resume_pass_stop_at_to_a_detached_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf, pol = _files(tmp_path)
    _board(tmp_path / "tasks.yaml", "T-1")
    argvs: list[list[str]] = []

    class FakeProc:
        pid = 1

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], **_: Any) -> FakeProc:
        argvs.append(argv)
        return FakeProc()

    monkeypatch.setattr("dopflow.cli.subprocess.Popen", popen)
    for command in ("run", "resume"):
        res = CliRunner().invoke(
            app,
            [command, str(wf), "--detach", "--policy", str(pol), "--stop-at", "acct-a=100",
             "--stop-at", "*=7d:99", "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path),
             "--runs-dir", str(tmp_path / "runs")],
        )
        assert res.exit_code == 0, res.output
        argv = argvs[-1]
        assert [argv[i + 1] for i, a in enumerate(argv) if a == "--stop-at"] == ["acct-a=100", "*=7d:99"]

    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr("dopflow.cli._schedule", lambda **kw: scheduled.append(kw))
    res = CliRunner().invoke(
        app,
        ["resume", str(wf), "--policy", str(pol), "--stop-at", "acct-a=100",
         "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")],
    )
    assert res.exit_code == 0, res.output
    assert scheduled[0]["stop_at"] == ["acct-a=100"]


def test_run_started_journals_the_stop_at_override() -> None:
    dumped = json.loads(_override("acct-a=5h:100").model_dump_json())
    assert dumped["stop_at"] == {"acct-a": {"five_hour": 1.0, "seven_day": None}}
    assert RouteOverride.model_validate({"prefer": None, "routes": {}, "allow_harnesses": []}).stop_at == {}
