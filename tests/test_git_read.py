"""`read_only_git`: which programs of the git configuration it turns off."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from dopflow import git_read
from dopflow.git_read import _programs_off, read_only_git


def test_every_configured_hook_is_turned_off() -> None:
    # git 2.53 starts no hook from `hook.<name>.command`, so no call of git shows this
    settings = _programs_off(["hook.a.command", "hook.a.b.event", "core.bare", ""])

    assert settings == {"hook.a.enabled": "false", "hook.a.b.enabled": "false"}


@pytest.mark.parametrize("gone", [FileNotFoundError, PermissionError])
def test_a_nested_folder_git_cannot_be_started_in_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: type[OSError]
) -> None:
    for folder in (tmp_path, tmp_path / "sub"):
        folder.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "c", "--allow-empty"],
            cwd=folder,
            check=True,
        )
    subprocess.run(["git", "add", "sub"], cwd=tmp_path, check=True, capture_output=True)
    run = git_read._git

    def vanishing(args: object, cwd: Path, *rest: object) -> object:
        if cwd.name == "sub":  # a step removes or locks the folder meanwhile
            raise gone(str(cwd))
        return run(args, cwd, *rest)  # type: ignore[arg-type]

    monkeypatch.setattr(git_read, "_git", vanishing)

    assert read_only_git(["ls-files"], tmp_path).stdout == b"sub\n"


def test_the_configuration_is_listed_as_it_is(tmp_path: Path) -> None:
    """Listing starts no program, and the last value of a setting is the one git uses."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "filter.x.clean", "cat"], check=True)

    records = read_only_git(["config", "--list", "-z"], tmp_path).stdout.split(b"\0")

    assert [r for r in records if r.startswith(b"filter.x.")] == [b"filter.x.clean\ncat"]
