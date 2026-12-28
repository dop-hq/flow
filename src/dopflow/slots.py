"""The slots every dop process of a machine shares: `max_concurrent` of an account and the counts
under `locks` in policy.yaml.

A slot is a file of the slots directory, held by an exclusive `flock` while its session or node runs.
The kernel drops the lock when the process ends, however it ends, so the slot of a dead process is
free at once; the processes a holder starts do not inherit it. A process takes a slot of a name while
fewer are held than its own count, over the slot files all processes hold; a lock on the name's
`gate` file makes counting and taking one step. A held file names its holder, for the run that waits
and for `dop status`; what it says is text from another process.

A process takes no flock that blocks: it tries, and tries again `POLL_S` later."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import stat
import time
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import quote, unquote

from dopflow.journal import LockHolder

log = logging.getLogger(__name__)

SlotKind = Literal["account", "lock"]

RUN_ENV = "DOP_RUN_ID"
"""Names the run in the environment of its steps; a dop process that inherits it runs inside one."""

POLL_S = 1.0
"""How long a process that found no free slot waits before it tries again."""

_RECORD_BYTES = 4096
_FIELD_CHARS = 200
_GATE_TRIES = 100
_GATE_PAUSE_S = 0.001

_warned: set[Path] = set()


def slots_dir() -> Path:
    """`$XDG_STATE_HOME/dopflow/slots`, else `~/.local/state/dopflow/slots`; a relative
    `XDG_STATE_HOME` counts as unset."""
    state = os.environ.get("XDG_STATE_HOME", "")
    base = Path(state) if os.path.isabs(state) else Path.home() / ".local" / "state"
    return base / "dopflow" / "slots"


def machine_slots() -> MachineSlots | None:
    """The slots this process shares with the others of the machine; None inside a step of a dop
    run, whose parent may hold the slot the process would wait for: it counts within itself."""
    if os.environ.get(RUN_ENV):
        return None
    try:
        return MachineSlots(slots_dir())
    except RuntimeError as exc:  # no home directory
        log.warning("no slots directory, limits are counted within this process: %s", exc)
        return None


@dataclass
class Slot:
    """One held slot. Without a file, when the slots directory cannot be written: it counts within
    its process alone."""

    fd: int | None = None
    path: Path | None = None

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)  # releases the lock
            self.fd = None


@dataclass(frozen=True)
class SlotUse:
    """The held slots of one account or lock, with the holders their files name."""

    kind: SlotKind
    name: str
    in_use: int
    holders: list[LockHolder]


class MachineSlots:
    """The slot files under `root`, one directory per account or lock name."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.failed = False
        """Whether a slot could not be taken as a file, so that some count within this process."""

    def take(self, kind: SlotKind, name: str, count: int, holder: LockHolder | None) -> Slot | None:
        """A slot of `name` while fewer than `count` are held on the machine, else None. When the
        directory cannot be written, a slot no other process sees, with one warning."""
        try:
            directory = self._make(kind, name)
            with _gate(directory / "gate", write=True) as gated:
                if not gated or len(_held_in(directory)) >= count:
                    return None
                for index in range(count):
                    path = directory / f"{index}.slot"
                    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)  # not inheritable, as every fd Python opens
                    try:
                        locked = _try_lock(fd, fcntl.LOCK_EX)
                    except OSError:
                        os.close(fd)
                        raise
                    if not locked:
                        os.close(fd)
                        continue
                    _write_record(fd, holder)
                    return Slot(fd, path)
                return None
        except OSError as exc:
            self.failed = True
            if self.root not in _warned:
                _warned.add(self.root)
                log.warning("cannot write the slots directory %s, limits are counted within this process: %s",
                            self.root, exc)
            return Slot()

    def held(self, kind: SlotKind, name: str) -> int:
        """How many slots of `name` are held on the machine."""
        return len(self._held_paths(self.root / _component(kind, name)))

    def holders(self, kind: SlotKind, name: str, *, but: frozenset[Path] = frozenset()) -> list[LockHolder]:
        """The holders the held slot files of `name` name, apart from the files `but`."""
        paths = self._held_paths(self.root / _component(kind, name))
        return [h for path in paths if path not in but and (h := _read_holder(path)) is not None]

    def usage(self) -> list[SlotUse]:
        """Every account and lock with a held slot."""
        try:
            directories = sorted(self.root.iterdir())
        except OSError:
            return []
        found: list[SlotUse] = []
        for directory in directories:
            kind, _, quoted = directory.name.partition("-")
            if kind not in get_args(SlotKind):
                continue
            paths = self._held_paths(directory)
            if paths:
                name = _clean(unquote(quoted, errors="replace")) or "?"
                holders = [h for path in paths if (h := _read_holder(path)) is not None]
                found.append(SlotUse("account" if kind == "account" else "lock", name, len(paths), holders))
        return found

    def _make(self, kind: SlotKind, name: str) -> Path:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if stat.S_IMODE(self.root.stat().st_mode) != 0o700:
            self.root.chmod(0o700)
        directory = self.root / _component(kind, name)
        directory.mkdir(mode=0o700, exist_ok=True)
        return directory

    def _held_paths(self, directory: Path) -> list[Path]:
        """The held slot files of `directory`; reads only."""
        try:
            with _gate(directory / "gate", write=False):
                return _held_in(directory)
        except OSError:
            return []


def _component(kind: SlotKind, name: str) -> str:
    """The directory of `name`: one path component whatever the name holds, `.` and `..` included."""
    quoted = quote(name, safe="", errors="surrogatepass")
    if len(quoted) > 180:  # a file name holds at most 255 bytes
        digest = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()
        quoted = f"{quoted[:120]}~{digest}"
    return f"{kind}-{quoted}"


def _try_lock(fd: int, operation: int) -> bool:
    try:
        fcntl.flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextlib.contextmanager
def _gate(path: Path, *, write: bool) -> Iterator[bool]:
    """Lock the gate of a name for the moment it takes to count and take its slots. Whether it was
    locked: false when another kept it for all tries, or when a reader finds none."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT if write else os.O_RDONLY, 0o600)
    except FileNotFoundError:
        if write:
            raise
        yield False
        return
    try:
        for _ in range(_GATE_TRIES):
            if _try_lock(fd, fcntl.LOCK_EX):
                yield True
                return
            time.sleep(_GATE_PAUSE_S)
        yield False
    finally:
        os.close(fd)


def _held_in(directory: Path) -> list[Path]:
    """The slot files of `directory` that a process holds, by their number."""
    held = []
    for path in directory.glob("*.slot"):
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            if not _try_lock(fd, fcntl.LOCK_SH):
                held.append(path)
        finally:
            os.close(fd)
    return sorted(held, key=lambda p: (len(p.name), p.name))


def _write_record(fd: int, holder: LockHolder | None) -> None:
    record: dict[str, object] = {"pid": os.getpid()}
    if holder is not None:
        record["run_id"] = holder.run_id[:_FIELD_CHARS]
        record["task_id"] = holder.task_id[:_FIELD_CHARS] if holder.task_id is not None else None
        record["node_id"] = holder.node_id[:_FIELD_CHARS] if holder.node_id is not None else None
    with contextlib.suppress(OSError):  # a slot without its name holds all the same
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps(record).encode(), 0)


def _clean(value: object) -> str | None:
    """`value` without control, format and line separator characters, cut short; None when it is
    no text or nothing of it is left."""
    if not isinstance(value, str):
        return None
    kept = "".join(c for c in value if c == " " or unicodedata.category(c)[0] not in "CZ")
    return kept[:_FIELD_CHARS] or None


def _read_holder(path: Path) -> LockHolder | None:
    """The holder the slot file `path` names, None when it names no run."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            data = os.read(fd, _RECORD_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > _RECORD_BYTES:
            return None
        record = json.loads(data.decode("utf-8", "replace"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or (run_id := _clean(record.get("run_id"))) is None:
        return None
    return LockHolder(run_id=run_id, task_id=_clean(record.get("task_id")), node_id=_clean(record.get("node_id")))
