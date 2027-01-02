"""Shell completion of `dop`: the value completers and the bash, zsh, fish and pwsh protocols.

A completer reads what `dop` reads (policy, workflow, task board through its provider, run
journals) and writes, starts and asks nothing. It runs on a tab press, so it ends within about a
second, and any error, a missing or invalid file included, gives no candidates.

What a completer returns comes from boards and journals, so it is outside text. A shell inserts a
candidate into the command line, where the operator's Enter runs it: a value holding anything but
the characters of an id, a name or a route is dropped, and help text loses its control characters.

The module imports only what builds the command line; each completer imports what it reads.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import json
import os
import re
import signal
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

import typer
from typer.core import TyperGroup

from dopflow.choices import OnBusy, Prefer
from dopflow.plain_console import printable

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from dopflow.journal import EventJournal, JournalEvent, RunState
    from dopflow.protocols import Task

DEADLINE_SECONDS = 1.0
"""How long one completer may read, its imports aside, before it gives what it has by then."""
RUN_SCAN_SECONDS = 0.4
"""How long the run completers read journals; what they have read by then is what they offer."""
MAX_RUNS = 50
LARGE_JOURNAL_BYTES = 1_000_000
"""Above this size, a run completer reads only the two ends of a journal."""
JOURNAL_TAIL_BYTES = 100_000
JOURNAL_HEAD_LINES = 20
MAX_HELP = 80

# an id or a name: nothing a shell expands, splits or reads as an operator or an option
_VALUE = re.compile(r"\w[\w.,:=+@/-]*")
# a route may also name the key `*`, dopflow's own for every route
_ROUTE = re.compile(r"(\*(?==)|\w)[\w.,:=+@/-]*")
# `--intake` clauses also hold the `!` of `!=`, which no shell expands before `=`
_FILTER = re.compile(r"\w(?:[\w.,:=+@/-]|!=)*")

# set once `dopflow.completion_shells` answers; Typer's own classes may hand help text to a shell that
# evaluates it, so they get none from a completer
_OWN_SHELLS = threading.Event()

Candidates = list[tuple[str, str]]
Completer = Callable[[typer.Context, str], Candidates]
Reader = Callable[[typer.Context, str], Iterable[tuple[str, str]]]

# ------------------------------------------------------------------ guarding


class _Deadline(BaseException):
    """A completer ran out of time. No `except Exception` of an adapter swallows it."""


@contextlib.contextmanager
def _deadline(seconds: float) -> Iterator[None]:
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def expire(signum: int, frame: object) -> None:
        raise _Deadline

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def help_text(text: str) -> str:
    """`text` as the one short line a shell shows beside a candidate, without control characters."""
    return " ".join(printable(" ".join(text.split())).split())[:MAX_HELP]


def _completer(*modules: str, value: re.Pattern[str] = _VALUE) -> Callable[[Reader], Completer]:
    """Make a reader a completer: silent, bounded in time, empty on any error, and only candidates
    that match `value`. A reader that runs out of time gives what it has yielded by then.
    `modules` is what the reader imports, loaded before its time starts."""

    def wrap(read: Reader) -> Completer:
        @functools.wraps(read)
        def complete(ctx: typer.Context, incomplete: str) -> Candidates:
            found: Candidates = []
            try:
                # anything printed would reach the shell as a candidate or garble the command line
                with (
                    open(os.devnull, "w", encoding="utf-8") as null,
                    contextlib.redirect_stdout(null),
                    contextlib.redirect_stderr(null),
                ):
                    for module in modules:
                        importlib.import_module(module)
                    with _deadline(DEADLINE_SECONDS):
                        for candidate in read(ctx, incomplete):
                            found.append(candidate)
            except _Deadline:
                pass
            except (Exception, SystemExit):  # noqa: BLE001 - a tab press shows no traceback
                return []
            own = _OWN_SHELLS.is_set()
            return [(v, help_text(text) if own else "") for v, text in found if value.fullmatch(v)]

        return complete

    return wrap


# ------------------------------------------------------------------ what was typed


def _typed_path(ctx: typer.Context, name: str) -> Path | None:
    value = ctx.params.get(name)
    return Path(value).expanduser() if value else None


def _repo(ctx: typer.Context) -> Path:
    return _typed_path(ctx, "repo") or Path(".")


def _workflow(ctx: typer.Context) -> Path | None:
    """The workflow typed, as `--workflow` or as the argument of `dop run` and `dop plan`."""
    # an option still waiting for its value ends the parse before the arguments are bound
    positional = any(p.name == "workflow" and p.param_type_name == "argument" for p in ctx.command.params)
    if positional and ctx.args and not ctx.args[0].startswith("-"):
        return Path(ctx.args[0]).expanduser()
    return _typed_path(ctx, "workflow")


def _runs_dir(ctx: typer.Context) -> Path:
    from dopflow.cli import _default_runs_dir

    return _default_runs_dir(
        _typed_path(ctx, "runs_dir"), repo=_repo(ctx), policy=_typed_path(ctx, "policy")
    )


# ------------------------------------------------------------------ completers


def _board(ctx: typer.Context) -> list[Task]:
    """The tasks of the board the workflow reads."""
    from dopflow.plugins import build_task_provider
    from dopflow.schema import load_workflow

    repo = _repo(ctx)
    workflow = _workflow(ctx)
    spec = None
    if workflow is None and ctx.info_name == "add":
        # `dop wave add` reads the workflow of the running wave
        from dopflow.cli import _running_wave_pool, _wave_workflow

        with contextlib.suppress(Exception):
            journal = _running_wave_pool(_runs_dir(ctx))[0]
            workflow, spec = _wave_workflow(journal, None)
    workflow = workflow or Path("workflow.yaml")
    provider = build_task_provider(
        spec or load_workflow(workflow),
        workflow_path=workflow,
        tasks_path=_typed_path(ctx, "tasks"),
        repo=repo.resolve(),
    )
    return provider.list_tasks() if provider is not None else []


@_completer("dopflow.plugin", "dopflow.plugins", "dopflow.schema")
def task_ids(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """The tasks of the board the workflow reads, with their titles."""
    for task in _board(ctx):
        yield task.id, task.title


@_completer("dopflow.plugin", "dopflow.plugins", "dopflow.schema", "dopflow.rules", value=_FILTER)
def intake_filters(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """`--intake <field>=<value>,...`, the last clause one part at a time: the key with its operator,
    then a value the board holds for it."""
    from dopflow.rules import CANONICAL_FILTER_KEYS, filter_values, split_clause

    done, comma, clause = incomplete.rpartition(",")
    done += comma
    board = _board(ctx)

    def expressible(part: str) -> bool:
        return "," not in part and _VALUE.fullmatch(part) is not None

    parts = split_clause(clause)
    if parts is not None:
        key, op, _ = parts
        for value in sorted({v for task in board for v in filter_values(task, key)}):
            if expressible(value):
                yield f"{done}{key}{op}{value}", "value on the board"
        return
    meta = {k for task in board for k, v in task.meta.items() if v is not None and not isinstance(v, dict)}
    for key in [*CANONICAL_FILTER_KEYS, *sorted(meta.difference(CANONICAL_FILTER_KEYS))]:
        if not expressible(key) or "=" in key:
            continue
        what = "task field" if key in CANONICAL_FILTER_KEYS else "task metadata"
        if not clause.endswith("!"):
            yield f"{done}{key}=", what
        if clause.endswith("!") or clause == key:
            yield f"{done}{key}!=", what


@_completer("dopflow.journal")
def pool_units(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """The units of the running wave's open pool that have not started."""
    from dopflow.cli import _running_unit_run, _running_wave_pool

    _, sched, node_id, pool = _running_wave_pool(_runs_dir(ctx))
    for unit in pool.units:
        if unit not in pool.unit_ends and _running_unit_run(pool, sched, unit) is None:
            tasks = pool.unit_tasks.get(unit)
            yield unit, f"waiting in {node_id}" + (f": {', '.join(tasks)}" if tasks else "")


def _scheduled_runs(runs_dir: Path) -> set[str]:
    """The wave and unit runs the live scheduler of `runs_dir` names, none while none runs."""
    from dopflow.journal import read_state, scheduler_alive

    sched = read_state(runs_dir)
    if sched is None or not scheduler_alive(sched):
        return set()
    units = sched.get("units")
    running = {
        str(unit.get("run_id"))
        for unit in (units.values() if isinstance(units, dict) else [])
        if isinstance(unit, dict) and unit.get("status") == "running"
    }
    return running | {str(sched.get("wave"))}


def _run_state(journal: EventJournal) -> RunState:
    """The state of the run of `journal`. Of a large journal it folds only the events that say where
    the run stands: its first start, and the starts and ends among the last."""
    if journal.events_path.stat().st_size <= LARGE_JOURNAL_BYTES:
        return journal.reconstruct()
    from dopflow.journal import (
        RunClosedEvent,
        RunCompletedEvent,
        RunStartedEvent,
        parse_event,
        reconstruct_state,
    )

    events: list[JournalEvent] = []
    with journal.events_path.open("rb") as fh:
        # a unit run journals its board transition before its start
        for _ in range(JOURNAL_HEAD_LINES):
            line = fh.readline()
            if b'"run_started"' in line:
                first = parse_event(json.loads(line))
                if isinstance(first, RunStartedEvent):
                    events.append(first)
                    break
        fh.seek(-JOURNAL_TAIL_BYTES, os.SEEK_END)
        tail = fh.read().split(b"\n")[1:]  # the first of them is cut
    for line in tail:
        if any(mark in line for mark in (b'"run_started"', b'"run_completed"', b'"run_closed"')):
            with contextlib.suppress(ValueError):  # a torn last line
                event = parse_event(json.loads(line))
                if isinstance(event, (RunStartedEvent, RunCompletedEvent, RunClosedEvent)):
                    events.append(event)
    return reconstruct_state(events)


def _runs(ctx: typer.Context, incomplete: str, *, closable: bool = False) -> Iterator[tuple[str, str]]:
    """Run ids, newest first, with status, workflow and task. `closable` leaves out the runs `dop
    close` refuses: those that ended and those in progress."""
    from dopflow.journal import EventJournal, run_order_key
    from dopflow.ownership import run_owned

    runs_dir = _runs_dir(ctx)
    scheduled = _scheduled_runs(runs_dir)
    typed = set(ctx.params.get("run_ids") or ())
    ids = sorted(
        (p.name for p in runs_dir.iterdir() if p.name.startswith(incomplete) and p.name not in typed),
        key=run_order_key,
        reverse=True,
    )
    until = time.monotonic() + RUN_SCAN_SECONDS
    found = 0
    for run_id in ids:
        if found >= MAX_RUNS or time.monotonic() > until:
            return
        journal = EventJournal(runs_dir / run_id)
        if not journal.events_path.is_file():
            continue
        try:
            state = _run_state(journal)
        except Exception:  # noqa: BLE001, S112 - one unreadable journal hides only its own run
            continue
        wave = state.wave_units is not None
        ended = state.status in ("completed", "parked", "closed") or (state.status == "failed" and not wave)
        # a journal without an end reads as interrupted, also while its run goes on
        running = not ended and (run_id in scheduled or run_owned(runs_dir, run_id))
        if closable and (ended or running):
            continue
        status = "running" if running else state.status
        what = state.only_task or ("wave" if wave else "")
        found += 1
        yield run_id, " · ".join(p for p in (status, state.workflow, what) if p)


@_completer("dopflow.journal", "dopflow.ownership")
def run_ids(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """Every run of the runs directory."""
    return _runs(ctx, incomplete)


@_completer("dopflow.journal", "dopflow.ownership")
def closable_run_ids(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """The runs that have not ended."""
    return _runs(ctx, incomplete, closable=True)


@_completer("dopflow.harnesses")
def harnesses(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """The installed harnesses."""
    from dopflow.harnesses import available_harnesses

    for name in available_harnesses():
        yield name, "harness"


@_completer()
def preferences(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """The values of `--prefer`."""
    for value in get_args(Prefer):
        yield value, ""


@_completer()
def on_busy(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """The values of `--on-busy`."""
    for value in get_args(OnBusy):
        yield value, ""


@_completer("dopflow.schema", value=_ROUTE)
def routes(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """`--route <key>=<accounts>[:<prefer>]`, one part at a time: the key, then accounts, then the
    preference."""
    from dopflow.cli import _load_optional_policy
    from dopflow.schema import ALL_ROUTES

    policy = _load_optional_policy(_typed_path(ctx, "policy"))
    if policy is None:
        return
    key, equals, value = incomplete.partition("=")
    if not equals:
        kinds = {name.partition(":")[0] for name in policy.routes}
        for name in sorted({ALL_ROUTES, *kinds, *policy.routes}):
            yield f"{name}=", "every route" if name == ALL_ROUTES else "route"
    elif ":" in value:
        accounts = value.rpartition(":")[0]
        for prefer in get_args(Prefer):
            yield f"{key}={accounts}:{prefer}", "preference"
    else:
        chosen, comma, _ = value.rpartition(",")
        for name, account in policy.accounts.items():
            if name not in chosen.split(","):
                yield f"{key}={chosen}{comma}{name}", f"account on {account.harness}"


@_completer("dopflow.schema", value=_ROUTE)
def stop_at(ctx: typer.Context, incomplete: str) -> Iterator[tuple[str, str]]:
    """`--stop-at <account>=<window>:<percent>[,...]`, one part at a time: the account, then each
    window the value does not name yet."""
    from dopflow.cli import _load_optional_policy
    from dopflow.schema import ALL_ROUTES

    policy = _load_optional_policy(_typed_path(ctx, "policy"))
    if policy is None:
        return
    key, equals, value = incomplete.partition("=")
    if not equals:
        yield f"{ALL_ROUTES}=", "every account"
        for name, account in policy.accounts.items():
            yield f"{name}=", f"account on {account.harness}"
        return
    done, comma, _ = value.rpartition(",")
    named = {part.partition(":")[0] for part in done.split(",") if part}
    for window, text in (("5h", "5-hour window"), ("7d", "7-day window")):
        if window not in named:
            yield f"{key}={done}{comma}{window}:", text


# ------------------------------------------------------------------ wiring


def register_scripts() -> None:
    """Make `--show-completion` and `--install-completion` write dopflow's bash and zsh scripts."""
    with contextlib.suppress(Exception):  # another Typer: it writes its own scripts
        from dopflow import completion_shells

        completion_shells.register_scripts()


class CompletionGroup(TyperGroup):
    """The `dop` group, answering completion requests through `dopflow.completion_shells`."""

    def _main_shell_completion(
        self, ctx_args: MutableMapping[str, Any], prog_name: str, complete_var: str | None = None
    ) -> None:
        # Typer registers its own classes while it builds the command, so these go in afterwards
        with contextlib.suppress(Exception):  # another Typer: its own classes answer
            from dopflow import completion_shells

            completion_shells.register_shells()
            _OWN_SHELLS.set()
        super()._main_shell_completion(ctx_args, prog_name, complete_var)
