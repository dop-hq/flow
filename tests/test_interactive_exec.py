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
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from waits import BOUND_S, until

from dopflow import processes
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


@linux_only
@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.parametrize("how", ["stop-now", "sigterm"])
def test_a_cancelled_dop_run_on_a_terminal_ends_its_interactive_command(
    tmp_path: Path, command_pid: Path, how: str
) -> None:
    pty = pytest.importorskip("pty")
    ticks, dop_pid, signalled, status = (tmp_path / n for n in ("ticks", "dop.pid", "signalled", "status"))
    # dop is the parent of the command's shell; the handler tells dopflow's SIGTERM from any other end
    terminated = tmp_path / "terminated"
    note = f"lambda *_: (open({str(terminated)!r}, 'w').close(), sys.exit())"
    cmd = f"echo $PPID > {dop_pid}; {_program(tmp_path, command_pid, first=f'signal.signal(signal.SIGTERM, {note})')}"
    workflow = tmp_path / "workflow.yaml"
    module = {"type": "exec", "cmd": cmd, "interactive": True}
    workflow.write_text(
        yaml.safe_dump(
            {
                "name": "interactive-cancel",
                "entry": "build",
                "tasks": {"provider": "yaml"},
                "modules": {"ask": module},
                "flows": {"build": [{"use": "ask"}]},
            }
        ),
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump({"accounts": {"acct": {"harness": "claude"}}}), encoding="utf-8")
    runs = tmp_path / "runs"
    dop = [sys.executable, "-P", "-m", "dopflow", "run", str(workflow), "--tasks", str(tasks)]
    dop += ["--repo", str(tmp_path), "--runs-dir", str(runs), "--policy", str(policy)]
    # the shell that starts dop shares its process group, notes every signal it receives and stays, as an
    # operator's shell does: the end of the session's leader would hang up whatever still runs
    release = tmp_path / "release"
    script = (
        f"trap 'echo signal >> {signalled}' INT TERM HUP; {shlex.join(dop)}; echo $? > {status}.tmp; "
        f"mv {status}.tmp {status}; while [ ! -e {release} ]; do sleep 0.05; done"
    )

    primary, secondary = pty.openpty()
    # a session leader takes the terminal it opens as its controlling one
    script = f"exec <>{os.ttyname(secondary)} >&0 2>&0; {script}"
    shell = subprocess.Popen(["/bin/sh", "-c", script], cwd=tmp_path, start_new_session=True)
    reader = threading.Thread(target=_drain, args=(primary,), daemon=True)
    reader.start()
    try:
        asyncio.run(until(lambda: ticks.exists() or shell.poll() is not None, "the interactive command"))
        os.close(secondary)  # the shell holds it now, so the primary end reads its end with the last process
        secondary = -1
        assert shell.poll() is None, "dop run ended before the cancel"
        if how == "sigterm":
            os.kill(int(dop_pid.read_text()), signal.SIGTERM)
        else:
            stop = [sys.executable, "-P", "-m", "dopflow", "stop", "--now", "--runs-dir", str(runs)]
            subprocess.run(stop, check=True, cwd=tmp_path, capture_output=True, timeout=BOUND_S)
        asyncio.run(until(status.exists, "dop run to exit"))
        assert _ended(int(command_pid.read_text()))
        assert terminated.exists()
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

    assert not signalled.exists()
    events = [json.loads(line) for line in next(runs.glob("*/events.jsonl")).read_text().splitlines()]
    (started,) = [e for e in events if e["event"] == "node_started"]
    assert started["stdin"] == "terminal"
