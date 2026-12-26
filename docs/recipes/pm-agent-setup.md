# PM agent setup and Slack configuration

`dopflow-pm` is an opt-in companion package that runs an external PM agent above `dopflow` waves ([ADR-0009](../adr/0009-pm-agent.md)).
It installs the `pm` notifier plugin (`dopflow.notifiers`), the `dop pm` CLI subcommand (`dop.commands`), a deterministic stalled-run heartbeat, a local file-backed memory store, and an outbound-only Slack Socket Mode frontend.

```mermaid
flowchart LR
    ENG["dopflow engine"] -->|"NotifierEvent"| NOTIF["pm notifier"]
    NOTIF -->|"daemon.sock / inbox.jsonl"| DMN["dop pm daemon"]
    HB["Heartbeat loop"] -->|"dop status --json"| DMN
    SLK["Slack (Socket Mode wss://)"] <-->|"outbound only"| DMN
    TRM["Terminal (claude / agy)"] <-->|"dop pm session"| MEM["~/.dopflow-pm/<project>/PM_STATE.md + log/"]
    DMN <--> MEM
    DMN -->|"reads"| REPO["docs/product/ROADMAP.md + DECISIONS.md"]
```

The notifier forwards run failures, parked runs, exhausted loops, and wave completions on a background thread so no `dopflow` run blocks or fails if the daemon is offline.
Slack Socket Mode opens an outbound TLS WebSocket (`wss://`) to Slack without exposing any local port.
Both Slack and local terminal sessions (`claude`, `agy`) read and update the same local `PM_STATE.md` and append-only `log/YYYY-MM.md` outside Git feature branches.

## Installation

Install `dopflow` with the `pm` extra alongside your preferred adapters:

```bash
uv tool install "dopflow[claude,agy,backlog-md,git-worktree,pm] @ git+https://github.com/dop-hq/flow"
```

Inside a clone of the repository, `uv sync` installs `dopflow-pm` in editable mode from `packages/dopflow-pm`.
Verify that the CLI plugin and notifier entry point are active:

```bash
dop pm --help
```

## Quick interactive setup

Run the guided wizard to walk step by step through memory initialization, authority stage, Slack Socket Mode app setup, optional live token verification, and `policy.yaml` updates:

```bash
dop pm setup
```

Pass `--dry-run` to preview the planned `policy.yaml` changes as a diff without modifying any file.
The wizard creates the state directory with mode `700`, writes `slack.env` with mode `0600` (through a unique temporary file replaced atomically with `os.replace`), and never writes raw Slack tokens into `policy.yaml`.

### Running the wizard again

A further run changes only what you answer differently, so it serves to replace a single value such as the bot token.

- The values of the `pm:` block are the defaults of the prompts, and keys the wizard does not ask for, such as `runs_dir`, `state_max_lines` or `slack.thread_window`, stay.
- A token prompt left blank keeps the stored token; other lines of the env file named by `slack.env_file` stay too.
- The Member ID prompt stands for the first entry of `slack.allowed_user_ids`; further entries stay.
- Declining Slack setup keeps the `slack:` block, and a stage below `3` keeps the `dispatch:` block.
- In `policy.yaml` the wizard edits the `pm:` block and, when you confirm it, adds `pm` to `notifiers:`; everything else stays byte for byte, comments included.
- A `pm:` block whose values do not change keeps its text; a changed one is written anew, without the comments inside it.
- The wizard shows the change as a diff, asks before writing, and replaces the file atomically.
- When the layout does not allow such an edit, for example a YAML alias into the `pm:` block, the wizard leaves the file as it is and prints the block to apply by hand.

## Initialize shared memory

Create the local working memory directory (`~/.dopflow-pm/<project>/PM_STATE.md` and `log/`) outside your Git worktrees:

```bash
dop pm init
```

Check the resolved memory paths, authority stage, active milestone, and pending proposals at any time:

```bash
dop pm status
```

Keep durable product truth in the repository itself:

- `docs/product/ROADMAP.md` defines the `Active Milestone` and explicit `Non-Goals` ([ROADMAP.md](../product/ROADMAP.md)).
- `docs/product/DECISIONS.md` records approved product decisions (`Date | Decision | Reason`) written only after explicit operator `Go` ([DECISIONS.md](../product/DECISIONS.md)).

## Configure `policy.yaml`

`dopflow-pm` reads its machine-local settings from the `pm:` block of `~/.config/dop/policy.yaml` (or `$DOP_POLICY`, falling back to `~/.config/dopflow/policy.yaml`).
`dopflow` core ignores the `pm:` block and loads `pm` only when you add it to `notifiers:` ([Policy](../reference/policy.md#notifiers)).

```yaml
notifiers: [pm]

pm:
  project: dopflow
  stage: 1
  staleness_minutes: 30
  parked_staleness_minutes: 120
  heartbeat_interval_seconds: 60
  state_max_lines: 120
  runner:
    harness: claude
    timeout_seconds: 300
  slack:
    enabled: true
    channel: C0123456789
    app_token_env: SLACK_APP_TOKEN
    bot_token_env: SLACK_BOT_TOKEN
    allowed_user_ids: [U0123456789]
    thread_window: 10
  dispatch:
    enabled: false
    wip_cap: 2
    batch_cap: 2
    budget_per_window: 4
    budget_window_hours: 24
    min_quota_headroom: 0.15
    start_wave: false
    stop_on_red: true
```

### Configuration reference

- `project`: project directory name under `~/.dopflow-pm/<project>` (default: repository directory name).
- `state_dir`: override for the local working memory directory (default `~/.dopflow-pm/<project>`; env override `DOP_PM_STATE_DIR`).
- `socket_path`: Unix domain socket path for notifier delivery (default `$XDG_RUNTIME_DIR/dopflow-pm/<short-hash>.sock`, falling back to `~/.dopflow-pm/run/<short-hash>.sock` when `XDG_RUNTIME_DIR` is unset; env override `DOP_PM_SOCKET`).
- `manual_path`: path to the PM operating manual (default `docs/recipes/pm-agent-manual.md`).
- `runs_dir`: path to the project runs directory (default `paths.runs` of the policy, `{repo}/.dopflow/runs`).
- `stage`: authority stage `1` (read, draft, notify), `2` (`Go`-confirmed commands), or `3` (opt-in bounded dispatch) (default `1`).
- `staleness_minutes`: minutes without a journal event before a running run triggers a stall alarm (default `30`).
  A run that waits for an account reset is measured from that reset.
- `parked_staleness_minutes`: minutes a run stays parked, counted from its last journal event, before it triggers a stall alarm (default `120`).
- `heartbeat_interval_seconds`: interval between heartbeat checks in the daemon, which also delivers spooled events then (default `60`).
- `state_max_lines`: line-count threshold on `PM_STATE.md` that flags a distillation pass (default `120`).
- `runner.harness`: local terminal harness used for short-lived PM sessions, `claude` or `agy` (default `claude`).
- `runner.command`: optional custom argv overriding the default harness invocation (default none).
- `runner.timeout_seconds`: timeout for one PM harness session (default `300`).
- `slack.enabled`: enable outbound Slack Socket Mode in `dop pm daemon` (default `false`).
- `slack.channel`: Slack channel ID for outbound briefings and channel triggers (default empty).
  Direct messages (`D...` channels) from users in `slack.allowed_user_ids` are also accepted even when `slack.channel` names another channel; messages in other non-DM channels are ignored.
- `slack.app_token_env`: environment variable holding the `xapp-...` App-Level Token (default `SLACK_APP_TOKEN`).
- `slack.bot_token_env`: environment variable holding the `xoxb-...` Bot User OAuth Token (default `SLACK_BOT_TOKEN`).
- `slack.env_file`: optional `0600` local env file (default `~/.dopflow-pm/<project>/slack.env`) read when the token env vars are unset.
- `slack.allowed_user_ids`: required list of Slack member IDs allowed to message the PM agent, in `slack.channel` and in direct messages (default `[]`).
  When `slack.enabled` is `true` and `slack.allowed_user_ids` is empty, `dop pm daemon` refuses to start Slack and names `pm.slack.allowed_user_ids`.
  Messages from users outside this list are ignored in both the channel and direct messages.
- `slack.thread_window`: number of recent messages kept in the sliding window per Slack thread (default `10`).

### Socket directory checks

Before using the socket, both `dop pm daemon` and the `pm` notifier inspect the socket's parent directory with `lstat` and refuse it unless it is a real directory owned by the current user with no permissions for group or others (for example mode `700`).
They refuse a directory that cannot be inspected, is a symlink, is not a directory, belongs to another user, or has any group or other permission bit set (`st_mode & 0o077`).
`dop pm daemon` creates the parent directory with mode `700` when missing, then runs the check; if the check fails, it raises `SocketDirError` with the reason and does not start listening.
The `pm` notifier runs the check before connecting; if the check fails, it prints the reason once on stderr and spools events to `inbox.jsonl` instead.

## Step-by-step Slack Socket Mode setup

Slack Socket Mode requires no public URL, no reverse proxy, and no open inbound firewall port.
Follow these steps once per Slack workspace:

### 1. Create a Slack app from a manifest (recommended)

1. Open the Slack API dashboard at `https://api.slack.com/apps` and click **Create New App**.
2. Under **From scratch**, select **Paste a manifest** and click **Continue** (or select **Pick features** if you prefer to configure scopes and events manually).
3. Choose your workspace, switch to the **YAML** tab, paste the manifest below, and click **Next -> Create**:

```yaml
display_information:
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
```

This manifest enables Socket Mode, grants the required Bot Token Scopes (`app_mentions:read`, `channels:history`, `groups:history`, `im:history`, `chat:write`), and subscribes to `app_mention`, `message.channels`, `message.groups`, and `message.im` in one step.

### 2. Generate the App-Level Token

1. In the left sidebar, open **Settings -> Basic Information** and scroll to **App-Level Tokens**.
2. Click **Generate Token and Scopes**, name it (for example `dopflow-pm-socket`), add the `connections:write` scope, and click **Generate**.
3. Copy the generated token starting with `xapp-` and store it safely for `SLACK_APP_TOKEN`.

### 3. Install the app and copy the Bot Token

1. Open **Settings -> Install App** and click **Install to Workspace**.
2. Review the requested permissions and click **Allow**.
3. Copy the **Bot User OAuth Token** starting with `xoxb-` for `SLACK_BOT_TOKEN`.

### 4. Invite the bot and collect Channel and User IDs

1. In Slack, open your target channel (for example `#dopflow-pm`) and invite the bot with `/invite @dopflow-pm`.
2. Copy the **Channel ID**: right-click the channel name, choose **View channel details**, and copy the ID at the bottom (starts with `C`, such as `C0123456789`).
3. Copy your **Member ID** for `pm.slack.allowed_user_ids` (required before `dop pm daemon` starts Slack): click your profile picture, open **Profile**, click the three-dot menu, and choose **Copy member ID** (starts with `U`, such as `U0123456789`).

### 5. Start the daemon

`dop pm setup` prompts directly for `SLACK_APP_TOKEN` and `SLACK_BOT_TOKEN`, verifies both tokens live, and saves them with `0600` permissions in `~/.dopflow-pm/<project>/slack.env` (never in `policy.yaml` or Git).
If you configured manually instead of running `dop pm setup`, export the tokens in the shell or systemd unit before starting the daemon:

```bash
export SLACK_APP_TOKEN="xapp-1-..."
export SLACK_BOT_TOKEN="xoxb-..."
dop pm daemon
```

### 6. Verify Slack and terminal continuity

1. Send a message in your Slack channel (or DM) such as `@dopflow-pm Summarize current state`.
2. Confirm that the bot replies in a thread and updates `~/.dopflow-pm/<project>/PM_STATE.md`.
3. From your workstation terminal, run a session on `claude` or `agy` and confirm it sees the exact same context:

```bash
dop pm session --harness claude "Continue from my Slack message"
dop pm session --harness agy "Check open questions in PM_STATE"
```

## Daily commands

- `dop pm setup`: runs the interactive step-by-step setup wizard (supports `--dry-run` and `--policy <path>`).
- `dop pm daemon`: runs the local Unix socket listener, the periodic heartbeat, and Slack Socket Mode when enabled, until it is interrupted or one of these tasks ends ([When something fails](#when-something-fails)).
- `dop pm heartbeat`: runs a single heartbeat check and prints what has not been told yet ([Parked and stalled runs](#parked-and-stalled-runs)).
- `dop pm brief <run-id>`: builds a Class A escalation briefing citing `run_id`, node, exit code, park reason and declared findings, and records the `Go`-gated commands that can work on the run now.
- `dop pm approve <proposal-id>`: executes a previously proposed command from the terminal with explicit operator `Go` (requires `pm.stage: 2` or higher).
- `dop pm prompt "<message>"`: prints the exact session prompt (operating manual + `PM_STATE.md` + trigger) for manual inspection or piping into a harness.
- `dop pm session --harness claude|agy "<message>"`: runs one short-lived session against the shared memory.

See [PM agent operating manual](pm-agent-manual.md) for the full operating loop (Branches A–E), Class A evidence rules, and close-out guidelines.

## Parked and stalled runs

The heartbeat reads which runs a live process holds and the journal of every run in the runs directory.

- A run without `run_completed` that no live process runs or waits for is parked, for example by an `exec` module's `park_on_exit`, an account limit or `dop stop --now`.
  The next check sends its escalation briefing.
- A run that is still parked after `parked_staleness_minutes` raises one `Stall alert (parked_stalled)`, and so does a run whose task parked (`task.park`).
  A run that is already that old when first seen raises the alarm alone.
- A running run without a journal event for `staleness_minutes` raises one `Stall alert (active_stalled)`.
  A live wave is measured this way while it runs no unit run, for example in its landing.
  A `step_silent` event ([Silent steps](../reference/runs.md#silent-steps)) reports that silence and does not count as a journal event, here or for `parked_stalled`, so `policy.silent_step_after_min` neither delays nor repeats an alarm.

A parked run raises nothing once a later run of the same task, or of the same workflow's waves, has started.
A parked wave reports its unit runs itself.

## Approving a proposal

A briefing lists each proposed command under a proposal ID.
A command is proposed only where it can work:

- `dop resume <workflow>` for an unfinished run or a failed wave that `dop resume` would continue, while no wave or scheduler runs on the runs directory.
- `dop close <run-id>` for an unfinished run or a failed wave that no live process holds.

A run that completed, failed outside a wave or parked its task gets no command; the briefing names `dop report` instead.
The commands run in the dopflow installation the daemon runs from.
A `dop resume` is started with `--detach` where `dop resume` takes it, so the reply does not wait for the runs.
The reply to a `Go` starts with `Executed` when the command exited `0` and with `Failed` otherwise.
To approve one, reply in Slack with a message that is exactly `Go <proposal_id>`, such as `Go resume-<run_id>`.
You can mention the bot before it (`@dopflow-pm Go resume-<run_id>`) and end it with `.` or `!`; `Go` may be written in any case.
The daemon executes nothing on any other message, such as a question, a quoted `Go`, a mention of someone else or a `Go` with more words around it.
Such a message goes to a PM session like any other.

## When something fails

A message that cannot be handled, for example because the harness exits non-zero or runs past `runner.timeout_seconds`, is answered with the error.
Messages of one Slack thread are answered in order, and other threads go on meanwhile.
A mention that Slack delivers as two events is handled once.

Every notifier event passes through the spool in the state directory and leaves it once its briefing is sent.
An event whose briefing Slack refuses stays in `inbox.draining.jsonl` and is sent again at the next heartbeat.
A line that is no notifier event is moved to `inbox.rejected.jsonl`.

A failing heartbeat check is printed on stderr and sent to the operator once, and the daemon tries again at the next interval.
A lost Slack connection is opened again.
When the heartbeat or the Slack task ends for another reason, such as a rejected app token, the daemon ends with an error that names the task; run it under a supervisor that restarts it.

## What Slack receives

Every message the daemon posts to Slack passes one secret filter.
It replaces `token`, `secret`, `password` and `api_key` assignments, `Authorization` headers and bearer tokens, user info in URLs, AWS access keys, PEM blocks, and Slack, GitHub (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_` and `github_pat_`) and `sk-` tokens with `[REDACTED]`.
The filter matches known shapes, so a secret in any other shape passes through.

A briefing caps each free-text field, such as an error or a park reason, at 500 characters.
The reply to an executed proposal quotes the last 3000 characters of the command output.

## Stage 3 bounded task dispatch (opt-in)

Stage 3 dispatch stays off by default (`stage: 1`, `dispatch.enabled: false`).
To enable it, set both `pm.stage: 3` and `pm.dispatch.enabled: true` in `policy.yaml`.
Every dispatch enforces deterministic gates before promoting any `To Do` task from the active milestone in `docs/product/ROADMAP.md` to `Ready`:

- Trigger: intake is empty or active lanes are in verification with free WIP capacity.
- Stop-on-red (`dispatch.stop_on_red: true`): halts whenever the base, last completed wave, or an open escalation is red.
- Caps and budget: enforces `wip_cap`, `batch_cap`, and `budget_per_window` over `budget_window_hours` via `<state_dir>/dispatch_ledger.json`.
- Quota headroom: requires at least one non-`opt_in` account with headroom at or above `min_quota_headroom` and never auto-dispatches onto `opt_in` pay-per-token accounts.
- Operator notice: every dispatch notifies the operator with the promoted task IDs, milestone, remaining budget, and pause instruction.

To pause Stage 3 dispatch immediately, set `pm.dispatch.enabled: false` in `policy.yaml`.

## Troubleshooting

- **Missing Slack token error on `dop pm daemon`**: the daemon does not start while a token is missing; verify that `SLACK_APP_TOKEN` (`xapp-...`) and `SLACK_BOT_TOKEN` (`xoxb-...`) are exported in the same shell or systemd service that runs `dop pm daemon`.
- **Bot connects but ignores messages**: check that the bot is invited to the channel (`/invite @dopflow-pm`), that `pm.slack.channel` matches the channel ID (or use a DM), and that your Slack member ID is listed in `pm.slack.allowed_user_ids`.
- **No briefings arrive during a run**: confirm `notifiers: [pm]` is present in `policy.yaml`; if `dop pm daemon` was stopped during a run, events are spooled in `~/.dopflow-pm/<project>/inbox.jsonl` and sent once as soon as the daemon starts.
- **Permission error on state-changing commands**: Stage 1 forbids executing state-changing `dop` commands; set `pm.stage: 2` (or `3`) and confirm with a `Go <proposal_id>` reply in Slack ([Approving a proposal](#approving-a-proposal)) or `dop pm approve <proposal_id>` in the terminal.
