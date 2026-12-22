"""The person behind an operator action: `user.name` and `user.email` of git config in a repo."""

from __future__ import annotations

import subprocess
from pathlib import Path

from pydantic import BaseModel


class Actor(BaseModel):
    """Who acted, as git config names them."""

    name: str
    email: str


class ActorMissing(RuntimeError):
    """The workflow records actors and git config lacks `user.name` or `user.email`."""


def _git_config(repo: Path, key: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "config", "--get", key], capture_output=True, text=True, check=False
        )
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def git_actor(repo: Path) -> Actor:
    """The actor git config in `repo` names; raises `ActorMissing` naming the first missing key."""
    values: dict[str, str] = {}
    for key in ("user.name", "user.email"):
        value = _git_config(repo, key)
        if not value:
            raise ActorMissing(
                f"the workflow records the actor of operator actions (journal.actor) and git config "
                f"in {repo} has no {key}; set it with `git config {key} <value>`"
            )
        values[key] = value
    return Actor(name=values["user.name"], email=values["user.email"])
