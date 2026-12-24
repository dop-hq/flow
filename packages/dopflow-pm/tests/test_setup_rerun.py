"""A repeated `dop pm setup` keeps the policy, the PM settings and the stored tokens."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from dopflow_pm.config import load_pm_config
from dopflow_pm.setup_wizard import SetupResult, run_setup_wizard

HEAD = """\
# machine policy, edited by hand
version: 1
accounts:   {claude-sub: {harness: claude}}   # flow style stays

# who hears about runs
notifiers:
  - desktop  # keep me first
"""
PM = """\
pm:
  project: flow-pm
  stage: 2
  runs_dir: /srv/runs
  staleness_minutes: 45
  state_max_lines: 300
  runner:
    harness: agy
    timeout_seconds: 900
  slack:
    enabled: true
    channel: C111
    env_file: {env_file}
    allowed_user_ids: [U111, U222]
    thread_window: 25
  dispatch:
    enabled: false
    wip_cap: 7
"""
TAIL = """
# spend beyond the quota
burst:
  enabled: true   # trailing comment
"""


def _run(
    tmp_path: Path, policy: Path, answers: dict[str, str], *, confirm: bool = True, dry_run: bool = False
) -> tuple[SetupResult, list[str]]:
    """Run the wizard, pressing Enter on every prompt that `answers` does not name."""
    repo = tmp_path / "myproj"
    repo.mkdir(exist_ok=True)
    output: list[str] = []

    asked: list[str] = []

    def prompt(label: str, default: str = "", **_kw: Any) -> str:
        asked.append(label)
        assert asked.count(label) < 3, f"asked again and again: {label}"
        return next((value for key, value in answers.items() if key in label), default)

    def confirmed(label: str, default: bool = False) -> bool:
        if label.startswith("Write "):
            assert any(line.startswith("--- ") for line in "\n".join(output).splitlines()), "no diff shown"
            return confirm
        return default

    result = run_setup_wizard(
        repo=repo,
        policy_path=policy,
        dry_run=dry_run,
        prompt_fn=prompt,
        confirm_fn=confirmed,
        echo_fn=output.append,
        verify_app_token_fn=lambda _tok: "wss://fake",
        verify_bot_token_fn=lambda _tok: "bot@acme",
    )
    return result, output


@pytest.fixture(autouse=True)
def _state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOP_PM_STATE_DIR", str(tmp_path / "pm-state"))
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)


def test_second_run_on_a_commented_policy_keeps_policy_settings_and_tokens(tmp_path: Path) -> None:
    env_file = tmp_path / "secrets.env"
    env_file.write_text('# mine\nSLACK_APP_TOKEN="xapp-old"\nSLACK_BOT_TOKEN="xoxb-old"\nOTHER=1\n')
    policy = tmp_path / "policy.yaml"
    original = HEAD + PM.replace("{env_file}", str(env_file)) + TAIL
    policy.write_text(original)
    policy.chmod(0o640)

    # first run: replace only the bot token and add the notifier
    result, _ = _run(tmp_path, policy, {"SLACK_BOT_TOKEN": "xoxb-new"})

    assert env_file.read_text() == '# mine\nSLACK_APP_TOKEN="xapp-old"\nSLACK_BOT_TOKEN="xoxb-new"\nOTHER=1\n'
    first = policy.read_text()
    assert first == original.replace("# keep me first\n", "# keep me first\n  - pm\n")
    assert result.wrote_policy is True
    assert policy.stat().st_mode & 0o777 == 0o640

    # second run: change one PM value
    inode = policy.stat().st_ino
    _run(tmp_path, policy, {"Active run staleness": "60"})

    second = policy.read_text()
    assert policy.stat().st_ino != inode
    assert second.startswith(first.split("pm:\n  project")[0])
    assert second.endswith(TAIL)
    cfg = load_pm_config(policy_path=policy)
    assert cfg.project == "flow-pm"
    assert cfg.stage == 2
    assert cfg.staleness_minutes == 60
    assert cfg.runs_dir == Path("/srv/runs")
    assert cfg.state_max_lines == 300
    assert (cfg.runner.harness, cfg.runner.timeout_seconds) == ("agy", 900)
    assert cfg.slack.channel == "C111"
    assert cfg.slack.allowed_user_ids == ["U111", "U222"]
    assert cfg.slack.thread_window == 25
    assert cfg.slack.env_file == env_file
    assert cfg.dispatch.wip_cap == 7
    assert cfg.slack.app_token() == "xapp-old"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith((".", "policy"))) == ["policy.yaml"]


def test_run_that_changes_nothing_writes_nothing(tmp_path: Path) -> None:
    policy = tmp_path / "policy.yaml"
    original = (HEAD + "  - pm\n" + PM.replace("{env_file}", str(tmp_path / "s.env")) + TAIL)
    policy.write_text(original)

    result, output = _run(tmp_path, policy, {})

    assert policy.read_text() == original
    assert result.wrote_policy is False
    assert any("up to date" in line for line in output)


@pytest.mark.parametrize(("confirm", "dry_run"), [(False, False), (True, True)])
def test_declined_or_dry_run_leaves_the_policy(tmp_path: Path, confirm: bool, dry_run: bool) -> None:
    policy = tmp_path / "policy.yaml"
    original = HEAD + PM.replace("{env_file}", str(tmp_path / "s.env")) + TAIL
    policy.write_text(original)

    result, output = _run(tmp_path, policy, {"Active run": "60"}, confirm=confirm, dry_run=dry_run)

    assert policy.read_text() == original
    assert result.wrote_policy is False
    assert "-  staleness_minutes: 45" in "\n".join(output)


@pytest.mark.parametrize(
    "original",
    [
        "# only core settings\nversion: 1\naccounts: {}\n",
        "version: 1\nnotifiers: [desktop]  # c\naccounts: {}",
        "version: 1\nnotifiers: []\naccounts: {}\n",
        "version: 1\nnotifiers:\naccounts: {}\n",
        "version: 1\r\nnotifiers:\r\n- desktop\r\naccounts: {}\r\n",
        "pm:\n# about burst\n\nburst: {enabled: true}\n",
    ],
)
def test_edit_adds_pm_and_notifier_without_touching_other_lines(tmp_path: Path, original: str) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_bytes(original.encode())
    answers = {"Channel ID": "C1", "Member ID": "U1"}

    _run(tmp_path, policy, answers)

    text = policy.read_bytes().decode()
    saved = yaml.safe_load(text)
    assert "pm" in saved["notifiers"]
    assert saved["pm"]["slack"]["channel"] == "C1"
    for line in original.splitlines():
        if not line.startswith(("notifiers", "pm:")):
            assert line in text.splitlines()
    assert text.count("\r\n") == (text.count("\n") if "\r\n" in original else 0)


def test_policy_that_cannot_be_edited_in_place_is_left_alone(tmp_path: Path) -> None:
    policy = tmp_path / "policy.yaml"
    original = "pm:\n  runner: &r\n    harness: claude\nother: *r\n"
    policy.write_text(original)

    result, output = _run(tmp_path, policy, {"harness": "agy", "Channel ID": "C1", "Member ID": "U1"})

    assert policy.read_text() == original
    assert result.wrote_policy is False
    assert any("by hand" in line for line in output)
