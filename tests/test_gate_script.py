"""scripts/gate.sh, run as shipped in a scratch git repository with a stub `uv`: the checks run in
order, the first that fails ends the script with its exit code, with and without `dop-burst`."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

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
