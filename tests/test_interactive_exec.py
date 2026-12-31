"""An exec module with `interactive: true` gets `dop run`'s terminal when one is attached, and runs
with stdin closed otherwise; `node_started` records which of the two happened."""

import asyncio
import contextlib
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from waits import BOUND_S, until

from dopflow import processes
from dopflow.cli import _until_signal
from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.journal import EventJournal, NodeFailedEvent, NodeSkippedEvent, NodeStartedEvent
from dopflow.processes import end_process
from dopflow.schema import ModuleSpec, WorkflowSpec
from dopflow.terminal import Terminal
from dopflow.testing import FakeWorkspaceProvider


def _workflow(interactive: bool = True, on_detached: str = "run") -> WorkflowSpec:
    ask: dict[str, Any] = {"type": "exec", "cmd": "merge-first", "interactive": interactive}
    if on_detached != "run":
        ask["on_detached"] = on_detached
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "interactive-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "ask": ask,
                "gate": {"type": "exec", "cmd": "pytest"},
            },
            "flows": {"build": [{"use": "ask"}, {"use": "gate"}]},
        }
    )


def _run(tmp_path: Path, *, terminal: bool, interactive: bool = True) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        calls.append((cmd, kwargs))
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: terminal),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    return outcome, calls


def _stdin_of(outcome: Any) -> dict[str, str | None]:
    events = EventJournal(outcome.events_path.parent).read_events()
    return {e.node_id: e.stdin for e in events if isinstance(e, NodeStartedEvent)}


def test_interactive_exec_gets_the_terminal_when_dop_run_is_attached_to_one(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, terminal=True)
    assert calls == [("merge-first", {"interactive": True}), ("pytest", {})]
    assert _stdin_of(outcome) == {"build/ask": "terminal", "build/gate": None}


def test_interactive_exec_runs_with_stdin_closed_without_a_terminal(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, terminal=False)
    assert calls == [("merge-first", {}), ("pytest", {})]
    assert _stdin_of(outcome) == {"build/ask": "closed", "build/gate": None}


def test_a_plain_exec_never_gets_the_terminal(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, terminal=True, interactive=False)
    assert calls == [("merge-first", {}), ("pytest", {})]
    assert _stdin_of(outcome) == {"build/ask": None, "build/gate": None}


def test_default_runner_hands_an_interactive_command_its_own_streams(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"y\n")
    os.close(write_fd)
    saved = os.dup(0)
    os.dup2(read_fd, 0)
    try:
        res = asyncio.run(default_exec_runner('read a && echo "got $a"', tmp_path, {}, interactive=True))
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(read_fd)
    assert res == ExecResult(0)
    assert "got y" in capfd.readouterr().out


def test_default_runner_closes_stdin_of_a_command(tmp_path: Path) -> None:
    res = asyncio.run(default_exec_runner('read a || echo "eof"', tmp_path, {}))
    assert res.returncode == 0
    assert res.stdout == "eof\n"


def test_only_an_exec_module_without_outputs_may_be_interactive() -> None:
    with pytest.raises(ValidationError, match="only an exec module"):
        ModuleSpec.model_validate({"type": "agent", "prompt": "p.md", "interactive": True})
    with pytest.raises(ValidationError, match="declares no outputs"):
        ModuleSpec.model_validate({"type": "exec", "cmd": "x", "interactive": True, "outputs": ["a"]})


def test_log_lines_wait_while_an_interactive_command_has_the_terminal(tmp_path: Path) -> None:
    printed: list[str] = []
    seen_while_asking: list[list[str]] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        if kwargs.get("interactive"):
            # another lane's event while the command waits for an answer
            engine.on_journal_event(NodeStartedEvent(node_id="other/node", flow="other", step_id="node", node_type="exec"))
            seen_while_asking.append(list(printed))
        return ExecResult(0)

    def printer(ev: Any) -> None:
        printed.append(f"{ev.event} {getattr(ev, 'node_id', '')}".strip())

    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: True),
        on_journal_event=printer,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error

    # the prompt's own node_started is out before the command starts; nothing follows it until it ends
    assert seen_while_asking[0][-1] == "node_started build/ask"
    held = printed.index("node_started other/node")
    assert printed[held - 1] == "node_started build/ask"
    assert printed[held + 1] == "node_completed build/ask"


def test_without_a_terminal_log_lines_are_not_held_back(tmp_path: Path) -> None:
    printed: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        if cmd == "merge-first":
            engine.on_journal_event(NodeStartedEvent(node_id="other/node", flow="other", step_id="node", node_type="exec"))
            assert printed[-1] == "node_started other/node"
        return ExecResult(0)

    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
        on_journal_event=lambda ev: printed.append(f"{ev.event} {getattr(ev, 'node_id', '')}".strip()),
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok


def test_on_detached_requires_interactive() -> None:
    with pytest.raises(ValidationError, match="on_detached requires interactive: true"):
        ModuleSpec.model_validate({"type": "exec", "cmd": "x", "on_detached": "skip"})


def test_on_detached_skip_journals_warning_and_continues(tmp_path: Path) -> None:
    calls: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        calls.append(cmd)
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive=True, on_detached="skip"),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert calls == ["pytest"]

    journal = EventJournal(outcome.events_path.parent)
    events = journal.read_events()
    skipped = [e for e in events if isinstance(e, NodeSkippedEvent)]
    assert len(skipped) == 1
    assert skipped[0].node_id == "build/ask"
    assert "on_detached: skip" in skipped[0].warning

    state = journal.reconstruct()
    assert any(isinstance(w, NodeSkippedEvent) for w in state.warning_events)
    assert state.nodes["TASK-1::build/ask"].status == "completed"
    assert state.nodes["TASK-1::build/ask"].end_kind == "skipped"


def test_on_detached_fail_fails_node_without_running_command(tmp_path: Path) -> None:
    calls: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        calls.append(cmd)
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive=True, on_detached="fail"),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert not outcome.ok
    assert calls == []
    events = EventJournal(outcome.events_path.parent).read_events()
    failed = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert len(failed) == 1
    assert failed[0].node_id == "build/ask"
    assert "on_detached: fail" in failed[0].error
    # the failure reaches the node table: node_started comes first, as for every failed node
    state = EventJournal(outcome.events_path.parent).reconstruct()
    assert state.nodes["TASK-1::build/ask"].status == "failed"
    assert "on_detached: fail" in (state.nodes["TASK-1::build/ask"].error or "")


def test_a_skip_warning_outlives_a_later_start_of_the_run(tmp_path: Path) -> None:
    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive=True, on_detached="skip"),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    journal = EventJournal(outcome.events_path.parent)
    events = journal.read_events()
    started = next(e for e in events if e.event == "run_started")
    journal.append(started.model_copy(update={"ts": started.ts}))  # a resume starts the run again
    state = journal.reconstruct()
    assert any("skipped build/ask" in w for w in state.warnings)
    assert state.node_order[0] == "TASK-1::build/ask"


def _ended(pid: int) -> bool:
    """Whether the process `pid` runs no more, asked once and at once."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True


@pytest.fixture
def command_pid(tmp_path: Path) -> Iterator[Path]:
    """The file a command writes its process id to; it is killed afterwards if it still runs."""
    path = tmp_path / "command.pid"
    yield path
    if path.exists():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(path.read_text()), signal.SIGKILL)


def _looping(pid_file: Path, ticks: Path, *, first: str = ":") -> str:
    """A command that writes its pid to `pid_file` and then appends to `ticks` until it is ended."""
    return (
        f"{first}; echo $$ > {pid_file}.tmp; mv {pid_file}.tmp {pid_file}; "
        f"while :; do echo . >> {ticks}; sleep 0.05; done"
    )


# a grace no test waits out: what ends a command at once takes less than half of it
_LONG_GRACE_S = 30.0

linux_only = pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="reads /proc")


def _program(tmp_path: Path, pid_file: Path, *, first: str = "") -> str:
    """The command line of a program of its own, which the shell runs as its child: it writes its pid
    to `pid_file` and then appends to `ticks` until it is ended."""
    path = tmp_path / "program.py"
    path.write_text(
        "import os, signal, sys, time\n"
        f"{first}\n"
        f"open({str(pid_file) + '.tmp'!r}, 'w').write(str(os.getpid()))\n"
        f"os.rename({str(pid_file) + '.tmp'!r}, {str(pid_file)!r})\n"
        "while True:\n"
        f"    open({str(tmp_path / 'ticks')!r}, 'a').write('.')\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    return shlex.join([sys.executable, str(path)])


@linux_only
@pytest.mark.parametrize(
    "shape",
    ["{program}", "true && {program}", "true; {program}", "exec {program}", "sh -c {nested}", "{program} & wait"],
    ids=["plain", "after-and", "after-semicolon", "exec", "in-a-script", "background"],
)
def test_a_cancel_ends_the_program_an_interactive_command_runs(tmp_path: Path, command_pid: Path, shape: str) -> None:
    program = _program(tmp_path, command_pid)
    script = shape.format(program=program, nested=shlex.quote(f"{program}; true"))

    async def run() -> None:
        job = asyncio.ensure_future(default_exec_runner(script, tmp_path, {}, interactive=True))
        await until(command_pid.exists, "the program of the command")
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert _ended(int(command_pid.read_text()))

    asyncio.run(run())


@linux_only
@pytest.mark.skipif(shutil.which("ps") is None, reason="runs ps")
def test_a_cancel_finds_the_program_through_ps_without_proc(
    tmp_path: Path, command_pid: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(processes, "_PROC", tmp_path / "no-proc")
    script = f"{_program(tmp_path, command_pid)}; true"

    async def run() -> None:
        job = asyncio.ensure_future(default_exec_runner(script, tmp_path, {}, interactive=True))
        await until(command_pid.exists, "the program of the command")
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert _ended(int(command_pid.read_text()))

    asyncio.run(run())


@linux_only
def test_a_cancel_leaves_a_process_whose_parent_exited(tmp_path: Path, command_pid: Path) -> None:
    left = tmp_path / "left.pid"
    script = f"sh -c 'sleep 60 & echo $! > {left}'; {_program(tmp_path, command_pid)}"

    async def run() -> None:
        job = asyncio.ensure_future(default_exec_runner(script, tmp_path, {}, interactive=True))
        await until(command_pid.exists, "the program of the command")
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job

    try:
        asyncio.run(run())
        assert not _ended(int(left.read_text()))
    finally:
        os.kill(int(left.read_text()), signal.SIGKILL)


@linux_only
def test_a_process_dopflow_may_not_signal_does_not_hold_the_cancel_open(
    tmp_path: Path, command_pid: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    script = "exec " + _program(tmp_path, command_pid)

    def refused(pid: int, sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    async def run() -> None:
        proc = await asyncio.create_subprocess_shell(script)
        await until(command_pid.exists, "the program of the command")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(os, "kill", refused)
                await asyncio.wait_for(end_process(proc, grace_s=0.2), timeout=10)
            assert proc.returncode is None
        finally:
            proc.kill()
            await proc.wait()

    with caplog.at_level(logging.WARNING, logger="dopflow.processes"):
        asyncio.run(run())
    assert f"could not end process {command_pid.read_text()} " in caplog.text


@linux_only
def test_a_cancel_ends_a_running_interactive_command(tmp_path: Path, command_pid: Path) -> None:
    script = _looping(command_pid, tmp_path / "ticks")

    async def run() -> None:
        job = asyncio.ensure_future(default_exec_runner(script, tmp_path, {}, interactive=True))
        await until(command_pid.exists, "the interactive command")
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert _ended(int(command_pid.read_text()))

    asyncio.run(run())


@linux_only
@pytest.mark.parametrize("cancels", [1, 2], ids=["cancelled", "cancelled-twice"])
def test_a_cancel_while_an_interactive_command_starts_ends_it(tmp_path: Path, command_pid: Path, cancels: int) -> None:
    script = _looping(command_pid, tmp_path / "ticks")

    async def run() -> None:
        loop = asyncio.get_running_loop()
        spawn, spawned = loop.subprocess_shell, asyncio.Event()

        async def held(*args: Any, **kwargs: Any) -> Any:
            # the command runs, and its start has not returned
            started = await spawn(*args, **kwargs)
            await spawned.wait()
            return started

        loop.subprocess_shell = held  # type: ignore[method-assign]
        job = asyncio.ensure_future(default_exec_runner(script, tmp_path, {}, interactive=True))
        await until(command_pid.exists, "the interactive command")
        for _ in range(cancels):
            job.cancel()
            await asyncio.sleep(0)
        spawned.set()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert _ended(int(command_pid.read_text()))

    asyncio.run(run())


@linux_only
def test_a_command_that_ignores_sigterm_is_killed_after_the_grace(tmp_path: Path, command_pid: Path) -> None:
    program = _program(tmp_path, command_pid, first="signal.signal(signal.SIGTERM, signal.SIG_IGN)")
    script = f"trap '' TERM; {program}; true"

    async def run() -> int:
        proc = await asyncio.create_subprocess_shell(script)
        await until(command_pid.exists, "the command")
        await asyncio.wait_for(end_process(proc, grace_s=0.2), timeout=BOUND_S)
        assert proc.returncode is not None
        assert _ended(int(command_pid.read_text()))
        return proc.returncode

    assert asyncio.run(run()) == -signal.SIGKILL


def _drain(fd: int) -> None:
    with contextlib.suppress(OSError):  # the pty's other end closed
        while os.read(fd, 65536):
            pass


@dataclass
class _DopOnATerminal:
    """A `dop run` of one interactive module on a pty of its own."""

    tmp_path: Path
    primary: int
    shell: subprocess.Popen[bytes]

    @property
    def runs(self) -> Path:
        return self.tmp_path / "runs"

    def press_ctrl_c(self) -> None:
        os.write(self.primary, b"\x03")

    def exit_status(self) -> int:
        """The exit status of `dop run`, once it has one."""
        status = self.tmp_path / "status"
        asyncio.run(until(status.exists, "dop run to exit"))
        return int(status.read_text())


@contextlib.contextmanager
def _dop_run_on_a_terminal(
    tmp_path: Path, cmd: str, *, mode: str = "only", grace_s: float | None = None
) -> Iterator[_DopOnATerminal]:
    """Run `cmd` as the interactive module of `dop run`, in `mode` `only` (one task), `scheduler` or
    `wave` (a pool); `grace_s` replaces the grace of a process dopflow ends."""
    pty = pytest.importorskip("pty")
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "base"]):
        subprocess.run([*git, *args], check=True, capture_output=True)
    workflow = tmp_path / "workflow.yaml"
    module = {"type": "exec", "cmd": cmd, "interactive": True}
    spec: dict[str, Any] = {
        "name": "interactive-cancel",
        "entry": "build",
        "tasks": {"provider": "yaml"},
        "modules": {"ask": module},
        "flows": {"build": [{"use": "ask"}]},
    }
    if mode == "wave":
        spec["entry"], spec["scheduler"] = "main", {"land": "land"}
        spec["modules"]["merge"] = {"type": "exec", "cmd": "true"}
        spec["flows"]["main"] = [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "build"}]
        spec["flows"]["land"] = [{"use": "merge"}]
    workflow.write_text(yaml.safe_dump(spec), encoding="utf-8")
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump({"accounts": {"acct": {"harness": "claude"}}}), encoding="utf-8")
    interpreter = [sys.executable, "-P", "-m", "dopflow"]
    if grace_s is not None:
        patched = f"import dopflow.processes as p; p.GRACE_S = {grace_s}; from dopflow.cli import app; app()"
        interpreter = [sys.executable, "-P", "-c", patched]
    dop = [*interpreter, "run", str(workflow), "--tasks", str(tasks), *(["--only", "T-1"] if mode == "only" else [])]
    dop += ["--repo", str(repo), "--runs-dir", str(tmp_path / "runs"), "--policy", str(policy)]
    # the shell that starts dop shares its process group, notes every signal it receives and stays, as an
    # operator's shell does: the end of the session's leader would hang up whatever still runs
    signalled, status, release = (tmp_path / n for n in ("signalled", "status", "release"))
    script = (
        f"trap 'echo signal >> {signalled}' INT TERM HUP; {shlex.join(dop)}; echo $? > {status}.tmp; "
        f"mv {status}.tmp {status}; while [ ! -e {release} ]; do sleep 0.05; done"
    )

    primary, secondary = pty.openpty()
    # a session leader takes the terminal it opens as its controlling one
    script = f"exec <>{os.ttyname(secondary)} >&0 2>&0; {script}"
    # a suite run as a background job or under nohup inherits ignored signals, which a terminal's shell
    # does not
    inherited = {
        signal.SIGINT: signal.signal(signal.SIGINT, signal.default_int_handler),
        signal.SIGQUIT: signal.signal(signal.SIGQUIT, signal.SIG_DFL),
        signal.SIGHUP: signal.signal(signal.SIGHUP, signal.SIG_DFL),
    }
    try:
        shell = subprocess.Popen(["/bin/sh", "-c", script], cwd=tmp_path, start_new_session=True)
    finally:
        for sig, handler in inherited.items():
            signal.signal(sig, handler)
    reader = threading.Thread(target=_drain, args=(primary,), daemon=True)
    reader.start()
    try:
        ticks = tmp_path / "ticks"
        asyncio.run(until(lambda: ticks.exists() or status.exists() or shell.poll() is not None, "the command"))
        os.close(secondary)  # the shell holds it now, so the primary end reads its end with the last process
        secondary = -1
        assert shell.poll() is None and not status.exists(), "dop run ended before the cancel"
        yield _DopOnATerminal(tmp_path, primary, shell)
        release.touch()
        shell.wait(timeout=BOUND_S)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(shell.pid, signal.SIGKILL)
        shell.wait()
        if secondary >= 0:
            os.close(secondary)
        reader.join(timeout=BOUND_S)
        os.close(primary)


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize("how", ["stop-now", "sigterm", "sighup"])
def test_a_cancelled_dop_run_on_a_terminal_ends_its_interactive_command(
    tmp_path: Path, command_pid: Path, how: str
) -> None:
    dop_pid = tmp_path / "dop.pid"
    # dop is the parent of the command's shell; the handler tells dopflow's SIGTERM from any other end
    terminated = tmp_path / "terminated"
    note = f"lambda *_: (open({str(terminated)!r}, 'w').close(), os._exit(0))"
    cmd = f"echo $PPID > {dop_pid}; {_program(tmp_path, command_pid, first=f'signal.signal(signal.SIGTERM, {note})')}"

    with _dop_run_on_a_terminal(tmp_path, cmd, mode="scheduler", grace_s=_LONG_GRACE_S) as dop:
        sent = time.monotonic()
        if how == "stop-now":
            stop = [sys.executable, "-P", "-m", "dopflow", "stop", "--now", "--runs-dir", str(dop.runs)]
            subprocess.run(stop, check=True, cwd=tmp_path, capture_output=True, timeout=BOUND_S)
        else:
            os.kill(int(dop_pid.read_text()), signal.SIGTERM if how == "sigterm" else signal.SIGHUP)
        dop.exit_status()
        assert time.monotonic() - sent < _LONG_GRACE_S / 2
        assert _ended(int(command_pid.read_text()))
        assert terminated.exists()

    assert not (tmp_path / "signalled").exists()
    events = [json.loads(line) for line in next(dop.runs.glob("*/events.jsonl")).read_text().splitlines()]
    (started,) = [e for e in events if e["event"] == "node_started"]
    assert started["stdin"] == "terminal"


def _cleaning_program(tmp_path: Path, pid_file: Path, *, ctrl_cs: int = 1) -> str:
    """The command line of a program that handles SIGINT and has no SIGTERM handler: the Ctrl-C number
    `ctrl_cs` starts a clean-up of 1 s, after which it logs `cleaned` and exits."""
    path = tmp_path / "clean.py"
    path.write_text(
        "import os, signal, time\n"
        f"def log(word): open({str(tmp_path / 'log')!r}, 'a').write(word + ' ')\n"
        "seen = 0\n"
        "def interrupted(*_):\n"
        "    global seen\n"
        "    seen += 1\n"
        "    log('sigint')\n"
        # a handler, not KeyboardInterrupt: the next Ctrl-C may arrive at any instruction
        "signal.signal(signal.SIGINT, interrupted)\n"
        f"open({str(pid_file) + '.tmp'!r}, 'w').write(str(os.getpid()))\n"
        f"os.rename({str(pid_file) + '.tmp'!r}, {str(pid_file)!r})\n"
        f"while seen < {ctrl_cs}:\n"
        f"    open({str(tmp_path / 'ticks')!r}, 'a').write('.')\n"
        "    time.sleep(0.05)\n"
        "time.sleep(1)\n"
        "log('cleaned')\n",
        encoding="utf-8",
    )
    return shlex.join([sys.executable, str(path)])


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize("shape", ["{program}", "true && {program}", "{program}; true"], ids=["plain", "after", "before"])
def test_a_command_cleans_up_after_a_ctrl_c_and_dop_exits_after_it(
    tmp_path: Path, command_pid: Path, shape: str
) -> None:
    with _dop_run_on_a_terminal(tmp_path, shape.format(program=_cleaning_program(tmp_path, command_pid))) as dop:
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert (tmp_path / "log").read_text() == "sigint cleaned "
        assert _ended(int(command_pid.read_text()))


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize("mode", ["scheduler", "wave"])
def test_a_command_cleans_up_after_the_second_ctrl_c(tmp_path: Path, command_pid: Path, mode: str) -> None:
    program = _cleaning_program(tmp_path, command_pid, ctrl_cs=2)
    with _dop_run_on_a_terminal(tmp_path, program, mode=mode) as dop:
        dop.press_ctrl_c()
        log, stops = tmp_path / "log", dop.runs / "stops.jsonl"
        asyncio.run(until(lambda: log.exists() and stops.exists(), "the soft stop"))
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert log.read_text() == "sigint sigint cleaned "
        assert _ended(int(command_pid.read_text()))


_NOT_DUMPABLE = "import ctypes, time; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); time.sleep(300)"


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize(
    ("shell", "started"),
    [
        ("sh", "sleep 300"),
        ("sh", "sleep 300 | sleep 300"),
        # bash leaves the terminal as stdin of the first process of a `&` pipeline
        ("bash", "sleep 300 | tee server.log >/dev/null"),
        ("bash", "{ cd / && sleep 300; } 2>&1 | cat >/dev/null"),
        ("bash", "{ cd / && sleep 300 >/dev/null; true; } | cat >/dev/null"),
        # not `sleep`, which opens /dev/null in place of a closed stdin
        ("sh", shlex.join([sys.executable, "-c", "import time; time.sleep(300)"]) + " <&-"),
        # its open files are closed to another process of the same user
        ("sh", shlex.join([sys.executable, "-c", _NOT_DUMPABLE])),
    ],
    ids=[
        "program",
        "pipeline",
        "bash-pipeline",
        "bash-compound-pipeline",
        "bash-compound-pipeline-redirected",
        "closed-stdin",
        "not-dumpable",
    ],
)
def test_a_background_job_does_not_hold_dop_after_the_command_has_cleaned_up(
    tmp_path: Path, command_pid: Path, shell: str, started: str
) -> None:
    job, script = tmp_path / "job.pid", tmp_path / "run.sh"
    # the sleep lets the job set itself up before the Ctrl-C
    script.write_text(
        f"{started} & echo $! > {job}\nsleep 0.3\n{_cleaning_program(tmp_path, command_pid)}\n", encoding="utf-8"
    )
    with _dop_run_on_a_terminal(tmp_path, shlex.join([shell, str(script)]), grace_s=_LONG_GRACE_S) as dop:
        pressed = time.monotonic()
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert time.monotonic() - pressed < _LONG_GRACE_S / 2
        assert (tmp_path / "log").read_text() == "sigint cleaned "
        assert _ended(int(job.read_text()))


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
def test_a_clean_up_that_ignores_further_ctrl_cs_finishes_after_its_parent_exited(
    tmp_path: Path, command_pid: Path
) -> None:
    log, child, parent = tmp_path / "log", tmp_path / "child.py", tmp_path / "parent.py"
    child.write_text(
        "import os, signal, time\n"
        f"def log(word):\n    with open({str(log)!r}, 'a') as f: f.write(word + ' ')\n"
        "def clean(*_):\n"
        "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "    log('sigint')\n"
        "    time.sleep(1.5)\n"
        "    log('cleaned')\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGINT, clean)\n"
        f"open({str(command_pid) + '.tmp'!r}, 'w').write(str(os.getpid()))\n"
        f"os.rename({str(command_pid) + '.tmp'!r}, {str(command_pid)!r})\n"
        "while True:\n"
        f"    open({str(tmp_path / 'ticks')!r}, 'a').write('.')\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    # exits on the Ctrl-C while its child still cleans up, and the command's shell with it
    parent.write_text(
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGINT, lambda *_: (time.sleep(0.5), os._exit(0)))\n"
        f"subprocess.Popen([sys.executable, {str(child)!r}])\n"
        "while True:\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    with _dop_run_on_a_terminal(tmp_path, shlex.join([sys.executable, str(parent)])) as dop:
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert log.read_text() == "sigint cleaned "
        assert _ended(int(command_pid.read_text()))


def _launcher(tmp_path: Path, child: list[str], *, stdin: str = "None") -> str:
    """The command line of a program that starts `child` and exits 0.5 s after a Ctrl-C, without
    waiting for it, and the command's shell with it."""
    path = tmp_path / "parent.py"
    path.write_text(
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGINT, lambda *_: (time.sleep(0.5), os._exit(0)))\n"
        f"subprocess.Popen({child!r}, stdin={stdin})\n"
        "while True:\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    return shlex.join([sys.executable, str(path)])


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize(
    ("delay_s", "stdin"),
    [(0, "None"), (0.5, "None"), (0, "subprocess.DEVNULL"), (0.5, "subprocess.DEVNULL")],
    ids=["at-once", "later", "at-once-without-a-terminal", "later-without-a-terminal"],
)
def test_a_clean_up_that_calls_system_finishes_after_its_parent_exited(
    tmp_path: Path, command_pid: Path, delay_s: float, stdin: str
) -> None:
    log, child = tmp_path / "log", tmp_path / "child.py"
    child.write_text(
        "import os, signal, time\n"
        f"def log(word):\n    with open({str(log)!r}, 'a') as f: f.write(word + ' ')\n"
        "def clean(*_):\n"
        "    log('sigint')\n"
        f"    time.sleep({delay_s})\n"
        # system() ignores SIGINT and SIGQUIT in the caller while the command runs
        "    os.system('sleep 1.5')\n"
        "    log('cleaned')\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGINT, clean)\n"
        f"open({str(command_pid) + '.tmp'!r}, 'w').write(str(os.getpid()))\n"
        f"os.rename({str(command_pid) + '.tmp'!r}, {str(command_pid)!r})\n"
        "while True:\n"
        f"    open({str(tmp_path / 'ticks')!r}, 'a').write('.')\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    cmd = _launcher(tmp_path, [sys.executable, str(child)], stdin=stdin)
    with _dop_run_on_a_terminal(tmp_path, cmd) as dop:
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert log.read_text() == "sigint cleaned "
        assert _ended(int(command_pid.read_text()))


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize("on_worker", [False, True], ids=["main-thread", "worker-thread"])
def test_a_program_in_a_system_call_at_the_ctrl_c_finishes_without_a_terminal(
    tmp_path: Path, command_pid: Path, on_worker: bool
) -> None:
    log, child = tmp_path / "log", tmp_path / "child.py"
    # system() ignores SIGINT and SIGQUIT in the program, and its shell gets them as they were before
    work = f"trap 'sleep 1; exit' INT; while :; do printf . >> {shlex.quote(str(tmp_path / 'ticks'))}; sleep 0.05; done"
    body = (
        f"    await asyncio.to_thread(os.system, {work!r})\n"
        "    time.sleep(0.5)\n"
        f"    open({str(log)!r}, 'a').write('cleaned')\n"
    )
    run_call = f"async def main():\n{body}asyncio.run(main())\n" if on_worker else (
        f"os.system({work!r})\ntime.sleep(0.5)\nopen({str(log)!r}, 'a').write('cleaned')\n"
    )
    child.write_text(
        "import asyncio, os, time\n"
        f"open({str(command_pid) + '.tmp'!r}, 'w').write(str(os.getpid()))\n"
        f"os.rename({str(command_pid) + '.tmp'!r}, {str(command_pid)!r})\n"
        + run_call,
        encoding="utf-8",
    )
    cmd = _launcher(tmp_path, [sys.executable, str(child)], stdin="subprocess.DEVNULL")
    with _dop_run_on_a_terminal(tmp_path, cmd) as dop:
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert log.read_text() == "cleaned"
        assert _ended(int(command_pid.read_text()))


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize(
    "stdin_arg",
    ["", "stdin=subprocess.DEVNULL, "],
    ids=["terminal", "without-a-terminal"],
)
def test_a_program_in_a_system_call_piped_to_a_signal_ignoring_sibling_finishes(
    tmp_path: Path, command_pid: Path, stdin_arg: str
) -> None:
    log, child, parent = tmp_path / "log", tmp_path / "child.py", tmp_path / "parent.py"
    work = f"trap 'sleep 1; exit' INT; while :; do printf . >> {shlex.quote(str(tmp_path / 'ticks'))}; sleep 0.05; done"
    child.write_text(
        "import os, time\n"
        f"open({str(command_pid) + '.tmp'!r}, 'w').write(str(os.getpid()))\n"
        f"os.rename({str(command_pid) + '.tmp'!r}, {str(command_pid)!r})\n"
        f"os.system({work!r})\n"
        "time.sleep(0.5)\n"
        f"open({str(log)!r}, 'a').write('cleaned')\n",
        encoding="utf-8",
    )
    parent.write_text(
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGINT, lambda *_: (time.sleep(0.5), os._exit(0)))\n"
        "r, w = os.pipe()\n"
        "subprocess.Popen(['/bin/sh', '-c', \"trap '' INT QUIT; exec cat >/dev/null\"], stdin=r, close_fds=True)\n"
        f"subprocess.Popen([sys.executable, {str(child)!r}], {stdin_arg}stdout=w, close_fds=True)\n"
        "os.close(r)\n"
        "os.close(w)\n"
        "while True:\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    with _dop_run_on_a_terminal(tmp_path, shlex.join([sys.executable, str(parent)])) as dop:
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert log.read_text() == "cleaned"
        assert _ended(int(command_pid.read_text()))


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize(
    ("shell", "shape"),
    [
        ("sh", "while :; do {server}; sleep 1; done"),
        ("bash", "while :; do {server}; sleep 1; done"),
        (".bash-wrapped", "while :; do {server}; sleep 1; done"),
        ("bash", "{{ {server}; sleep 300; }}"),
        ("sh", "{{ {server} & sleep 300; }}"),
    ],
    ids=[
        "sh-restart-loop",
        "bash-restart-loop",
        "wrapped-bash-restart-loop",
        "bash-compound-sequence",
        "sh-compound-background",
    ],
)
def test_a_shell_background_job_running_a_sigint_handler_does_not_hold_dop(
    tmp_path: Path, command_pid: Path, shell: str, shape: str
) -> None:
    if shell == ".bash-wrapped":
        bash = shutil.which("bash")
        assert bash is not None
        wrapped = tmp_path / ".bash-wrapped"
        shutil.copy2(bash, wrapped)
        shell = str(wrapped)
    server, ready = tmp_path / "server.py", tmp_path / "server.ready"
    server.write_text(
        "import os, signal, time\n"
        "signal.signal(signal.SIGINT, lambda *_: (time.sleep(0.4), os._exit(0)))\n"
        f"open({str(ready)!r}, 'w').close()\n"
        "time.sleep(300)\n",
        encoding="utf-8",
    )
    job, script = tmp_path / "job.pid", tmp_path / "run.sh"
    started = shape.format(server=shlex.join([sys.executable, str(server)]))
    script.write_text(
        f"{started} & echo $! > {job}\n"
        f"while [ ! -e {shlex.quote(str(ready))} ]; do sleep 0.02; done\n"
        f"{_cleaning_program(tmp_path, command_pid)}\n",
        encoding="utf-8",
    )
    with _dop_run_on_a_terminal(tmp_path, shlex.join([shell, str(script)]), grace_s=_LONG_GRACE_S) as dop:
        pressed = time.monotonic()
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert time.monotonic() - pressed < _LONG_GRACE_S / 2
        assert (tmp_path / "log").read_text() == "sigint cleaned "
        assert _ended(int(job.read_text()))


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize(
    "logged",
    [False, True, "in-child", "fd3"],
    ids=["plain", "exec-tee", "child-exec-tee", "fd3-exec-tee"],
)
def test_a_shell_trap_that_ignores_the_signals_finishes_after_its_parent_exited(
    tmp_path: Path, command_pid: Path, logged: bool | str
) -> None:
    log, child = tmp_path / "log", tmp_path / "child.sh"
    quoted = {name: shlex.quote(str(path)) for name, path in [("log", log), ("pid", command_pid)]}
    redirect = f"exec > >(tee {shlex.quote(str(tmp_path / 'out.log'))}) 2>&1\n" if logged == "in-child" else ""
    child.write_text(
        redirect
        + f"""clean() {{ trap '' INT QUIT; printf 'sigint ' >> {quoted["log"]}; sleep 1.5; """
        f"""printf 'cleaned ' >> {quoted["log"]}; exit; }}\n"""
        "trap clean INT\n"
        f"echo $$ > {quoted['pid']}.tmp; mv {quoted['pid']}.tmp {quoted['pid']}\n"
        f"while :; do printf . >> {shlex.quote(str(tmp_path / 'ticks'))}; sleep 0.05; done\n",
        encoding="utf-8",
    )
    child_shell = "bash" if logged == "in-child" else "/bin/sh"
    if logged == "fd3":
        parent = tmp_path / "parent.py"
        parent.write_text(
            "import os, signal, subprocess, time\n"
            "signal.signal(signal.SIGINT, lambda *_: (time.sleep(0.5), os._exit(0)))\n"
            f"subprocess.Popen(['/bin/sh', {str(child)!r}], stdout=3, stderr=3)\n"
            "while True:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        run_sh = tmp_path / "run.sh"
        out = shlex.quote(str(tmp_path / "out.log"))
        run_sh.write_text(
            f"exec 3> >(tee {out} >/dev/null)\nexec {shlex.join([sys.executable, str(parent)])}\n",
            encoding="utf-8",
        )
        cmd = shlex.join(["bash", str(run_sh)])
    else:
        cmd = _launcher(tmp_path, [child_shell, str(child)])
        if logged is True:
            run_sh = tmp_path / "run.sh"
            run_sh.write_text(
                f"exec > >(tee {shlex.quote(str(tmp_path / 'out.log'))}) 2>&1\n{cmd}\n", encoding="utf-8"
            )
            cmd = shlex.join(["bash", str(run_sh)])
    with _dop_run_on_a_terminal(tmp_path, cmd) as dop:
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        assert log.read_text() == "sigint cleaned "
        assert _ended(int(command_pid.read_text()))


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
def test_a_command_that_ignores_a_ctrl_c_is_ended_after_the_grace(tmp_path: Path, command_pid: Path) -> None:
    terminated = tmp_path / "terminated"
    ignore = (
        "signal.signal(signal.SIGINT, signal.SIG_IGN); "
        f"signal.signal(signal.SIGTERM, lambda *_: open({str(terminated)!r}, 'a').write(str(time.monotonic()) + ' '))"
    )
    grace_s = 1.0
    with _dop_run_on_a_terminal(tmp_path, _program(tmp_path, command_pid, first=ignore), grace_s=grace_s) as dop:
        pressed = time.monotonic()
        dop.press_ctrl_c()
        assert dop.exit_status() == 130
        # it outlives SIGTERM, so SIGKILL ends it a second grace later
        assert _ended(int(command_pid.read_text()))
        (term,) = [float(t) for t in terminated.read_text().split()]
        assert term - pressed >= grace_s
        assert time.monotonic() - term >= grace_s


@linux_only
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP], ids=["sigterm", "sighup"])
@pytest.mark.parametrize("after_a_ctrl_c", [False, True], ids=["alone", "after-a-ctrl-c"])
def test_sigterm_and_sighup_end_an_interactive_command_at_once(
    tmp_path: Path, command_pid: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals, after_a_ctrl_c: bool
) -> None:
    monkeypatch.setattr(processes, "GRACE_S", _LONG_GRACE_S)
    terminated = tmp_path / "terminated"
    note = f"lambda *_: (open({str(terminated)!r}, 'w').close(), os._exit(0))"
    script = _program(tmp_path, command_pid, first=f"signal.signal(signal.SIGTERM, {note})")

    async def lanes() -> None:
        # as a scheduler's lanes: a further cancel of the run does not reach them
        async with asyncio.TaskGroup() as group:
            group.create_task(default_exec_runner(script, tmp_path, {}, interactive=True))

    async def run() -> None:
        job = asyncio.ensure_future(_until_signal(lanes()))
        await until(command_pid.exists, "the program of the command")
        if after_a_ctrl_c:  # sent to dopflow alone: the program runs on through the grace
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.sleep(0.3)
            assert not job.done() and not terminated.exists()
        sent = time.monotonic()
        os.kill(os.getpid(), sig)
        assert await job is None
        # timed: a cancel at a timeout would be swallowed, and the SIGTERM comes after any grace
        assert time.monotonic() - sent < _LONG_GRACE_S / 2
        assert terminated.exists() and _ended(int(command_pid.read_text()))

    previous = signal.signal(signal.SIGHUP, signal.SIG_DFL)  # under nohup it is ignored and stays so
    try:
        asyncio.run(run())
    finally:
        signal.signal(signal.SIGHUP, previous)


@linux_only
def test_a_cancel_ends_a_program_whose_main_thread_has_exited(tmp_path: Path, command_pid: Path) -> None:
    program = _program(
        tmp_path,
        command_pid,
        first=(
            "import ctypes, threading\n"
            "def stay():\n"
            "    while open('/proc/self/stat').read().rsplit(')', 1)[1].split()[0] != 'Z':\n"
            "        time.sleep(0.01)\n"
            f"    open({str(command_pid) + '.tmp'!r}, 'w').write(str(os.getpid()))\n"
            f"    os.rename({str(command_pid) + '.tmp'!r}, {str(command_pid)!r})\n"
            "    time.sleep(600)\n"
            "threading.Thread(target=stay).start()\n"
            "ctypes.CDLL(None).pthread_exit(None)"
        ),
    )

    async def run() -> None:
        job = asyncio.ensure_future(default_exec_runner(f"{program}; true", tmp_path, {}, interactive=True))
        await until(command_pid.exists, "the end of the program's main thread")
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert len(list(Path(f"/proc/{command_pid.read_text()}/task").glob("*"))) <= 1  # no thread is left

    asyncio.run(run())
