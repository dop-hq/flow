"""A node's processes end with the node: when reading a session's output raises, when a session or an
`exec` command ends and leaves processes behind, and the claude runner's odd event lines."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from waits import BOUND_S, until

from dopflow.engine import default_exec_runner
from dopflow.harnesses.base import ProcessResult, default_process_spawner
from dopflow.plugin import SessionRequest
from dopflow_claude.harness import ClaudeHarness, summarize_claude_stream


def _ended(pid: int) -> bool:
    end = time.monotonic() + BOUND_S
    while time.monotonic() < end:
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
            os.kill(pid, 0)
        except (ProcessLookupError, FileNotFoundError):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def pids(tmp_path: Path) -> Iterator[Path]:
    """The file a fake writes its process ids to; whatever still runs is killed afterwards."""
    path = tmp_path / "pids"
    yield path
    if path.exists():
        for pid in path.read_text().split():
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _pids(path: Path) -> list[int]:
    return [int(p) for p in path.read_text().split()]


@pytest.mark.parametrize("error", [OSError("disk full"), KeyError("unexpected")])
def test_an_exception_while_a_line_is_handled_ends_the_process_group(
    tmp_path: Path, pids: Path, error: Exception
) -> None:
    def on_line(line: str) -> None:
        raise error

    script = f"sleep 60 & echo $$ $! > {pids}; echo line; wait"
    with pytest.raises(type(error)):
        asyncio.run(default_process_spawner(["sh", "-c", script], cwd=tmp_path, env={}, on_line=on_line))
    assert all(_ended(p) for p in _pids(pids))


def test_an_overlong_line_ends_the_process_group(tmp_path: Path, pids: Path) -> None:
    fake = (
        "import os,subprocess,sys,time\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        "sys.stdout.write('x' * (65 * 1024 * 1024))\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(ValueError, match="limit"):
        asyncio.run(default_process_spawner([sys.executable, "-c", fake], cwd=tmp_path, env={}))
    assert all(_ended(p) for p in _pids(pids))


@pytest.mark.parametrize("cancels", [1, 2], ids=["cancelled", "cancelled-twice"])
@pytest.mark.parametrize("kind", ["exec", "runner"])
def test_a_cancel_while_the_process_starts_ends_the_process_group(
    tmp_path: Path, pids: Path, kind: str, cancels: int
) -> None:
    script = f"sleep 60 & echo $$ $! > {pids}.tmp; mv {pids}.tmp {pids}; wait"

    async def run() -> None:
        loop = asyncio.get_running_loop()
        connect, connected = loop.connect_read_pipe, asyncio.Event()

        async def held(*args: Any) -> Any:
            # the process runs, and its start has not returned before its pipes are connected
            await connected.wait()
            return await connect(*args)

        loop.connect_read_pipe = held  # type: ignore[method-assign]
        job = asyncio.ensure_future(
            default_exec_runner(script, tmp_path, {})
            if kind == "exec"
            else default_process_spawner(["sh", "-c", script], cwd=tmp_path, env={})
        )
        await until(pids.exists, "the processes of the node")
        for _ in range(cancels):
            job.cancel()
            await asyncio.sleep(0)
        connected.set()
        with pytest.raises(asyncio.CancelledError):
            await job

    asyncio.run(run())
    assert all(_ended(p) for p in _pids(pids))


@pytest.mark.parametrize("redirect", ["", ">/dev/null 2>&1"], ids=["inherits-output", "redirects-output"])
@pytest.mark.parametrize("kind", ["exec", "runner"])
def test_a_node_ends_with_its_command_and_ends_what_it_left_running(
    tmp_path: Path, pids: Path, kind: str, redirect: str
) -> None:
    script = f"sleep 60 {redirect} & echo $! > {pids}; echo out; echo err >&2; exit 3"

    async def run() -> tuple[int, str, str]:
        if kind == "exec":
            res = await default_exec_runner(script, tmp_path, {})
            return res.returncode, res.stdout, res.stderr
        proc = await default_process_spawner(["sh", "-c", script], cwd=tmp_path, env={})
        return proc.returncode, "".join(f"{line}\n" for line in proc.lines), proc.stderr

    start = time.monotonic()
    assert asyncio.run(run()) == (3, "out\n", "err\n")
    assert time.monotonic() - start < 8
    assert all(_ended(p) for p in _pids(pids))


def test_a_process_outside_the_group_does_not_hold_an_exec_node_open(tmp_path: Path, pids: Path) -> None:
    script = f"echo out; setsid sh -c 'echo $$ > {pids}; exec sleep 60' & while [ ! -s {pids} ]; do sleep 0.02; done"
    start = time.monotonic()
    res = asyncio.run(default_exec_runner(script, tmp_path, {}))
    assert (res.returncode, res.stdout) == (0, "out\n")
    assert time.monotonic() - start < 8


ODD_LINES = [
    "not json",
    '["session_id"]',
    '"session_id"',
    '{"session_id": null, "rate_limit_event": 1}',
    '{"type": "rate_limit_event", "rate_limit_info": "soon"}',
    '{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": [1], "status": ["x"]}}',
    '{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": 7}}}',
    (
        '{"type": "rate_limit_event", "rate_limit_info": {"rateLimitType": "five_hour", '
        '"utilization": "high", "resetsAt": "tomorrow"}}'
    ),
    '{"type": "assistant", "session_id": "s", "message": "text"}',
    '{"type": "assistant", "message": {"usage": 5, "content": 3}}',
    '{"type": "user", "message": {"content": 3}}',
    '{"type": "result", "session_id": "s", "permission_denials": 2}',
    '{"type": "result", "session_id": "s", "permission_denials": ["Bash"]}',
    '{"type": "result", "modelUsage": [1], "usage": "none", "total_cost_usd": "free"}',
    '{"type": "result", "modelUsage": {"m": 1, "n": {"inputTokens": "many"}}}',
    '{"type": "result", "usage": {"input_tokens": {}}}',
    "[" * 100_000 + '"session_id"',
]


@pytest.mark.parametrize("odd", ODD_LINES, ids=range(len(ODD_LINES)))
def test_an_odd_event_line_can_be_the_last_of_a_claude_stream(odd: str) -> None:
    good = json.dumps({"type": "result", "session_id": "s", "result": "done"})
    assert summarize_claude_stream([good, odd]).session_id == "s"


@pytest.mark.parametrize("odd", ODD_LINES, ids=range(len(ODD_LINES)))
def test_an_odd_event_line_does_not_end_a_claude_session(tmp_path: Path, odd: str) -> None:
    good = json.dumps({"type": "result", "session_id": "s", "result": "done"})
    events: list[dict[str, Any]] = []

    async def spawner(argv: Any, *, cwd: Path, env: dict[str, str], on_line: Any = None, **_: Any) -> ProcessResult:
        for line in (odd, good):
            on_line(line)
        return ProcessResult(returncode=0, lines=[odd, good])

    req = SessionRequest(cwd=tmp_path, prompt="p", model="m")
    result = asyncio.run(ClaudeHarness(spawner=spawner).run(req, on_event=events.append))
    assert (result.ok, result.text, result.session_id) == (True, "done", "s")
    assert {"type": "session", "session_id": "s"} in events
