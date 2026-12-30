"""A git call for reading a repository that starts no program the git configuration names.

Every step of a run can write the git config that all worktrees share and name a program in it,
which a later git call of the operator would start with the operator's environment.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

# no hook, no file system monitor, no signature check; no write of a shared index, plain paths
_SETTINGS = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.splitIndex=false",
    "core.quotePath=false",
    "log.showSignature=false",
)
_FILTER_OFF = {"clean": "", "smudge": "", "process": "", "required": "false"}
_LIST_CONFIG = ("config", "--list", "--name-only", "-z")
# commands that enter no nested repository
_ENTERS_NONE = frozenset({"cat-file", "check-attr", "hash-object", "log", "merge-base", "rev-list", "rev-parse"})
# what points git at one repository, which it drops before it enters a nested one
_OF_ONE_REPOSITORY = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_WORK_TREE",
    }
)


def read_only_git(
    args: Sequence[str], cwd: Path, *, env: Mapping[str, str] | None = None, timeout: float | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run `git args` in `cwd` for reading, without optional locks.

    git starts no hook, file system monitor, signature check, filter (`filter.<name>.clean`,
    `.smudge`, `.process`, wherever the attributes that select it come from) or hook of
    `hook.<name>.command`, those of the nested repositories the index holds included, as git reads
    their work trees, and fetches nothing, so no `uploadpack` or remote helper of a promisor
    remote runs. A file a filter would convert is read as it is, and an object the repository does
    not hold is missing. The configuration is read once before the call: a program named in between
    is not turned off.

    `git config --list` starts no program and lists the configuration as it is, without the settings
    that turn programs off.

    Diff drivers are not covered: pass `--no-ext-diff --no-textconv` to a command that shows a diff.

    Args:
        args: The git command and its arguments.
        cwd: The directory git runs in.
        env: Variables set on top of the caller's environment.
        timeout: Seconds each git process may take.

    Returns:
        The finished process, its output as bytes. When git cannot read the configuration of the
        repository at `cwd`, the result of that read, and `args` is not run.
    """
    environ = {
        **os.environ,
        **(env or {}),
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",  # no transport at all, for a git without GIT_NO_LAZY_FETCH
    }
    if list(args[:2]) == ["config", "--list"]:
        return _git(args, cwd, environ, timeout)
    listed = _git(_LIST_CONFIG, cwd, environ, timeout)
    if listed.returncode != 0:
        return listed
    keys = _split(listed.stdout)
    if args[:1] and args[0] not in _ENTERS_NONE and list(args[:2]) != ["worktree", "list"]:
        keys += _nested_keys(cwd, environ, timeout)
    _set_config(environ, _programs_off(keys))
    return _git(args, cwd, environ, timeout)


def _split(output: bytes) -> list[str]:
    """The records of a `-z` output."""
    return output.decode("utf-8", "surrogateescape").split("\0")


def _nested_keys(cwd: Path, env: dict[str, str], timeout: float | None) -> list[str]:
    """The configuration names of the repositories nested in `cwd`, at any depth: git runs
    `git status` in each one the index holds."""
    nested = {name: value for name, value in env.items() if name not in _OF_ONE_REPOSITORY}
    nested["GIT_DIR"] = ".git"  # as git sets it there: no discovery, so no check of the owner
    keys: list[str] = []
    pending, seen = _gitlinks(cwd, env, timeout), set[Path]()
    while pending:
        folder = pending.pop()
        if folder in seen:
            continue
        seen.add(folder)
        try:
            listed = _git(_LIST_CONFIG, folder, nested, timeout)
            # where git cannot read the configuration, its `git status` dies before it starts anything
            if listed.returncode == 0:
                keys += _split(listed.stdout)
                pending += _gitlinks(folder, nested, timeout)
        except OSError:  # unreadable or gone meanwhile: git cannot enter it either
            continue
    return keys


def _gitlinks(cwd: Path, env: dict[str, str], timeout: float | None) -> list[Path]:
    """The folders of the repositories that the index of `cwd` holds as gitlinks; none where there is
    no work tree or index to read."""
    # the work tree git uses, which `core.worktree` can set apart from `cwd`
    top = _git(["rev-parse", "--show-toplevel"], cwd, env, timeout)
    listed = _git(["ls-files", "--stage", "--full-name", "-z", "--", ":/"], cwd, env, timeout)
    if top.returncode != 0 or listed.returncode != 0:
        return []
    root = Path(top.stdout.removesuffix(b"\n").decode("utf-8", "surrogateescape"))
    paths = (record.partition("\t")[2] for record in _split(listed.stdout) if record.startswith("160000 "))
    return [folder.resolve() for folder in (root / path for path in paths) if _is_entered(folder)]


def _is_entered(folder: Path) -> bool:
    """Whether git enters `folder`: it needs a `.git` of its own that can be looked up."""
    try:
        return (folder / ".git").exists()
    except OSError:
        return False


def _git(
    args: Sequence[str], cwd: Path, env: dict[str, str], timeout: float | None
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *(part for setting in _SETTINGS for part in ("-c", setting)), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        check=False,
        timeout=timeout,
        start_new_session=True,  # a Ctrl-C in the terminal must not break off a running command
    )


def _programs_off(keys: Sequence[str]) -> dict[str, str]:
    """The settings that turn off each filter and configured hook that `keys` name."""
    settings: dict[str, str] = {}
    for key in keys:
        section, _, rest = key.partition(".")
        name, dot, _ = rest.rpartition(".")  # the name may hold dots
        if not dot:
            continue
        if section == "filter":
            settings.update({f"filter.{name}.{var}": value for var, value in _FILTER_OFF.items()})
        elif section == "hook":
            settings[f"hook.{name}.enabled"] = "false"
    return settings


def _set_config(env: dict[str, str], settings: Mapping[str, str]) -> None:
    """Add `settings` to the configuration `env` hands to git, over every config file. Unlike `-c`,
    this takes a name that holds `=`."""
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    for index, (key, value) in enumerate(settings.items(), count):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    env["GIT_CONFIG_COUNT"] = str(count + len(settings))
