"""The files a run keeps beside its journal: prompts, output directories, copies of
the workflow and policy it read, and the commit of the dopflow code that runs."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

from dopflow.journal import (
    EventJournal,
    JournalEvent,
    PolicyChangedEvent,
    RunStartedEvent,
    RunState,
    SourceFile,
    TaskAsRead,
    WorkflowChangedEvent,
    awaits_resume,
    extends_run_file,
    latest_pass,
    list_run_journals,
    resumable_runs,
    run_hold,
)
from dopflow.ownership import run_owned
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec, journaled_workflow_spec
from dopflow.workflow_files import current_source


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "node"


def _lane_readable(path: Path) -> bool:
    """Whether the lane at `path` is a directory dopflow can enter and list. A node can remove its
    lane or take these permissions away, and then nothing is read from it. Never raises."""
    return os.path.isdir(path) and os.access(path, os.R_OK | os.X_OK)


def _write_prompt(run_dir: Path, nid: str, attempt: int, text: str, limit_waits: int = 0) -> str:
    """Write the rendered prompt for one agent node start without ever overwriting an earlier file.

    Returns the run-relative path (`artifacts/prompt-<flow>_<node>-<attempt>.md`, with `.r<n>`
    when a prior start of the same attempt already wrote that file).
    """
    base = f"artifacts/prompt-{_safe_filename(nid)}-{attempt}"
    if limit_waits:
        base = f"{base}.{limit_waits}"
    n = 0
    while True:
        rel = f"{base}.md" if n == 0 else f"{base}.r{n}.md"
        path = run_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="utf-8") as fh:
                fh.write(text)
            return rel
        except FileExistsError:
            n += 1


def _keep_source(
    run_dir: Path, kind: str, path: Path, data: bytes | None = None, *, extends: Sequence[Path] = ()
) -> SourceFile:
    """Hash `data` (the content of `path`, read now when None) and keep a copy of it as
    `artifacts/<kind>-<sha12><suffix>`.

    The name carries the content hash, so a resume that starts from an edited file keeps both
    versions and an unchanged file is copied once.
    """
    if data is None:
        data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    rel = f"artifacts/{kind}-{digest[:12]}{path.suffix}"
    dest = run_dir / rel
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return SourceFile(
        path=str(path.resolve()), sha256=digest, copy_path=rel, extends=[str(base) for base in extends] or None
    )


def journaled_spec(run_dir: Path, events: Sequence[JournalEvent]) -> WorkflowSpec | None:
    """The merged workflow the latest pass of the run of `events` (`latest_pass`) started with, from
    the copy in its run directory; None for a run of a workflow without `extends`, whose resume reads
    the file.

    Raises:
        RuntimeError: the copy is missing, is outside the run directory, no longer holds what the
            journal names or no longer validates, so the run cannot continue on the workflow it
            started with.
    """
    first = next((ev for ev in latest_pass(list(events)) if isinstance(ev, RunStartedEvent)), None)
    if first is None or first.workflow_file is None or first.workflow_file.extends is None:
        return None
    source = first.workflow_file
    copy = (run_dir / source.copy_path).resolve()
    data = copy.read_bytes() if copy.is_relative_to(run_dir.resolve()) and copy.is_file() else None
    if data is None or hashlib.sha256(data).hexdigest() != source.sha256:
        raise RuntimeError(
            f"run {run_dir.name}: the merged workflow it started with, {copy}, is missing or changed; "
            f"close the run with dop close {run_dir.name}"
        )
    try:
        return journaled_workflow_spec(data, source.extends or [])
    except ValueError as exc:
        raise RuntimeError(
            f"run {run_dir.name}: the merged workflow it started with no longer loads: {exc}; "
            f"close the run with dop close {run_dir.name}"
        ) from exc


def unfinished_extends_runs(runs_dir: Path, workflow_path: Path) -> list[tuple[EventJournal, RunState]]:
    """The runs `dop resume` looks after (interrupted runs and failed wave runs) that started from
    `workflow_path` with `extends`, newest first. Unit runs are left out: their wave run continues
    them."""
    target = str(workflow_path.resolve())
    found: list[tuple[EventJournal, RunState]] = []
    for journal in reversed(list_run_journals(runs_dir)):
        state = journal.reconstruct()
        if state.wave_run is not None or not awaits_resume(state):
            continue
        if extends_run_file(journal.read_events()) == target:
            found.append((journal, state))
    return found


def overtaken_unit_runs(runs_dir: Path, workflow_path: Path) -> list[tuple[EventJournal, RunState]]:
    """The interrupted unit runs started from `workflow_path` with `extends` that no wave continues,
    as other runs completed what they had left to do (`run_hold`), oldest first. Each stays open
    until `dop close`."""
    target = str(workflow_path.resolve())
    found: list[tuple[EventJournal, RunState]] = []
    for journal in list_run_journals(runs_dir):
        state = journal.reconstruct()
        if state.wave_run is None or state.status != "interrupted":
            continue
        if extends_run_file(journal.read_events()) != target:
            continue
        if run_hold(runs_dir, journal, resume=True) is not None:
            found.append((journal, state))
    return found


def _runs_with_settings(
    runs_dir: Path, workflow_path: Path, *, wave: bool, waiting: bool
) -> Iterator[EventJournal]:
    """The runs `dop resume` reads settings from, newest first: the wave runs (`wave`) or the runs
    outside a wave of `workflow_path` (`unfinished_extends_runs`) that it may continue
    (`run_hold`). With `waiting`, a run that waits for a wave run counts too: the resume continues
    it when the wave run ends without overtaking it."""
    for journal, state in unfinished_extends_runs(runs_dir, workflow_path):
        if (state.wave_units is not None) != wave:
            continue
        hold = run_hold(runs_dir, journal, resume=True)
        if hold is None or (waiting and not hold.overtaken):
            yield journal


def unfinished_merged_workflow(
    runs_dir: Path, workflow_path: Path, *, wave: bool, waiting: bool = False
) -> tuple[str, WorkflowSpec] | None:
    """The id and merged workflow that `dop resume` reads the settings of its wave run from
    (`wave`), or those of its runs outside a wave: of the latest such run (`_runs_with_settings`,
    which `waiting` widens) whose copy loads. A run whose copy does not load is left to the engine
    to report. None when there is no such run.

    Raises:
        RuntimeError: no copy of such a run loads (`journaled_spec`).
    """
    damaged: RuntimeError | None = None
    for journal in _runs_with_settings(runs_dir, workflow_path, wave=wave, waiting=waiting):
        try:
            spec = journaled_spec(journal.run_dir, journal.read_events())
        except RuntimeError as exc:
            damaged = damaged or exc
            continue
        if spec is not None:
            return journal.run_id, spec
    if damaged is not None:
        raise damaged
    return None


def resumed_workflows(runs_dir: Path, workflow_path: Path, spec: WorkflowSpec) -> list[WorkflowSpec]:
    """The workflow of every run outside a wave that `dop resume` of `workflow_path` continues, now
    or once the wave run it waits for ends: its merged workflow, else `spec`, the one the resume
    loaded. The resume continues the newest run of each task that may be continued
    (`resumable_runs`), unless another process runs it. A copy that does not load is left to the
    engine to report."""
    newest: dict[str, EventJournal] = {}
    for journal, state in resumable_runs(
        runs_dir, workflow=spec.name, workflow_path=workflow_path, resume=True, waiting=True
    ):
        if state.only_task:
            newest.setdefault(state.only_task, journal)
    found: list[WorkflowSpec] = []
    for journal in newest.values():
        if not run_owned(runs_dir, journal.run_id):
            with contextlib.suppress(RuntimeError):
                found.append(journaled_spec(journal.run_dir, journal.read_events()) or spec)
    return found


def runs_left_to_resume(runs_dir: Path, workflow_path: Path, *, name: str, is_wave: bool) -> list[str]:
    """Ids of the unfinished runs started from `workflow_path` with `extends` that `dop run` leaves
    to `dop resume`, oldest first: the file, which now declares `name` and a pool or not
    (`is_wave`), no longer has the name or mode they started with. A wave run of a file that still
    has a pool is left out, as `dop run` continues it or refuses to start a wave beside it, and so
    is a run another process runs now or another run overtook (`run_hold`)."""
    left = [
        journal.run_id
        for journal, state in unfinished_extends_runs(runs_dir, workflow_path)
        if (not is_wave if state.wave_units is not None else is_wave or state.workflow != name)
        and not run_owned(runs_dir, journal.run_id)
        and run_hold(runs_dir, journal, resume=False) is None
    ]
    return left[::-1]


def _file_sha256(path: Path) -> str | None:
    """sha256 of the file at `path`, None when it cannot be read."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _journal_source_changes(
    journal: EventJournal,
    *,
    workflow_file: SourceFile | None,
    workflow_path: Path | None,
    policy_file: SourceFile | None,
    policy_path: Path | None,
) -> None:
    """Journal `workflow_changed` and `policy_changed` when a file on disk differs from what the
    engine parsed. Information, not a branch: the run goes on with what the engine parsed."""
    if workflow_file is not None and workflow_path is not None:
        source = current_source(workflow_path)
        on_disk = hashlib.sha256(source).hexdigest() if source is not None else None
        if on_disk != workflow_file.sha256:
            journal.append(
                WorkflowChangedEvent(
                    path=workflow_file.path, parsed_sha256=workflow_file.sha256, file_sha256=on_disk
                )
            )
    if policy_file is not None and policy_path is not None:
        on_disk = _file_sha256(policy_path)
        if on_disk != policy_file.sha256:
            journal.append(
                PolicyChangedEvent(path=policy_file.path, parsed_sha256=policy_file.sha256, file_sha256=on_disk)
            )


def _git(cwd: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def code_checkout(module_file: Path) -> tuple[str | None, bool | None]:
    """The commit of the git checkout `module_file` was imported from, and whether that checkout
    has uncommitted changes (untracked files count). `(None, None)` when git does not track
    `module_file`, as for a dopflow installed into a virtualenv inside some other repository."""
    where = module_file.resolve().parent
    if _git(where, "ls-files", "--error-unmatch", module_file.name) is None:
        return None, None
    head = _git(where, "rev-parse", "HEAD")
    if head is None:
        return None, None
    status = _git(where, "status", "--porcelain")
    return head.strip(), (bool(status.strip()) if status is not None else None)


@functools.cache
def _running_code_checkout() -> tuple[str | None, bool | None]:
    """`code_checkout` of the running dopflow package, read once per process: the code that runs
    is the code imported at start, whatever the checkout holds later."""
    return code_checkout(Path(__file__))


def _task_as_read(task: Task) -> TaskAsRead:
    """The task text a run is given: title, description, criteria, definition of done, notes, and its meta."""
    return TaskAsRead(
        id=task.id,
        title=task.title,
        description=task.description,
        criteria=[item.text for item in task.criteria],
        definition_of_done=[item.text for item in task.dod],
        notes=task.meta.get("notes"),
        meta=task.meta,
    )


def _output_dir(run_dir: Path, nid: str, task_id: str, attempt: int) -> Path:
    """Output directory of one node attempt: one sanitized name directly under `<run>/outputs`.

    The task id comes from the board, so it is sanitized too; the directory is wiped before a
    fresh attempt and must never resolve outside the run directory.
    """
    return run_dir / "outputs" / _safe_filename(f"{nid}-{task_id}-{attempt}")


def _os_temp_root(exclude: Sequence[Path | None] = ()) -> Path:
    """OS temp directory outside every directory in `exclude`.

    Uses `tempfile.gettempdir()` when it lies outside `exclude`; if an inherited `TMPDIR` points
    inside the workspace or run tree, falls back to the platform default temp directory (`/tmp` on
    POSIX) so node scratch files never land inside the project tree.
    """
    roots = [p.resolve() for p in exclude if p is not None]
    candidate = Path(tempfile.gettempdir()).resolve()
    if not any(candidate == r or candidate.is_relative_to(r) for r in roots):
        return candidate
    for fallback in ("/tmp", "/var/tmp"):
        fb = Path(fallback)
        if fb.is_dir() and os.access(fb, os.W_OK):
            resolved = fb.resolve()
            if not any(resolved == r or resolved.is_relative_to(r) for r in roots):
                return resolved
    return candidate


@contextlib.contextmanager
def _node_tmp_dir(
    run_id: str,
    nid: str,
    attempt: int,
    *,
    exclude: Sequence[Path | None] = (),
) -> Iterator[Path]:
    """Private scratch directory of one node attempt under the OS temp directory,
    `<tempdir>/dopflow/<run-id>/<flow>_<node>-<attempt>`.

    Created before the node starts and removed when the node ends (including on error or
    cancellation); its parent `<run-id>` directory is removed too when empty.
    """
    root = _os_temp_root(exclude)
    path = root / "dopflow" / _safe_filename(run_id) / f"{_safe_filename(nid)}-{attempt}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
        with contextlib.suppress(OSError):
            path.parent.rmdir()
