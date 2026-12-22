import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dopflow.engine import default_exec_runner
from dopflow.harnesses.base import default_process_spawner
from dopflow.lane_env import NON_INTERACTIVE_GIT, lane_environment, running_dop

SEP = os.pathsep


def _venv(tmp_path: Path, name: str) -> Path:
    prefix = tmp_path / name
    (prefix / "bin").mkdir(parents=True)
    return prefix


def test_dop_venv_is_removed_and_everything_else_kept_in_order(tmp_path: Path) -> None:
    prefix = _venv(tmp_path, "dopvenv")
    # A second spelling of the same directory, compared after resolving.
    alias = tmp_path / "alias"
    alias.symlink_to(prefix)
    base = {
        "PATH": SEP.join(["/opt/a", str(prefix / "bin"), "/usr/bin", f"{alias}/bin", "/opt/b"]),
        "VIRTUAL_ENV": str(alias),
        "JAVA_HOME": "/opt/jdk",
        "CC": "clang",
    }
    env = lane_environment(
        {"NODE": "1"}, base=base, prefix=str(prefix), base_prefix="/usr", dop_bin="/x/dop"
    )
    assert env["PATH"] == SEP.join(["/opt/a", "/usr/bin", "/opt/b"])
    assert "VIRTUAL_ENV" not in env
    assert env == {
        "PATH": env["PATH"],
        "JAVA_HOME": "/opt/jdk",
        "CC": "clang",
        "DOP_BIN": "/x/dop",
        **NON_INTERACTIVE_GIT,
        "NODE": "1",
    }
    assert base["VIRTUAL_ENV"] == str(alias)  # the input stays untouched


def test_virtual_env_of_another_venv_stays(tmp_path: Path) -> None:
    prefix = _venv(tmp_path, "dopvenv")
    other = _venv(tmp_path, "project-venv")
    base = {"PATH": SEP.join([str(other / "bin"), "/usr/bin"]), "VIRTUAL_ENV": str(other)}
    env = lane_environment({}, base=base, prefix=str(prefix), base_prefix="/usr", dop_bin="/x/dop")
    assert env["VIRTUAL_ENV"] == str(other)
    assert env["PATH"] == base["PATH"]


def test_without_a_venv_nothing_is_removed() -> None:
    base = {"PATH": SEP.join(["/usr/bin", "/bin"]), "VIRTUAL_ENV": "/usr", "HOME": "/h"}
    env = lane_environment(
        {"NODE": "1"}, base=base, prefix="/usr", base_prefix="/usr", dop_bin="/x/dop"
    )
    assert env == {**base, "DOP_BIN": "/x/dop", **NON_INTERACTIVE_GIT, "NODE": "1"}


def test_node_variables_override_inherited_ones(tmp_path: Path) -> None:
    env = lane_environment(
        {"PATH": "/only", "DOP_BIN": "/custom"},
        base={"PATH": "/usr/bin"},
        prefix="/usr",
        base_prefix="/usr",
        dop_bin="/x/dop",
    )
    assert env["PATH"] == "/only"
    assert env["DOP_BIN"] == "/custom"


def test_running_dop_is_absolute() -> None:
    assert Path(running_dop()).is_absolute()


def _fake_dop_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    prefix = _venv(tmp_path, "dopvenv")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    monkeypatch.setenv("PATH", SEP.join([str(prefix / "bin"), os.environ["PATH"]]))
    monkeypatch.setenv("VIRTUAL_ENV", str(prefix))
    return prefix


def test_exec_runner_drops_dop_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = _fake_dop_venv(tmp_path, monkeypatch)
    res = asyncio.run(
        default_exec_runner('printf "%s|%s" "$PATH" "${VIRTUAL_ENV-unset}"', tmp_path, {})
    )
    path, venv = res.stdout.split("|")
    assert str(prefix / "bin") not in path.split(SEP)
    assert venv == "unset"


def test_process_spawner_drops_dop_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = _fake_dop_venv(tmp_path, monkeypatch)
    res = asyncio.run(
        default_process_spawner(
            ["/bin/sh", "-c", 'printf "%s|%s\\n" "$PATH" "${VIRTUAL_ENV-unset}"'],
            cwd=tmp_path,
            env={},
        )
    )
    path, venv = res.lines[0].split("|")
    assert str(prefix / "bin") not in path.split(SEP)
    assert venv == "unset"


def test_exec_node_runs_dop_through_dop_bin(tmp_path: Path) -> None:
    res = asyncio.run(default_exec_runner('"$DOP_BIN" version', tmp_path, {}))
    assert res.returncode == 0, res.stderr
    assert "dopflow" in res.stdout


def test_only_lane_environment_merges_os_environ_for_lane_processes() -> None:
    import tomllib

    root = Path(__file__).resolve().parents[1]
    src = root / "src" / "dopflow"
    merge = re.compile(r"\*\*os\.environ")
    engine = sorted(path for path in (src / "engine").glob("*.py"))
    runners = [
        path
        for pkg in sorted((root / "packages").glob("dopflow-*"))
        if "dopflow.harnesses" in tomllib.loads((pkg / "pyproject.toml").read_text(encoding="utf-8"))["project"].get("entry-points", {})
        for path in sorted(pkg.glob("src/*/*.py"))
    ]
    assert runners, "the runner adapter distributions are in the workspace"
    for path in (*engine, src / "harnesses" / "base.py", *runners):
        assert not merge.search(path.read_text(encoding="utf-8")), path
    assert merge.search((src / "lane_env.py").read_text(encoding="utf-8"))


def test_lane_environment_makes_git_non_interactive() -> None:
    env = lane_environment({}, base={"PATH": "/usr/bin"}, prefix="/usr", base_prefix="/usr", dop_bin="/x/dop")
    assert {k: env[k] for k in NON_INTERACTIVE_GIT} == {
        "GIT_EDITOR": "true",
        "GIT_SEQUENCE_EDITOR": "true",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
    }


def test_operator_git_settings_win_over_the_non_interactive_defaults() -> None:
    operator = {"GIT_EDITOR": "vim", "GIT_SEQUENCE_EDITOR": "nano", "GIT_PAGER": "less", "PAGER": "more", "GIT_TERMINAL_PROMPT": "1"}
    env = lane_environment({}, base=operator, prefix="/usr", base_prefix="/usr", dop_bin="/x/dop")
    assert {k: env[k] for k in operator} == operator
    # a node's own env wins over both
    env = lane_environment({"GIT_PAGER": "less -R"}, base={}, prefix="/usr", base_prefix="/usr", dop_bin="/x/dop")
    assert env["GIT_PAGER"] == "less -R"


HANG = "sleep 60 #"  # git appends the file to edit; the comment swallows it


def _git_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo with two commits and a dirty file, whose git config would open a hanging editor and pager."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    home = tmp_path / "home"
    home.mkdir()
    for name in (*NON_INTERACTIVE_GIT, "GIT_ASKPASS", "SSH_ASKPASS", "EDITOR", "VISUAL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q")
    for key, value in (
        ("user.name", "t"), ("user.email", "t@t"), ("core.editor", HANG),
        ("sequence.editor", HANG), ("core.pager", HANG), ("credential.helper", ""),
    ):
        git("config", key, value)
    for n in ("1", "2"):
        (repo / "f").write_text(n, encoding="utf-8")
        git("add", "f")
        git("commit", "-qm", n)
    (repo / "f").write_text("dirty", encoding="utf-8")
    return repo


@pytest.mark.parametrize(
    "command",
    [
        "git commit -a",  # editor for the message
        "git checkout -q -- f && git rebase -i HEAD~1",  # sequence editor for the todo list
    ],
)
def test_git_in_an_exec_node_never_waits_for_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    repo = _git_lane(tmp_path, monkeypatch)
    start = time.monotonic()
    asyncio.run(asyncio.wait_for(default_exec_runner(command, repo, {}), timeout=20))
    assert time.monotonic() - start < 10


def _run_on_a_terminal(command: str, cwd: Path) -> None:
    """Run `command` in the lane environment with a pty as its controlling terminal, so git can open
    /dev/tty for a pager or a prompt the way it does in an operator's shell."""
    pty = pytest.importorskip("pty")
    fcntl = pytest.importorskip("fcntl")
    termios = pytest.importorskip("termios")
    primary, secondary = pty.openpty()

    def take_terminal() -> None:  # runs in the child after setsid; fd 0 is the pty's secondary end
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    try:
        start = time.monotonic()
        subprocess.run(
            ["/bin/sh", "-c", command], check=False, cwd=cwd, env=lane_environment({}),
            stdin=secondary, stdout=secondary, stderr=secondary,
            start_new_session=True, preexec_fn=take_terminal, timeout=10,
        )
        assert time.monotonic() - start < 5
    finally:
        os.close(primary)
        os.close(secondary)


@pytest.mark.parametrize(
    "command",
    [
        "git log",  # pager
        "printf 'protocol=https\\nhost=example.invalid\\n\\n' | git credential fill",  # credential prompt
    ],
)
def test_git_on_a_terminal_never_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    _run_on_a_terminal(command, _git_lane(tmp_path, monkeypatch))
