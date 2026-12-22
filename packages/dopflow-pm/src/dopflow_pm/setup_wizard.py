"""Interactive step-by-step setup wizard for `dopflow-pm` and Slack Socket Mode."""

from __future__ import annotations

import json
import os
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
import yaml

from dopflow_pm.config import default_policy_path
from dopflow_pm.memory import PmMemoryStore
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


def write_slack_env_file(path: Path, *, app_token: str, bot_token: str) -> Path:
    """Write Slack tokens to a local `0600` env file outside Git and outside `policy.yaml`."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lines = [
        "# Machine-local Slack Socket Mode tokens for dopflow-pm (chmod 600, never commit)",
        f'SLACK_APP_TOKEN="{app_token}"',
        f'SLACK_BOT_TOKEN="{bot_token}"',
    ]
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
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


def merge_policy_pm(
    existing: dict[str, Any],
    *,
    pm_block: dict[str, Any],
    enable_notifier: bool = True,
) -> dict[str, Any]:
    """Return a copy of `existing` policy data with `pm:` and `notifiers: [..., 'pm']` merged."""
    merged = dict(existing)
    merged.setdefault("version", 1)
    merged.setdefault("accounts", {})
    if enable_notifier:
        raw_notifiers = merged.get("notifiers")
        notifiers = list(raw_notifiers) if isinstance(raw_notifiers, list) else []
        if "pm" not in notifiers:
            notifiers.append("pm")
        merged["notifiers"] = notifiers
    merged["pm"] = pm_block
    return merged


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
        if prefix and not val.startswith(prefix):
            echo_fn(f"  Expected a value starting with '{prefix}' (got '{val}').")
            continue
        return val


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
    """Walk the operator step by step through `dopflow-pm` and Slack Socket Mode setup."""
    root = repo.resolve()
    target_policy = _resolve_target_policy_path(policy_path)
    default_project = root.name or "default"

    echo_fn("=== dopflow-pm Interactive Setup (ADR-0009) ===\n")

    # Step 1: Project & shared local memory
    echo_fn("Step 1/5 — Shared file-backed memory (outside Git feature branches)")
    project = _prompt_non_empty("Project name", default=default_project, prompt_fn=prompt_fn, echo_fn=echo_fn)
    env_state_dir = os.environ.get("DOP_PM_STATE_DIR", "").strip()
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
        stage_raw = str(prompt_fn("Authority stage [1/2/3]", default="1")).strip()
        if stage_raw in {"1", "2", "3"}:
            stage = int(stage_raw)
            break
        echo_fn("  Please enter 1, 2, or 3.")

    while True:
        harness = str(prompt_fn("Default terminal harness [claude/agy]", default="claude")).strip().lower()
        if harness in {"claude", "agy"}:
            break
        echo_fn("  Please enter 'claude' or 'agy'.")

    staleness_min = float(str(prompt_fn("Active run staleness threshold (minutes)", default="30")).strip())
    parked_min = float(str(prompt_fn("Parked run staleness threshold (minutes)", default="120")).strip())
    echo_fn("")

    # Step 3: Slack Socket Mode step-by-step walkthrough
    echo_fn("Step 3/5 — Slack Socket Mode (outbound WebSocket only, no public port)")
    configure_slack = bool(confirm_fn("Configure Slack Socket Mode now?", default=True))
    slack_block: dict[str, Any] = {"enabled": False}
    slack_verified = False
    slack_env_path: Path | None = None

    if configure_slack:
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
        channel_id = _prompt_non_empty(
            "  Slack Channel ID (e.g. C0123456789)",
            prefix="C",
            prompt_fn=prompt_fn,
            echo_fn=echo_fn,
        )
        user_id = _prompt_non_empty(
            "  Allowed Slack Member ID (e.g. U0123456789)",
            prefix="U",
            prompt_fn=prompt_fn,
            echo_fn=echo_fn,
        )

        env_target = state_dir / "slack.env"
        if app_token or bot_token:
            if dry_run:
                echo_fn(f"  Dry run: would write Slack tokens (chmod 600) to {env_target}")
            else:
                slack_env_path = write_slack_env_file(env_target, app_token=app_token, bot_token=bot_token)
                echo_fn(f"  Saved Slack tokens (chmod 600) to {slack_env_path} (never written to policy.yaml).")

        slack_block = {
            "enabled": True,
            "channel": channel_id,
            "app_token_env": "SLACK_APP_TOKEN",
            "bot_token_env": "SLACK_BOT_TOKEN",
            "env_file": str(env_target),
            "allowed_user_ids": [user_id],
            "thread_window": 10,
        }
    echo_fn("")

    # Step 4: Stage 3 bounded dispatch (opt-in)
    dispatch_block: dict[str, Any] = {"enabled": False}
    if stage == 3:
        echo_fn("Step 4/5 — Stage 3 bounded task dispatch (opt-in)")
        enable_dispatch = bool(confirm_fn("Enable bounded task dispatch?", default=False))
        wip_cap = int(str(prompt_fn("WIP cap", default="2")).strip())
        batch_cap = int(str(prompt_fn("Batch cap per dispatch", default="2")).strip())
        budget = int(str(prompt_fn("Dispatch budget per 24h window", default="4")).strip())
        min_headroom = float(str(prompt_fn("Min non-opt_in quota headroom (0.0-1.0)", default="0.15")).strip())
        dispatch_block = {
            "enabled": enable_dispatch,
            "wip_cap": wip_cap,
            "batch_cap": batch_cap,
            "budget_per_window": budget,
            "budget_window_hours": 24,
            "min_quota_headroom": min_headroom,
            "start_wave": False,
            "stop_on_red": True,
        }
        echo_fn("")
    else:
        echo_fn("Step 4/5 — Stage 3 bounded dispatch skipped (stage < 3)\n")

    pm_block: dict[str, Any] = {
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

    # Step 5: Preview & write policy.yaml
    echo_fn(f"Step 5/5 — Update {target_policy}")
    existing: dict[str, Any] = {}
    if target_policy.is_file():
        loaded = yaml.safe_load(target_policy.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing = loaded
    enable_notifier = bool(confirm_fn("Add 'pm' to policy.yaml notifiers?", default=True))
    merged = merge_policy_pm(existing, pm_block=pm_block, enable_notifier=enable_notifier)
    preview = yaml.safe_dump({"notifiers": merged.get("notifiers", []), "pm": pm_block}, sort_keys=False)
    echo_fn("\nPlanned policy.yaml additions:")
    echo_fn(preview)

    wrote_policy = False
    if dry_run:
        echo_fn("Dry run enabled: policy.yaml was not modified.")
    elif confirm_fn(f"Write updated configuration to {target_policy}?", default=True):
        target_policy.parent.mkdir(parents=True, exist_ok=True)
        target_policy.write_text(yaml.safe_dump(merged, sort_keys=False), encoding="utf-8")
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
