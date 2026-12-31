"""scripts/gate.sh, run as shipped in a scratch git repository with a stub `uv`: the checks run in
order, the first that fails ends the script with its exit code, with and without `dop-burst`.
The shipped `gate` and `wave-gate` commands of dopflow.yaml end their checks when they are cancelled."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from dopflow.engine.nodes import default_exec_runner

REPO = Path(__file__).resolve().parents[1]

CHECKS = [
    "run --quiet pytest -q",
    "run --quiet ruff check conftest.py src tests packages examples",
    "run --quiet mypy",
    "run --quiet --group docs zensical build --strict",
]


def _stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _run_gate(tmp_path: Path, *, burst: bool, failing: str = "", code: int = 0) -> tuple[int, list[str]]:
    """The script's exit code and the `uv` calls it made; the call `failing` exits with `code`."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for name in ("gate.sh", "intent-to-add.sh"):
        shutil.copy(REPO / "scripts" / name, repo / "scripts" / name)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    # PATH holds nothing but these, so the host's `uv` and `dop-burst` stay out of reach
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "git"):
        found = shutil.which(tool)
        assert found
        (bin_dir / tool).symlink_to(found)
    calls = tmp_path / "calls"
    calls.touch()
    _stub(bin_dir / "uv", f'echo "$*" >> "{calls}"\n[ "$*" != "{failing}" ] || exit {code}')
    burst_calls = tmp_path / "burst-calls"
    if burst:
        _stub(bin_dir / "dop-burst", f'echo "$1 $2" >> "{burst_calls}"\nshift 2\nexec "$@"')

    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    command = [str(bin_dir / "sh"), "scripts/gate.sh"]
    res = subprocess.run(command, check=False, cwd=repo, env=env, stdin=subprocess.DEVNULL, timeout=120)
    if burst:
        assert burst_calls.read_text(encoding="utf-8").splitlines() == ["--when-busy --"]
    return res.returncode, calls.read_text(encoding="utf-8").splitlines()


pytestmark = pytest.mark.skipif(os.name != "posix", reason="the gate is a POSIX shell script")


@pytest.mark.parametrize("burst", [False, True], ids=["plain", "dop-burst"])
def test_the_gate_runs_every_check_in_order(tmp_path: Path, burst: bool) -> None:
    assert _run_gate(tmp_path, burst=burst) == (0, CHECKS)


@pytest.mark.parametrize("burst", [False, True], ids=["plain", "dop-burst"])
@pytest.mark.parametrize("failing", range(len(CHECKS)), ids=["pytest", "ruff", "mypy", "docs"])
def test_a_failing_check_ends_the_gate_with_its_exit_code(tmp_path: Path, burst: bool, failing: int) -> None:
    result = _run_gate(tmp_path, burst=burst, failing=CHECKS[failing], code=7)
    assert result == (7, CHECKS[: failing + 1])


# `dop-burst` runs its command in a session of its own, which a signal to the node's process group
# does not reach, and ends it itself on SIGTERM
BURST_STUB = """#!{python}
import os, signal, subprocess, sys, time
from pathlib import Path

child = subprocess.Popen(sys.argv[sys.argv.index("--") + 1 :], start_new_session=True)

def stop(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # as dop-burst: only the first signal counts
    time.sleep(1)
    os.killpg(child.pid, signal.SIGKILL)
    os.waitpid(child.pid, 0)  # not child.wait(): the interrupted one holds its lock
    Path({cleaned!r}).touch()
    os._exit(143)

signal.signal(signal.SIGTERM, stop)
sys.exit(child.wait())
"""


def _module_cmd(name: str) -> str:
    doc = yaml.safe_load((REPO / "dopflow.yaml").read_text(encoding="utf-8"))
    return str(doc["modules"][name]["cmd"])


def _lane(tmp_path: Path, uv: str) -> tuple[Path, Path]:
    """A clean git repository with the gate scripts, and a PATH directory whose `uv` runs `uv`."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for name in ("gate.sh", "intent-to-add.sh"):
        shutil.copy(REPO / "scripts" / name, repo / "scripts" / name)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "-C", str(repo), *identity, "commit", "-qm", "base"], check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "git", "env", "sleep", "touch", "mv"):
        found = shutil.which(tool)
        assert found
        (bin_dir / tool).symlink_to(found)
    _stub(bin_dir / "uv", uv)
    return repo, bin_dir


def _runs(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return stat.rpartition(")")[2].split()[0] != "Z"


async def _until(done: Callable[[], bool], timeout_s: float = 30) -> None:
    end = time.monotonic() + timeout_s
    while not done():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.02)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="reads process states from /proc")
@pytest.mark.parametrize("module", ["gate", "wave-gate"])
def test_a_cancelled_gate_lets_dop_burst_end_the_checks(tmp_path: Path, module: str) -> None:
    pid_file, cleaned = tmp_path / "uv.pid", tmp_path / "cleaned"
    # the pid file appears whole: the stub writes it aside, then renames it
    repo, bin_dir = _lane(tmp_path, f'echo $$ > "{pid_file}.tmp"; mv "{pid_file}.tmp" "{pid_file}"; exec sleep 60')
    burst = bin_dir / "dop-burst"
    burst.write_text(BURST_STUB.format(python=sys.executable, cleaned=str(cleaned)), encoding="utf-8")
    burst.chmod(0o755)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    pid: int | None = None

    async def cancel_once_uv_runs() -> None:
        node = asyncio.ensure_future(default_exec_runner(_module_cmd(module), repo, env))
        nonlocal pid
        try:
            await _until(lambda: pid_file.exists() or node.done())
            assert not node.done(), node.result()
            pid = int(pid_file.read_text(encoding="utf-8"))
            node.cancel()
            with pytest.raises(asyncio.CancelledError):
                await node
            assert cleaned.exists(), "dop-burst was killed before its SIGTERM clean-up ended"
            await _until(lambda: not _runs(pid), timeout_s=1)
        finally:
            node.cancel()

    try:
        asyncio.run(cancel_once_uv_runs())
    finally:
        if pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def _signalled_wave_gate(
    tmp_path: Path, bin_dir: Path, repo: Path, sig: signal.Signals, *, once: Path
) -> tuple[int, str]:
    """The exit code and output of `wave-gate` whose shell alone gets `sig` once `once` exists."""
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    # a shell cannot trap a signal it starts with ignored, as SIGINT is in a background job; a caught
    # signal is back at its default in the shell
    previous = signal.signal(sig, lambda *_: None)
    try:
        proc = subprocess.Popen(
            [str(bin_dir / "sh"), "-c", _module_cmd("wave-gate")],
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    finally:
        signal.signal(sig, previous)
    try:
        asyncio.run(_until(once.exists))
        proc.send_signal(sig)
        out, _ = proc.communicate(timeout=30)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    return proc.returncode, out


# a signal that arrives while the shell forks, before the checks are executed, reaches the shell alone
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["term", "int"])
def test_a_wave_gate_ends_checks_that_lost_its_signal(tmp_path: Path, sig: signal.Signals) -> None:
    started, ended = tmp_path / "started", tmp_path / "ended"
    uv = f'[ "$3" != pytest ] || {{ touch "{started}"; sleep 20; touch "{ended}"; }}'
    repo, bin_dir = _lane(tmp_path, uv)

    code, out = _signalled_wave_gate(tmp_path, bin_dir, repo, sig, once=started)

    assert not ended.exists()
    assert code > 0
    assert "gate.tree" not in out


# `wave-gate` asks git for the state of the lane before and after its checks
@pytest.mark.parametrize("call", [1, 2], ids=["before-the-checks", "after-green-checks"])
def test_a_wave_gate_signalled_beside_its_checks_fails(tmp_path: Path, call: int) -> None:
    asked, first, called = tmp_path / "asked", tmp_path / "first", tmp_path / "called"
    repo, bin_dir = _lane(tmp_path, f'touch "{called}"')
    git = bin_dir / "git"
    real = git.resolve()
    git.unlink()
    block = f'touch "{asked}"; sleep 1'
    if call == 2:
        block = f'if [ -e "{first}" ]; then {block}; else touch "{first}"; fi'
    _stub(git, f'if [ "$1" = status ]; then {block}; fi\nexec "{real}" "$@"')

    code, out = _signalled_wave_gate(tmp_path, bin_dir, repo, signal.SIGTERM, once=asked)

    assert called.exists() == (call == 2)
    assert code > 0
    assert "gate.tree" not in out


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="reads ignored signals from /proc")
def test_the_checks_of_wave_gate_do_not_start_with_sigint_ignored(tmp_path: Path) -> None:
    ignored = tmp_path / "ignored"
    uv = f'while read -r key value; do [ "$key" != SigIgn: ] || echo "$value" > "{ignored}"; done </proc/self/status'
    repo, bin_dir = _lane(tmp_path, uv)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        subprocess.run([str(bin_dir / "sh"), "-c", _module_cmd("wave-gate")], check=True, cwd=repo, env=env, timeout=60)
    finally:
        signal.signal(signal.SIGINT, previous)

    assert not int(ignored.read_text(encoding="utf-8"), 16) & (1 << (signal.SIGINT - 1))
