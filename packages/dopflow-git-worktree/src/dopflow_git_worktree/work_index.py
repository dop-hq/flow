"""A lane's files as git would commit them, in an index and object directory of its own, read
without a filter.

`read_only_git` starts no filter, so git cannot tell the stored form of a file that a filter
converts (Git LFS, git-crypt): hashing such a file as it lies in the lane gives another object,
with its unfiltered content. Such a file is therefore never added. Its index entry stands for it,
and the entry's stat data says whether the file is still the one git checked out or added.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from dopflow.plugin import read_only_git


class GitError(RuntimeError):
    """A git command failed."""


def git_bytes(args: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    """`git args` for reading: it starts no program the git configuration names; output as bytes,
    as a file may hold any."""
    return read_only_git(args, cwd, env=env)


def read_git_bytes(args: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> bytes:
    """The output of `git args`.

    Raises:
        GitError: the command failed.
    """
    proc = git_bytes(args, cwd, env)
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-5:]
        raise GitError(f"git {' '.join(args)[:300]} failed: {' | '.join(tail)}")
    return proc.stdout


def read_git(args: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    """The output of `git args` as text, its line breaks as they are.

    Raises:
        GitError: the command failed.
    """
    return read_git_bytes(args, cwd, env).decode("utf-8", "replace")


@dataclass(frozen=True)
class WorkIndex:
    """What `work_index` built. The sets hold paths as `read_git` gives them."""

    env: dict[str, str]
    """The variables that point git at the index and object directory."""
    filtered: frozenset[str] = frozenset()
    """The files of the index and the untracked ones that a filter converts."""
    changed: frozenset[str] = frozenset()
    """Filtered files that differ from their index entry, or have none."""
    unknown: frozenset[str] = frozenset()
    """Filtered files of which git cannot tell without the filter whether they differ."""
    problem: str = ""
    """What git could not add."""


@contextmanager
def work_index(path: Path, *, ignore_errors: bool = False) -> Iterator[WorkIndex]:
    """A copy of the index of the lane at `path` with its tracked and untracked files added, but
    for those a filter converts. The copy and the objects git writes for it lie in a temporary
    directory, so the lane's index and the repository's objects stay as they are.

    Args:
        path: The lane's worktree.
        ignore_errors: Add what git can read and name the rest in `problem`.

    Raises:
        GitError: a git command failed.
    """
    with tempfile.TemporaryDirectory(prefix="dop-diff-") as name:
        tmp = Path(name)
        objects = read_git(["rev-parse", "--path-format=absolute", "--git-path", "objects"], path).strip()
        index = Path(read_git(["rev-parse", "--path-format=absolute", "--git-path", "index"], path).strip())
        copy = tmp / "index"
        if index.is_file():
            # with its mtime: git compares it with a file's to tell a change within one second
            shutil.copy2(index, copy)
        (tmp / "objects").mkdir()
        env = {
            "GIT_INDEX_FILE": str(copy),
            "GIT_OBJECT_DIRECTORY": str(tmp / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alternate_entry(objects),
            "GIT_LITERAL_PATHSPECS": "0",  # the pathspecs below use their magic
        }
        files = _set_filtered_apart(path, env)
        yield WorkIndex(
            env=env,
            filtered=_shown(files.filtered),
            changed=_shown(files.changed),
            unknown=_shown(files.unknown),
            problem=_add(tmp, files.top, env, files.untracked, ignore_errors=ignore_errors),
        )


def _add(tmp: Path, path: Path, env: dict[str, str], leave_out: Sequence[str], *, ignore_errors: bool) -> str:
    """`git add -A` without the untracked files `leave_out`; what git could not add.

    Raises:
        GitError: git could not add a file and `ignore_errors` is off.
    """
    flags = ["--ignore-errors"] if ignore_errors else []
    adds = [["add", "-A", *flags]]
    if leave_out:
        spec = tmp / "pathspec"
        spec.write_bytes(b"".join(os.fsencode(f":(top,exclude,literal){p}") + b"\0" for p in leave_out))
        adds[0] += [f"--pathspec-from-file={spec}", "--pathspec-file-nul"]
        # a pathspec leaves out what lies below the name too: the files of a folder that is now
        # such a file are removed first
        adds.insert(0, ["add", "-u", *flags])
    problems: list[str] = []
    for add in adds:
        added = git_bytes(add, path, env)
        if added.returncode == 0:
            continue
        message = added.stderr.decode("utf-8", "replace").strip()
        if not ignore_errors:
            raise GitError(f"git add failed: {' | '.join(message.splitlines()[-5:])}")
        problems += [line for line in message.splitlines() if line not in problems]
    return "\n".join(problems)


# ------------------------------------------------------------------ filtered files

_FILTERED_OR_SPECIFIED = (":/", ":(exclude,attr:!filter)")
"""The index entries whose `filter` attribute is given at all, which holds every filtered one. Not
for untracked files: git drops a new folder whole, as the folder itself has no such attribute."""
_ENTRY = re.compile(
    rb"(?P<mode>\d{6}) (?P<sha>[0-9a-f]+) (?P<stage>[0-3])\t(?P<path>[^\0]*)\0"
    rb"  ctime: \d+:\d+\n  mtime: (?P<mtime>\d+):(?P<mtime_ns>\d+)\n"
    rb"  dev: \d+\tino: (?P<ino>\d+)\n  uid: \d+\tgid: \d+\n"
    rb"  size: (?P<size>\d+)\tflags: (?P<flags>[0-9a-f]+)\n"
)
"""One entry of `git ls-files --stage --debug -z`."""
_INTENT_TO_ADD = 1 << 29
_OVERLOOKED = 1 << 15 | 1 << 30
"""The flags of an entry git looks at no file for: assume-unchanged and skip-worktree."""
_ATTRIBUTE_WORDS = frozenset({"set", "unset", "unspecified"})
"""What `git check-attr` also prints for a `filter` attribute that selects no filter."""
_ARGS_BYTES = 60_000  # of the paths of one git call


@dataclass(frozen=True)
class _Entry:
    mode: str
    sha: str
    stage: int
    mtime: tuple[int, int]
    ino: int
    size: int
    flags: int


@dataclass
class _Filtered:
    """The filtered files, as paths from the top of the worktree."""

    top: Path
    """Where `git add` runs: the top of the work tree once there are filters, else the lane."""
    filtered: set[str]
    changed: set[str]
    unknown: set[str]
    untracked: list[str]
    """Those `git add` must leave out, as no index entry keeps it from them."""


def _set_filtered_apart(path: Path, env: dict[str, str]) -> _Filtered:
    """Find the filtered files of the lane, compare them by their stat data and mark their entries
    in the index of `env` as unchanged, so that `git add` reads none of them.

    With a filter configured, `env` names the lane's git directory and work tree from then on:
    `core.worktree` can set the work tree apart from `path`, where git would find no repository or
    another one, with other attributes.
    """
    found = _Filtered(path, set(), set(), set(), [])
    drivers, filemode = _filter_config(path)
    if not drivers:
        return found
    root = found.top = _rev_parse_path("--show-toplevel", path)
    env["GIT_DIR"] = str(_rev_parse_path("--git-dir", path))
    env["GIT_WORK_TREE"] = str(root)
    entries = _entries(root, env)
    tracked = _with_filter(root, env, list(entries), drivers)
    # an intent-to-add entry holds no content: its file is as new as an untracked one
    intended = {n for n in tracked if entries[n][0].flags & _INTENT_TO_ADD and _regular_file(root, n) is not None}
    for name in sorted(intended):
        read_git(["update-index", "--force-remove", "--", name], root, env)

    listed = read_git_bytes(["ls-files", "-z", "--others", "--exclude-standard", "--full-name", "--", ":/"], root, env)
    untracked = [os.fsdecode(p) for p in listed.split(b"\0") if p]
    # an ignored file is not listed: `git add` skips it, and fails on a pathspec that names it
    found.untracked = sorted(
        n for n in _with_filter(root, env, untracked, drivers) if _regular_file(root, n) is not None
    )
    found.changed = intended | set(found.untracked)
    found.filtered = set(found.changed)

    unchanged: list[str] = []  # entries `git add` must not look behind
    conflicted: list[str] = []
    for name in sorted(tracked - intended):
        stages = entries[name]
        if stages[0].flags & _OVERLOOKED:
            if stages[0].mode.startswith("100"):  # its entry stands for it, whatever lies there
                found.filtered.add(name)
            continue
        at = _regular_file(root, name)
        if at is None:
            continue  # gone, or no file any more: git converts none, so it compares as any
        found.filtered.add(name)
        entry = next((e for e in stages if e.stage in (0, 2)), stages[-1])
        if entry.stage:
            conflicted += ["--cacheinfo", f"{entry.mode},{entry.sha},{name}"]
            found.changed.add(name)
        else:
            same = _compare(entry, at, filemode=filemode)
            if same is False:
                found.changed.add(name)
            elif same is None:
                found.unknown.add(name)
        unchanged.append(name)

    for chunk in _chunks(conflicted, size=2):
        read_git(["update-index", "--add", "--replace", *chunk], root, env)
    for chunk in _chunks(unchanged):
        read_git(["update-index", "--assume-unchanged", "--", *chunk], root, env)
    return found


def _rev_parse_path(which: str, cwd: Path) -> Path:
    """The path `git rev-parse <which>` names, absolute."""
    out = read_git_bytes(["rev-parse", "--path-format=absolute", which], cwd)
    return Path(os.fsdecode(out.removesuffix(b"\n")))


def _filter_config(path: Path) -> tuple[frozenset[str], bool]:
    """The names of the filters the git configuration gives a program, and `core.filemode`; as
    in git, the last value of a setting is the one that holds."""
    programs: dict[tuple[str, str], str] = {}
    filemode = True
    for record in read_git_bytes(["config", "--list", "-z"], path).split(b"\0"):
        key, _, value = os.fsdecode(record).partition("\n")
        section, _, rest = key.partition(".")
        name, _, var = rest.rpartition(".")  # the name may hold dots
        if section == "filter" and var in ("clean", "smudge", "process"):
            programs[name, var] = value
        elif key == "core.filemode":
            filemode = value.lower() not in ("false", "no", "off", "0")
    return frozenset(name for (name, _), program in programs.items() if program), filemode


def _entries(root: Path, env: dict[str, str]) -> dict[str, list[_Entry]]:
    """The index entries of the files that may be filtered, per path in the order of their stages.

    Raises:
        GitError: git gives them in another form.
    """
    out = read_git_bytes(
        ["ls-files", "--stage", "--debug", "-z", "--full-name", "--", *_FILTERED_OR_SPECIFIED], root, env
    )
    entries: dict[str, list[_Entry]] = {}
    at = 0
    while at < len(out):
        match = _ENTRY.match(out, at)
        if match is None:
            raise GitError("git ls-files --debug gives an index entry dopflow cannot read")
        at = match.end()
        entry = _Entry(
            mode=match["mode"].decode(),
            sha=match["sha"].decode(),
            stage=int(match["stage"]),
            mtime=(int(match["mtime"]), int(match["mtime_ns"])),
            ino=int(match["ino"]),
            size=int(match["size"]),
            flags=int(match["flags"], 16),
        )
        entries.setdefault(os.fsdecode(match["path"]), []).append(entry)
    return entries


def _with_filter(root: Path, env: dict[str, str], paths: Sequence[str], drivers: frozenset[str]) -> set[str]:
    """Those of `paths` whose `filter` attribute names one of `drivers` (`git check-attr`)."""
    filtered: set[str] = set()
    worded: dict[str, list[str]] = {}  # the paths of a driver that bears one of git's words
    for chunk in _chunks(paths):
        fields = read_git_bytes(["check-attr", "-z", "filter", "--", *chunk], root, env).split(b"\0")
        for name, value in zip(fields[::3], fields[2::3], strict=False):
            driver = os.fsdecode(value)
            if driver in _ATTRIBUTE_WORDS & drivers:
                worded.setdefault(driver, []).append(os.fsdecode(name))
            elif driver in drivers:
                filtered.add(os.fsdecode(name))
    for driver, asked in worded.items():
        filtered |= _with_value(root, env, asked, driver)
    return filtered


def _with_value(root: Path, env: dict[str, str], paths: Sequence[str], value: str) -> set[str]:
    """Those of `paths` whose `filter` attribute is the string `value`. git tells that apart from an
    attribute without a value in a pathspec, which matches index entries only: a scratch copy of the
    index of `env` takes the paths it does not hold."""
    index = Path(env["GIT_INDEX_FILE"])
    scratch = index.with_name("attributes-index")
    scratch.unlink(missing_ok=True)
    if index.is_file():
        shutil.copy2(index, scratch)
    env = {**env, "GIT_INDEX_FILE": str(scratch)}

    def listed(spec: str) -> set[str]:
        out = read_git_bytes(["ls-files", "-z", "--full-name", "--", spec], root, env)
        return {os.fsdecode(p) for p in out.split(b"\0") if p}

    empty = read_git(["hash-object", "-t", "blob", os.devnull], root, env).strip()
    held = listed(":/")
    # a nested repository is listed as a folder, which is no file to filter
    added = [p for p in paths if p not in held and not p.endswith("/")]
    for chunk in _chunks([arg for p in added for arg in ("--cacheinfo", f"100644,{empty},{p}")], size=2):
        read_git(["update-index", "--add", "--replace", *chunk], root, env)
    return listed(f":(top,attr:filter={value})") & set(paths)


def _regular_file(root: Path, name: str) -> os.stat_result | None:
    """The stat data of the regular file git sees at `name`; None where there is none, also behind
    a folder that is a link."""
    *folders, last = name.split("/")
    at = root
    try:
        for folder in folders:
            at /= folder
            if at.is_symlink():
                return None
        found = (at / last).lstat()
    except OSError:
        return None
    return found if stat.S_ISREG(found.st_mode) else None


def _compare(entry: _Entry, found: os.stat_result, *, filemode: bool) -> bool | None:
    """Whether a file is the one its index entry was written for: True when its size, mtime and
    inode are those of the entry, False when its size, type or mode says it is another, None when
    neither can be told without its filter. The ctime does not count: permissions and links change
    it, which leave the content as it is.

    An entry of size 0 (an empty file, no stat data, or a change git found within the second the
    file was written) tells no size once the mtime or inode differ."""
    if not entry.mode.startswith("100") or (filemode and (entry.mode == "100755") != bool(found.st_mode & stat.S_IXUSR)):
        return False
    low = 0xFFFFFFFF  # the index holds 32 bits of each figure
    size = found.st_size & low or (0x80000000 if found.st_size else 0)
    # the inode tells apart two files of one size that a checkout wrote within one tick
    if (entry.mtime, entry.ino) == (_timestamp(found.st_mtime_ns), found.st_ino & low):
        return entry.size == size  # git sets the size to 0 where it found such a file to differ
    return False if entry.size and entry.size != size else None


def _timestamp(ns: int) -> tuple[int, int]:
    seconds, rest = divmod(ns, 1_000_000_000)
    return seconds & 0xFFFFFFFF, rest


def _chunks(args: Sequence[str], *, size: int = 1) -> Iterator[list[str]]:
    """`args` in parts that fit a command line, each a multiple of `size` long."""
    chunk: list[str] = []
    length = 0
    for start in range(0, len(args), size):
        part = list(args[start : start + size])
        chunk += part
        length += sum(len(os.fsencode(a)) + 1 for a in part)
        if length >= _ARGS_BYTES:
            yield chunk
            chunk, length = [], 0
    if chunk:
        yield chunk


def _shown(paths: Iterable[str]) -> frozenset[str]:
    """`paths` as `read_git` gives a path: what is no UTF-8 replaced."""
    return frozenset(os.fsencode(p).decode("utf-8", "replace") for p in paths)


def _alternate_entry(path: str) -> str:
    """`path` as one entry of `GIT_ALTERNATE_OBJECT_DIRECTORIES`: git splits the list at colons and
    reads a quoted entry as a C string."""
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
