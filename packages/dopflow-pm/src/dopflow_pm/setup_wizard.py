"""Interactive step-by-step setup wizard for `dopflow-pm` and Slack Socket Mode."""

from __future__ import annotations

import difflib
import json
import os
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
import yaml

from dopflow_pm.config import default_policy_path
from dopflow_pm.memory import PmMemoryStore
from dopflow_pm.policy_edit import (
    PolicyEditError,
    edit_policy_text,
    load_policy_text,
    write_atomically,
)
from dopflow_pm.slack import open_socket_url

SLACK_APP_MANIFEST_YAML = """display_information:
  name: dopflow-pm
  description: External PM agent above dopflow waves (ADR-0009)
features:
  bot_user:
    display_name: dopflow-pm
    always_online: true
oauth_config:
  scopes:
    bot:
      - app_mentions:read
      - channels:history
      - groups:history
      - im:history
      - chat:write
settings:
  event_subscriptions:
    bot_events:
      - app_mention
      - message.channels
      - message.groups
      - message.im
  interactivity:
    is_enabled: false
  org_deploy_enabled: false
  socket_mode_enabled: true
  token_rotation_enabled: false
"""


@dataclass(frozen=True)
class SetupResult:
    """Summary of what `run_setup_wizard` configured."""

    policy_path: Path
    state_path: Path
    pm_config: dict[str, Any]
    wrote_policy: bool
    slack_verified: bool
    slack_env_path: Path | None = None


def write_slack_env_file(
    path: Path,
    *,
    app_token: str,
    bot_token: str,
    app_token_env: str = "SLACK_APP_TOKEN",
    bot_token_env: str = "SLACK_BOT_TOKEN",
) -> Path:
    """Write Slack tokens to a local `0600` env file outside Git and outside `policy.yaml`.

    An empty token leaves its stored line as it is, and so does every other line of the file.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
    else:
        lines = ["# Machine-local Slack Socket Mode tokens for dopflow-pm (chmod 600, never commit)"]
    for name, token in ((app_token_env, app_token), (bot_token_env, bot_token)):
        if not token:
            continue
        assignment = re.compile(rf"\s*(export\s+)?{re.escape(name)}\s*=")
        new_line = f'{name}="{token}"'
        if any(assignment.match(line) for line in lines):
            lines = [new_line if assignment.match(line) else line for line in lines]
        else:
            lines.append(new_line)
    write_atomically(path, "\n".join(lines) + "\n", mode=0o600)
    return path


def verify_slack_bot_token(bot_token: str, *, timeout: float = 15.0) -> str:
    """Verify a Slack Bot User OAuth Token (`xoxb-...`) via `auth.test` and return bot info."""
    req = urllib.request.Request(
        "https://slack.com/api/auth.test",
        data=b"",
        headers={
            "Authorization": f"Bearer {bot_token}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(f"Slack auth.test failed: {data}")
    team = str(data.get("team") or "workspace")
    user = str(data.get("user") or "bot")
    return f"{user}@{team}"


def _resolve_target_policy_path(policy: Path | None) -> Path:
    if policy is not None:
        return policy.expanduser().resolve()
    existing = default_policy_path()
    if existing is not None:
        return existing
    return (Path.home() / ".config" / "dop" / "policy.yaml").resolve()


def _prompt_non_empty(
    label: str,
    *,
    default: str = "",
    prefix: str | None = None,
    prompt_fn: Callable[..., str] = typer.prompt,
    echo_fn: Callable[[str], None] = typer.echo,
) -> str:
    while True:
        val = str(prompt_fn(label, default=default)).strip()
        if not val:
            echo_fn("  Please enter a value.")
            continue
        if prefix and val != default and not val.startswith(prefix):
            echo_fn(f"  Expected a value starting with '{prefix}' (got '{val}').")
            continue
        return val


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _number(value: float) -> int | float:
    return int(value) if value == int(value) else value


def run_setup_wizard(
    *,
    repo: Path,
    policy_path: Path | None = None,
    dry_run: bool = False,
    prompt_fn: Callable[..., str] = typer.prompt,
    confirm_fn: Callable[..., bool] = typer.confirm,
    echo_fn: Callable[[str], None] = typer.echo,
    verify_app_token_fn: Callable[[str], str] = open_socket_url,
    verify_bot_token_fn: Callable[[str], str] = verify_slack_bot_token,
) -> SetupResult:
    """Walk the operator step by step through `dopflow-pm` and Slack Socket Mode setup.

    The `pm:` values of an existing policy are the defaults of the prompts, and keys the wizard does
    not ask for stay as they are.

    Raises:
        PolicyEditError: the existing policy file is not a YAML mapping.
    """
    root = repo.resolve()
    target_policy = _resolve_target_policy_path(policy_path)
    old_text = target_policy.read_bytes().decode("utf-8") if target_policy.is_file() else ""
    existing = load_policy_text(old_text)
    old_pm = _mapping(existing.get("pm"))
    old_runner = _mapping(old_pm.get("runner"))
    old_slack = _mapping(old_pm.get("slack"))
    old_dispatch = _mapping(old_pm.get("dispatch"))

    def put(block: dict[str, Any], key: str, value: Any, default: Any) -> None:
        # an existing block gains a key only when the answer differs from what the key means unset
        if not old_pm or block.get(key, default) != value:
            block[key] = value

    def ask(label: str, block: dict[str, Any], key: str, default: Any) -> str:
        current = block.get(key, default)
        if isinstance(current, float):
            current = _number(current)
        return str(prompt_fn(label, default=str(current))).strip()

    default_project = old_pm.get("project") or root.name or "default"

    echo_fn("=== dopflow-pm Interactive Setup (ADR-0009) ===\n")

    # Step 1: Project & shared local memory
    echo_fn("Step 1/5 — Shared file-backed memory (outside Git feature branches)")
    project = _prompt_non_empty("Project name", default=default_project, prompt_fn=prompt_fn, echo_fn=echo_fn)
    env_state_dir = str(old_pm.get("state_dir") or os.environ.get("DOP_PM_STATE_DIR", "")).strip()
    state_dir = (
        Path(env_state_dir).expanduser().resolve()
        if env_state_dir
        else (Path.home() / ".dopflow-pm" / project).resolve()
    )
    if not dry_run:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    memory = PmMemoryStore(state_dir=state_dir, repo=root)
    state_path = memory.state_path if dry_run else memory.ensure_initialized()
    echo_fn(f"  Local memory: {state_path}")
    echo_fn(f"  Episodic log: {memory.log_dir}/YYYY-MM.md")
    if memory.roadmap_path.is_file():
        roadmap = memory.read_roadmap()
        echo_fn(f"  ROADMAP.md:   found (active milestone: {roadmap.active_milestone or 'unset'})")
    else:
        echo_fn(f"  ROADMAP.md:   not found at {memory.roadmap_path} (create it to define milestone & Non-Goals)")
    echo_fn("")

    # Step 2: Authority stage & local terminal harness
    echo_fn("Step 2/5 — Authority stage & local terminal harness")
    echo_fn("  1 = Read, draft, notify (default)")
    echo_fn("  2 = Execute proposed dop commands after explicit operator Go")
    echo_fn("  3 = Opt-in bounded task dispatch (with WIP/budget/quota/stop-on-red gates)")
    while True:
        stage_raw = ask("Authority stage [1/2/3]", old_pm, "stage", 1)
        if stage_raw in {"1", "2", "3"}:
            stage = int(stage_raw)
            break
        echo_fn("  Please enter 1, 2, or 3.")

    while True:
        harness = ask("Default terminal harness [claude/agy]", old_runner, "harness", "claude").lower()
        if harness in {"claude", "agy"}:
            break
        echo_fn("  Please enter 'claude' or 'agy'.")

    staleness_min = _number(
        float(ask("Active run staleness threshold (minutes)", old_pm, "staleness_minutes", 30))
    )
    parked_min = _number(
        float(ask("Parked run staleness threshold (minutes)", old_pm, "parked_staleness_minutes", 120))
    )
    echo_fn("")

    # Step 3: Slack Socket Mode step-by-step walkthrough
    echo_fn("Step 3/5 — Slack Socket Mode (outbound WebSocket only, no public port)")
    slack_default = bool(old_slack.get("enabled", False)) if old_pm else True
    configure_slack = bool(confirm_fn("Configure Slack Socket Mode now?", default=slack_default))
    slack_block: dict[str, Any] = dict(old_slack) if old_slack else {"enabled": False}
    slack_verified = False
    slack_env_path: Path | None = None

    if configure_slack:
        app_token_env = str(old_slack.get("app_token_env") or "SLACK_APP_TOKEN")
        bot_token_env = str(old_slack.get("bot_token_env") or "SLACK_BOT_TOKEN")
        env_target = Path(old_slack.get("env_file") or state_dir / "slack.env").expanduser()
        if env_target.is_file():
            echo_fn(f"  Stored tokens found in {env_target}: leave a token prompt blank to keep it.")

        echo_fn("\n  [Slack 1/4] Create a Slack App via Manifest (recommended):")
        echo_fn("    - Open https://api.slack.com/apps -> Create New App")
        echo_fn("    - Under 'From scratch', choose 'Paste a manifest' -> Continue -> select your workspace.")
        echo_fn("    - Switch to the YAML tab, paste the manifest below, and click Next -> Create:")
        echo_fn("      (Alternatively, choose 'Pick features' to configure scopes/events manually.)\n")
        echo_fn(SLACK_APP_MANIFEST_YAML)
        prompt_fn("  Press Enter once the Slack App is created from the manifest", default="")

        echo_fn("\n  [Slack 2/4] Generate the App-Level Token (Socket Mode is already enabled):")
        echo_fn("    - Open Settings -> Basic Information -> scroll to 'App-Level Tokens' -> Generate Token and Scopes")
        echo_fn("    - Name it e.g. 'dopflow-pm-socket', add scope 'connections:write', and click Generate.")
        app_token = ""
        while True:
            entered = str(
                prompt_fn(
                    "  Paste SLACK_APP_TOKEN (starts with 'xapp-', or leave blank to skip)",
                    default="",
                    hide_input=True,
                )
            ).strip()
            if not entered:
                break
            if not entered.startswith("xapp-"):
                echo_fn("  Expected a token starting with 'xapp-'.")
                continue
            app_token = entered
            break

        app_ok = False
        if app_token:
            try:
                verify_app_token_fn(app_token)
                app_ok = True
                echo_fn("  App-Level Token verified via apps.connections.open.")
            except Exception as exc:  # noqa: BLE001 - report verification errors cleanly
                echo_fn(f"  Warning: App-Level Token check failed: {exc}")

        echo_fn("\n  [Slack 3/4] Install App to Workspace (Settings -> Install App):")
        echo_fn("    - Click 'Install to Workspace' -> Allow")
        bot_token = ""
        while True:
            entered = str(
                prompt_fn(
                    "  Paste SLACK_BOT_TOKEN (starts with 'xoxb-', or leave blank to skip)",
                    default="",
                    hide_input=True,
                )
            ).strip()
            if not entered:
                break
            if not entered.startswith("xoxb-"):
                echo_fn("  Expected a token starting with 'xoxb-'.")
                continue
            bot_token = entered
            break

        bot_ok = False
        if bot_token:
            try:
                identity = verify_bot_token_fn(bot_token)
                bot_ok = True
                echo_fn(f"  Bot Token verified via auth.test ({identity}).")
            except Exception as exc:  # noqa: BLE001 - report verification errors cleanly
                echo_fn(f"  Warning: Bot Token check failed: {exc}")

        slack_verified = app_ok and bot_ok

        echo_fn("\n  [Slack 4/4] Invite bot & collect Channel ID + Member ID:")
        echo_fn("    - In Slack, run '/invite @dopflow-pm' in your target channel.")
        echo_fn("    - Channel ID: right-click channel -> View channel details -> bottom (starts with 'C').")
        echo_fn("    - Member ID:  Profile -> ... -> Copy member ID (starts with 'U').")
        old_users = list(old_slack.get("allowed_user_ids") or [])
        channel_id = _prompt_non_empty(
            "  Slack Channel ID (e.g. C0123456789)",
            default=str(old_slack.get("channel") or ""),
            prefix="C",
            prompt_fn=prompt_fn,
            echo_fn=echo_fn,
        )
        user_id = _prompt_non_empty(
            "  Allowed Slack Member ID (e.g. U0123456789)",
            default=str(old_users[0]) if old_users else "",
            prefix="U",
            prompt_fn=prompt_fn,
            echo_fn=echo_fn,
        )

        if app_token or bot_token:
            if dry_run:
                echo_fn(f"  Dry run: would write Slack tokens (chmod 600) to {env_target}")
            else:
                write_slack_env_file(
                    env_target,
                    app_token=app_token,
                    bot_token=bot_token,
                    app_token_env=app_token_env,
                    bot_token_env=bot_token_env,
                )
                echo_fn(f"  Saved Slack tokens (chmod 600) to {env_target} (never written to policy.yaml).")
        if not dry_run and env_target.is_file():
            slack_env_path = env_target

        if not old_slack.get("channel"):
            slack_block = {
                "app_token_env": app_token_env,
                "bot_token_env": bot_token_env,
                "thread_window": 10,
                **old_slack,
            }
        put(slack_block, "enabled", True, False)
        put(slack_block, "channel", channel_id, "")
        # the answer stands for the first allowed user; further ones stay
        if not old_users or user_id != str(old_users[0]):
            slack_block["allowed_user_ids"] = [user_id, *(u for u in old_users[1:] if u != user_id)]
        if "env_file" not in slack_block and (app_token or bot_token or not old_slack.get("channel")):
            slack_block["env_file"] = str(env_target)
    echo_fn("")

    # Step 4: Stage 3 bounded dispatch (opt-in)
    dispatch_block: dict[str, Any] = dict(old_dispatch) if old_dispatch else {"enabled": False}
    if stage == 3:
        echo_fn("Step 4/5 — Stage 3 bounded task dispatch (opt-in)")
        enable_dispatch = bool(
            confirm_fn("Enable bounded task dispatch?", default=bool(old_dispatch.get("enabled", False)))
        )
        wip_cap = int(ask("WIP cap", old_dispatch, "wip_cap", 2))
        batch_cap = int(ask("Batch cap per dispatch", old_dispatch, "batch_cap", 2))
        budget = int(ask("Dispatch budget per 24h window", old_dispatch, "budget_per_window", 4))
        min_headroom = float(
            ask("Min non-opt_in quota headroom (0.0-1.0)", old_dispatch, "min_quota_headroom", 0.15)
        )
        if "wip_cap" not in old_dispatch:
            dispatch_block = {
                "budget_window_hours": 24,
                "start_wave": False,
                "stop_on_red": True,
                **old_dispatch,
            }
        put(dispatch_block, "enabled", enable_dispatch, False)
        put(dispatch_block, "wip_cap", wip_cap, 2)
        put(dispatch_block, "batch_cap", batch_cap, 2)
        put(dispatch_block, "budget_per_window", budget, 4)
        put(dispatch_block, "min_quota_headroom", min_headroom, 0.15)
        echo_fn("")
    else:
        echo_fn("Step 4/5 — Stage 3 bounded dispatch skipped (stage < 3)\n")

    pm_block: dict[str, Any] = dict(old_pm) or {
        "project": project,
        "stage": stage,
        "staleness_minutes": staleness_min,
        "parked_staleness_minutes": parked_min,
        "heartbeat_interval_seconds": 60,
        "state_max_lines": 120,
        "runner": {"harness": harness, "timeout_seconds": 300},
        "slack": slack_block,
        "dispatch": dispatch_block,
    }
    if old_pm:
        put(pm_block, "project", project, default_project)
        put(pm_block, "stage", stage, 1)
        put(pm_block, "staleness_minutes", staleness_min, 30)
        put(pm_block, "parked_staleness_minutes", parked_min, 120)
        runner_block = dict(old_runner)
        put(runner_block, "harness", harness, "claude")
        for key, block, old in (
            ("runner", runner_block, old_runner),
            ("slack", slack_block, old_slack or {"enabled": False}),
            ("dispatch", dispatch_block, old_dispatch or {"enabled": False}),
        ):
            if block != old:
                pm_block[key] = block

    # Step 5: Preview & write policy.yaml
    echo_fn(f"Step 5/5 — Update {target_policy}")
    old_text = target_policy.read_bytes().decode("utf-8") if target_policy.is_file() else ""
    add_notifier = None
    listed = "pm" in (load_policy_text(old_text).get("notifiers") or [])
    if not listed and confirm_fn("Add 'pm' to policy.yaml notifiers?", default=True):
        add_notifier = "pm"

    wrote_policy = False
    try:
        base = old_text if old_text.strip() else "version: 1\naccounts: {}\n"
        new_text = edit_policy_text(base, pm_block=pm_block, add_notifier=add_notifier)
    except PolicyEditError as exc:
        echo_fn(f"Cannot edit {target_policy} in place: {exc}.")
        echo_fn("Apply these settings by hand:")
        echo_fn(yaml.safe_dump({"pm": pm_block}, sort_keys=False))
    else:
        diff = difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=str(target_policy),
            tofile=f"{target_policy} (new)",
            lineterm="",
        )
        if new_text == old_text:
            echo_fn(f"{target_policy} is up to date.")
        else:
            echo_fn("\nPlanned policy.yaml changes:")
            echo_fn("\n".join(diff))
            if dry_run:
                echo_fn("Dry run enabled: policy.yaml was not modified.")
            elif confirm_fn(f"Write updated configuration to {target_policy}?", default=True):
                target_policy.parent.mkdir(parents=True, exist_ok=True)
                write_atomically(target_policy, new_text)
                wrote_policy = True
                echo_fn(f"Saved {target_policy}.")
            else:
                echo_fn("Skipped writing policy.yaml.")

    echo_fn("\n=== Next steps ===")
    if configure_slack and slack_env_path is not None:
        echo_fn("1. Start the PM daemon (tokens are loaded automatically from slack.env):")
        echo_fn("   dop pm daemon")
        echo_fn(f'2. Verify Slack & terminal continuity: dop pm session --harness {harness} "Summarize state"')
    elif configure_slack:
        echo_fn("1. Export your Slack tokens (never commit them):")
        echo_fn('   export SLACK_APP_TOKEN="xapp-..."')
        echo_fn('   export SLACK_BOT_TOKEN="xoxb-..."')
        echo_fn("2. Start the PM daemon:")
        echo_fn("   dop pm daemon")
        echo_fn(f'3. Verify Slack & terminal continuity: dop pm session --harness {harness} "Summarize state"')
    else:
        echo_fn("1. Start the local PM daemon (notifier listener + heartbeat):")
        echo_fn("   dop pm daemon")
        echo_fn(f'2. Run a terminal PM session: dop pm session --harness {harness} "Summarize state"')

    return SetupResult(
        policy_path=target_policy,
        state_path=state_path,
        pm_config=pm_block,
        wrote_policy=wrote_policy,
        slack_verified=slack_verified,
        slack_env_path=slack_env_path,
    )
