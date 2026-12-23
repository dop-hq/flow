"""Machine-local configuration for the external PM agent (`pm:` in `policy.yaml`).

All PM components are opt-in per machine (ADR-0001 P4, ADR-0009).
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from dopflow.plugin import resolve_runs_dir


def _read_env_file(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


class SlackConfig(BaseModel):
    """Slack Socket Mode configuration (outbound WebSocket only)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    channel: str = ""
    app_token_env: str = "SLACK_APP_TOKEN"
    bot_token_env: str = "SLACK_BOT_TOKEN"
    env_file: Path | None = None
    allowed_user_ids: list[str] = Field(default_factory=list)
    thread_window: int = Field(default=10, ge=1, le=50)

    def _lookup_secret(self, var_name: str, state_dir: Path | None = None) -> str:
        from_env = os.environ.get(var_name, "").strip()
        if from_env:
            return from_env
        candidates: list[Path] = []
        if self.env_file is not None:
            candidates.append(self.env_file.expanduser())
        if state_dir is not None:
            candidates.append(state_dir / "slack.env")
        for path in candidates:
            val = _read_env_file(path).get(var_name, "").strip()
            if val:
                return val
        return ""

    def app_token(self, state_dir: Path | None = None) -> str:
        """Read the Slack App-level token (`xapp-...`) from env or `slack.env`."""
        return self._lookup_secret(self.app_token_env, state_dir=state_dir)

    def bot_token(self, state_dir: Path | None = None) -> str:
        """Read the Slack Bot token (`xoxb-...`) from env or `slack.env`."""
        return self._lookup_secret(self.bot_token_env, state_dir=state_dir)

    def resolved_allowed_user_ids(self) -> frozenset[str]:
        """Return non-empty, stripped Slack member IDs from `allowed_user_ids`."""
        return frozenset(u.strip() for u in self.allowed_user_ids if u.strip())


class RunnerConfig(BaseModel):
    """Terminal harness invoked by the PM agent for short-lived reasoning sessions."""

    model_config = ConfigDict(extra="forbid")

    harness: Literal["claude", "agy"] = "claude"
    command: list[str] | None = None
    timeout_seconds: float = Field(default=300.0, gt=0)


class DispatchConfig(BaseModel):
    """Opt-in Stage 3 bounded task dispatch limits."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    wip_cap: int = Field(default=2, ge=1)
    batch_cap: int = Field(default=2, ge=1)
    budget_per_window: int = Field(default=4, ge=1)
    budget_window_hours: float = Field(default=24.0, gt=0)
    min_quota_headroom: float = Field(default=0.15, ge=0.0, le=1.0)
    start_wave: bool = False
    stop_on_red: bool = True


class SocketDirError(OSError):
    """The directory holding the daemon socket is not private to the current user."""


def check_socket_dir(directory: Path) -> None:
    """Raise `SocketDirError` unless `directory` is a real directory owned by the user with mode 700."""
    try:
        st = os.lstat(directory)
    except OSError as exc:
        raise SocketDirError(f"socket directory {directory} cannot be inspected: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise SocketDirError(f"socket directory {directory} is a symlink; refusing to use it")
    if not stat.S_ISDIR(st.st_mode):
        raise SocketDirError(f"socket directory {directory} is not a directory")
    if st.st_uid != os.getuid():
        raise SocketDirError(f"socket directory {directory} belongs to uid {st.st_uid}, not to you")
    if st.st_mode & 0o077:
        raise SocketDirError(
            f"socket directory {directory} is accessible to group or others (mode {st.st_mode & 0o777:o}); "
            f"run `chmod 700 {directory}`"
        )


class PmConfig(BaseModel):
    """Configuration for `dopflow-pm`, read from the `pm:` block in `policy.yaml`."""

    model_config = ConfigDict(extra="forbid")

    project: str = ""
    state_dir: Path | None = None
    socket_path: Path | None = None
    manual_path: Path | None = None
    runs_dir: Path | None = None
    staleness_minutes: float = Field(default=30.0, gt=0)
    parked_staleness_minutes: float = Field(default=120.0, gt=0)
    heartbeat_interval_seconds: float = Field(default=60.0, gt=0)
    state_max_lines: int = Field(default=120, ge=20)
    stage: Literal[1, 2, 3] = 1
    slack: SlackConfig = Field(default_factory=SlackConfig)
    runner: RunnerConfig = Field(default_factory=RunnerConfig)
    dispatch: DispatchConfig = Field(default_factory=DispatchConfig)

    # the policy file `paths.runs` is read from; `runs_dir` above names the directory itself and wins
    _policy_path: Path | None = PrivateAttr(default=None)

    @property
    def policy_path(self) -> Path | None:
        """The policy file this configuration was loaded from, None when built without one."""
        return self._policy_path

    def resolved_project(self, repo: Path | None = None) -> str:
        """Project identifier used for `~/.dopflow-pm/<project>`."""
        if self.project:
            return self.project
        base = (repo or Path.cwd()).resolve()
        return base.name or "default"

    def resolved_state_dir(self, repo: Path | None = None) -> Path:
        """Local working memory directory outside Git feature branches."""
        if self.state_dir is not None:
            return self.state_dir.expanduser().resolve()
        env_dir = os.environ.get("DOP_PM_STATE_DIR", "").strip()
        if env_dir:
            return Path(env_dir).expanduser().resolve()
        return (Path.home() / ".dopflow-pm" / self.resolved_project(repo)).resolve()

    def resolved_socket_path(self, repo: Path | None = None) -> Path:
        """Unix domain socket path where the PM daemon listens for notifier events.

        Defaults to `$XDG_RUNTIME_DIR/dopflow-pm/<short-hash>.sock` (falling back to
        `~/.dopflow-pm/run/<short-hash>.sock` when `XDG_RUNTIME_DIR` is unset), keyed
        by the resolved `state_dir` so the path stays well below the 108-byte `AF_UNIX` limit.
        """
        if self.socket_path is not None:
            return self.socket_path.expanduser().resolve()
        env_sock = os.environ.get("DOP_PM_SOCKET", "").strip()
        if env_sock:
            return Path(env_sock).expanduser().resolve()
        state_key = str(self.resolved_state_dir(repo)).encode("utf-8")
        short_hash = hashlib.sha256(state_key).hexdigest()[:12]
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        if xdg_runtime:
            runtime_dir = Path(xdg_runtime).expanduser().resolve() / "dopflow-pm"
        else:
            runtime_dir = Path.home() / ".dopflow-pm" / "run"
        return runtime_dir / f"{short_hash}.sock"

    def resolved_inbox_path(self, repo: Path | None = None) -> Path:
        """Append-only local spool for notifier events when the daemon socket is unavailable."""
        return self.resolved_state_dir(repo) / "inbox.jsonl"

    def resolved_manual_path(self, repo: Path | None = None) -> Path:
        """Path to the PM operating manual."""
        if self.manual_path is not None:
            return self.manual_path.expanduser().resolve()
        root = (repo or Path.cwd()).resolve()
        return root / "docs" / "recipes" / "pm-agent-manual.md"

    def resolved_runs_dir(self, repo: Path | None = None) -> Path:
        """The runs directory: `pm.runs_dir` when set, else `paths.runs` of the policy
        (`{repo}/.dopflow/runs` unless it sets another), as `dop` resolves it."""
        if self.runs_dir is not None:
            return self.runs_dir.expanduser().resolve()
        return resolve_runs_dir((repo or Path.cwd()).resolve(), self._policy_path)


def default_policy_path() -> Path | None:
    """Locate the machine-local policy file following dopflow's resolution order."""
    env_path = os.environ.get("DOP_POLICY", "").strip()
    if env_path:
        path = Path(env_path).expanduser()
        return path if path.is_file() else None
    for candidate in (
        Path.home() / ".config" / "dop" / "policy.yaml",
        Path.home() / ".config" / "dopflow" / "policy.yaml",
    ):
        if candidate.is_file():
            return candidate
    return None


def read_policy_raw(policy_path: Path | None = None) -> dict[str, Any]:
    """Read raw YAML mapping from `policy.yaml`, returning `{}` when absent."""
    path = policy_path or default_policy_path()
    if path is None or not path.is_file():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def load_pm_config(policy_path: Path | None = None, repo: Path | None = None) -> PmConfig:
    """Load `PmConfig` from the `pm:` section of `policy.yaml`."""
    raw = read_policy_raw(policy_path)
    pm_section = raw.get("pm")
    if not isinstance(pm_section, dict):
        cfg = PmConfig()
    else:
        cfg = PmConfig.model_validate(pm_section)
    if not cfg.project and repo is not None:
        cfg = cfg.model_copy(update={"project": repo.resolve().name})
    cfg._policy_path = policy_path or default_policy_path()
    return cfg
