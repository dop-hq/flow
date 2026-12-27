"""dop run --detach and dop resume --detach start the scheduler in its own session and return."""

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow import cli
from dopflow.cli import app


def _setup(tmp_path: Path, cmd: str) -> tuple[Path, Path, Path]:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {
                "name": "detach-demo",
                "entry": "build",
                "tasks": {"provider": "yaml"},
                "modules": {"work": {"type": "exec", "cmd": cmd}},
                "flows": {"build": [{"use": "work"}]},
            }
        ),
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    return wf_file, tasks_file, tmp_path / "runs"


def _register(runs_dir: Path, pid: int, *, started: int) -> None:
    """Write `scheduler.json` as a scheduler that started, ran and ended does."""
    state = {"pid": pid, "started_at": f"{started}", "stopped_at": f"{started}", "units": {}}
    (runs_dir / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill 0; it no longer runs
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        # gone since the signal; a system without /proc has only the signal to go by
        return not Path("/proc").is_dir()
    return stat.split(")")[-1].split()[0] != "Z"


def _wait(cond: Any, timeout: float = 60) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="reads /proc")
@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError])
def test_a_process_that_ends_before_its_stat_is_read_is_not_alive(
    monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    def ended(self: Path, *args: Any, **kwargs: Any) -> str:
        raise error

    monkeypatch.setattr(Path, "read_text", ended)
    assert not _alive(os.getpid())


@pytest.mark.skipif(sys.platform == "win32", reason="sessions are POSIX")
@pytest.mark.usefixtures("offline_harness_clis")
def test_detached_scheduler_outlives_the_calling_shell(tmp_path: Path) -> None:
    release = tmp_path / "release"
    wf_file, tasks_file, runs_dir = _setup(tmp_path, f"while [ ! -e {release} ]; do sleep 0.1; done")
    dop = [sys.executable, "-m", "dopflow", "run", str(wf_file), "--tasks", str(tasks_file)]
    dop += ["--repo", str(tmp_path), "--runs-dir", str(runs_dir), "--detach"]
    # the policy of its own keeps the host's ~/.config/dopflow/policy.yaml out
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump({"accounts": {"acct": {"harness": "claude"}}}), encoding="utf-8")
    dop += ["--policy", str(policy)]
    # the calling shell starts the scheduler and ends
    shell = subprocess.run(
        ["bash", "-c", shlex.join(dop)], check=False, cwd=tmp_path, capture_output=True, text=True, timeout=60
    )
    assert shell.returncode == 0, shell.stderr
    pid = int(re.search(r"pid (\d+)", shell.stdout).group(1))  # type: ignore[union-attr]
    log_path = Path(re.search(r"log: (\S+)", shell.stdout).group(1))  # type: ignore[union-attr]
    try:
        assert log_path.parent == runs_dir.resolve()
        assert _alive(pid)
        assert os.getsid(pid) == pid  # its own session, so no controlling terminal
        assert os.readlink(f"/proc/{pid}/fd/0") == "/dev/null"

        # scheduler.json names the detached pid; dop status shows the scheduler running
        assert _wait(lambda: (runs_dir / "scheduler.json").is_file()
                     and json.loads((runs_dir / "scheduler.json").read_text()).get("units"))
        assert json.loads((runs_dir / "scheduler.json").read_text())["pid"] == pid
        status = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)])
        assert status.exit_code == 0, status.output
        assert "Scheduler alive" in status.output and "T-1" in status.output
    finally:
        release.touch()
    assert _wait(lambda: not _alive(pid))
    log = log_path.read_text(encoding="utf-8")
    assert "T-1: completed" in log and "scheduler stopped" in log
    assert "node_started     build/work" in log  # the --log event lines


@pytest.mark.skipif(sys.platform == "win32", reason="sessions are POSIX")
@pytest.mark.usefixtures("offline_harness_clis")
def test_the_detached_scheduler_loads_no_module_from_the_working_directory(tmp_path: Path) -> None:
    wf_file, tasks_file, runs_dir = _setup(tmp_path, "true")
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump({"accounts": {"acct": {"harness": "claude"}}}), encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    loaded = tmp_path / "loaded"
    (project / "yaml.py").write_text(f"open({str(loaded)!r}, 'w').close()\n", encoding="utf-8")
    dop = [sys.executable, "-P", "-m", "dopflow", "run", str(wf_file), "--tasks", str(tasks_file)]
    dop += ["--repo", str(tmp_path), "--runs-dir", str(runs_dir), "--policy", str(policy), "--detach"]
    started = subprocess.run(dop, check=False, cwd=project, capture_output=True, text=True, timeout=60)
    assert not loaded.exists()
    assert started.returncode == 0, started.stdout + started.stderr
    pid = int(re.search(r"pid (\d+)", started.stdout).group(1))  # type: ignore[union-attr]
    assert _wait(lambda: not _alive(pid))
    log = next(runs_dir.glob("scheduler-*.log")).read_text(encoding="utf-8")
    assert "T-1: completed" in log and "scheduler stopped" in log


def test_detach_forwards_the_options_and_returns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf_file, tasks_file, runs_dir = _setup(tmp_path, "true")
    started: list[dict[str, Any]] = []
    real_popen = subprocess.Popen

    class FakeScheduler:
        pid = 4242

        def poll(self) -> None:
            return None

    def fake_popen(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return real_popen(argv, **kw)
        started.append({"argv": argv, **kw})
        _register(runs_dir, FakeScheduler.pid, started=len(started))
        return FakeScheduler()

    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)
    for command in ("run", "resume"):
        args = [command, str(wf_file), "--tasks", str(tasks_file), "--runs-dir", str(runs_dir)]
        res = CliRunner().invoke(app, [*args, "--no-land", "--harness", "claude", "--detach"])
        assert res.exit_code == 0, res.output
        assert "pid 4242" in res.output and f"log: {runs_dir.resolve()}" in res.output
        call = started[-1]
        assert call["argv"][:6] == [sys.executable, "-P", "-m", "dopflow", command, str(wf_file.resolve())]
        assert "--detach" not in call["argv"] and "--log" in call["argv"]
        assert {"--no-land", "claude", str(tasks_file.resolve())} <= set(call["argv"])
        assert call["start_new_session"] is True and call["stdin"] == subprocess.DEVNULL
    assert len(list(runs_dir.glob("scheduler-*.log"))) >= 1


def test_detach_refuses_interactive_on_detached_fail_and_warns_for_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    runs_dir = tmp_path / "runs"
    started: list[list[str]] = []
    real_popen = subprocess.Popen

    class FakeScheduler:
        pid = 4243

        def poll(self) -> None:
            return None

    def fake_popen(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return real_popen(argv, **kw)
        started.append(argv)
        _register(runs_dir, FakeScheduler.pid, started=len(started))
        return FakeScheduler()

    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)

    fail_wf = tmp_path / "fail.yaml"
    fail_wf.write_text(
        yaml.safe_dump(
            {
                "name": "detach-fail",
                "entry": "build",
                "tasks": {"provider": "yaml"},
                "modules": {"ask": {"type": "exec", "cmd": "true", "interactive": True, "on_detached": "fail"}},
                "flows": {"build": [{"use": "ask"}]},
            }
        ),
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        app, ["run", str(fail_wf), "--tasks", str(tasks_file), "--runs-dir", str(runs_dir), "--detach"]
    )
    assert res.exit_code == 1
    assert "build/ask" in res.output
    assert "on_detached: fail" in res.output
    assert started == []

    skip_wf = tmp_path / "skip.yaml"
    skip_wf.write_text(
        yaml.safe_dump(
            {
                "name": "detach-skip",
                "entry": "build",
                "tasks": {"provider": "yaml"},
                "modules": {"ask": {"type": "exec", "cmd": "true", "interactive": True, "on_detached": "skip"}},
                "flows": {"build": [{"use": "ask"}]},
            }
        ),
        encoding="utf-8",
    )
    res_skip = CliRunner().invoke(
        app, ["run", str(skip_wf), "--tasks", str(tasks_file), "--runs-dir", str(runs_dir), "--detach"]
    )
    assert res_skip.exit_code == 0, res_skip.output
    assert "warning:" in res_skip.output
    assert "build/ask (on_detached: skip)" in res_skip.output
    assert len(started) == 1


def test_detach_checks_the_interactive_steps_of_a_wave_workflow_on_run_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    runs_dir = tmp_path / "runs"
    started: list[list[str]] = []
    real_popen = subprocess.Popen

    class FakeScheduler:
        pid = 4244

        def poll(self) -> None:
            return None

    def fake_popen(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return real_popen(argv, **kw)
        started.append(argv)
        _register(runs_dir, FakeScheduler.pid, started=len(started))
        return FakeScheduler()

    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)

    def wave(mode: str) -> Path:
        path = tmp_path / f"wave-{mode}.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "name": f"wave-{mode}",
                    "entry": "wave",
                    "tasks": {"provider": "yaml"},
                    "scheduler": {"land": "land"},
                    "modules": {
                        "pick": {"type": "exec", "cmd": "true", "interactive": True, "on_detached": mode},
                        "work": {"type": "exec", "cmd": "true"},
                        "merge": {"type": "exec", "cmd": "true"},
                    },
                    "flows": {
                        "wave": [
                            {"use": "pick"},
                            {"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"},
                        ],
                        "unit": [{"use": "work"}],
                        "land": [{"use": "merge"}],
                    },
                }
            ),
            encoding="utf-8",
        )
        return path

    for command in ("run", "resume"):
        res = CliRunner().invoke(
            app, [command, str(wave("fail")), "--tasks", str(tasks_file), "--runs-dir", str(runs_dir), "--detach"]
        )
        assert res.exit_code == 1, res.output
        assert "wave/pick" in res.output and "on_detached: fail" in res.output
        assert started == []

    res = CliRunner().invoke(
        app, ["run", str(wave("skip")), "--tasks", str(tasks_file), "--runs-dir", str(runs_dir), "--detach"]
    )
    assert res.exit_code == 0, res.output
    assert "wave/pick (on_detached: skip)" in res.output
    assert len(started) == 1


def test_detach_refuses_only_and_a_broken_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    def no_scheduler(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return real_popen(argv, **kw)
        pytest.fail("no scheduler starts")

    monkeypatch.setattr(cli.subprocess, "Popen", no_scheduler)
    wf_file, tasks_file, _ = _setup(tmp_path, "true")
    res = CliRunner().invoke(app, ["run", str(wf_file), "--only", "T-1", "--detach"])
    assert res.exit_code == 1 and "--detach" in res.output
    broken = tmp_path / "broken.yaml"
    broken.write_text("name: [", encoding="utf-8")
    res = CliRunner().invoke(app, ["run", str(broken), "--tasks", str(tasks_file), "--detach"])
    assert res.exit_code == 1 and "run setup failed" in res.output


def test_detach_refuses_what_the_scheduler_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen

    def no_scheduler(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return real_popen(argv, **kw)
        pytest.fail("no scheduler starts")

    monkeypatch.setattr(cli.subprocess, "Popen", no_scheduler)
    wf_file, tasks_file, runs_dir = _setup(tmp_path, "true")
    base = ["--tasks", str(tasks_file), "--runs-dir", str(runs_dir), "--detach"]

    # another scheduler is alive on the runs directory
    runs_dir.mkdir()
    state = {"pid": os.getpid(), "workflow": "w", "started_at": "2026-12-11T00:00:00Z", "stopped_at": None, "units": {}}
    (runs_dir / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")
    for command in ("run", "resume"):
        res = CliRunner().invoke(app, [command, str(wf_file), *base])
        assert res.exit_code == 1 and "another scheduler" in res.output, res.output
    (runs_dir / "scheduler.json").unlink()

    # no task board
    alone = tmp_path / "alone"
    alone.mkdir()
    (alone / "workflow.yaml").write_text(wf_file.read_text(encoding="utf-8"), encoding="utf-8")
    res = CliRunner().invoke(
        app, ["run", str(alone / "workflow.yaml"), "--repo", str(alone), "--runs-dir", str(runs_dir), "--detach"]
    )
    assert res.exit_code == 1 and "run setup failed" in res.output, res.output

    # units of several tasks, which scheduler mode cannot run
    spec = yaml.safe_load(wf_file.read_text(encoding="utf-8"))
    wf_file.write_text(yaml.safe_dump({**spec, "units": {"by": "parent"}}), encoding="utf-8")
    for command in ("run", "resume"):
        res = CliRunner().invoke(app, [command, str(wf_file), *base])
        output = " ".join(res.output.split())
        assert res.exit_code == 1, res.output
        assert "units.by: parent" in output and "scheduler mode (a workflow without a pool)" in output, output
    assert not list(runs_dir.glob("scheduler-*.log"))


_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="sessions are POSIX")


def _detach_args(wf_file: Path, tasks_file: Path, runs_dir: Path) -> list[str]:
    # the child inherits the current directory; a policy of its own keeps the host's out
    policy = tasks_file.parent / "policy.yaml"
    policy.write_text("accounts: {}\n", encoding="utf-8")
    args = [str(wf_file), "--tasks", str(tasks_file), "--repo", str(tasks_file.parent)]
    return [*args, "--runs-dir", str(runs_dir), "--policy", str(policy), "--detach"]


@_POSIX
@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_detach_reports_a_child_that_is_refused_over_an_open_failed_wave(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    wf_file = tmp_path / "wave.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {
                "name": "detach-wave",
                "entry": "wave",
                "tasks": {"provider": "yaml"},
                "scheduler": {"land": "land"},
                "modules": {
                    "work": {"type": "exec", "cmd": "true"},
                    "check": {"type": "exec", "cmd": "false"},
                    "merge": {"type": "exec", "cmd": "true"},
                },
                "flows": {
                    "wave": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}, {"use": "check"}],
                    "unit": [{"use": "work"}],
                    "land": [{"use": "merge"}],
                },
            }
        ),
        encoding="utf-8",
    )
    runs_dir = tmp_path / "runs"
    args = _detach_args(wf_file, tasks_file, runs_dir)
    first = CliRunner().invoke(app, ["run", *args[:-1]])
    assert first.exit_code == 1, first.output

    res = CliRunner().invoke(app, ["run", *args])

    assert res.exit_code == 1, res.output
    assert "started detached" not in res.output
    assert "failed and is neither landed nor closed" in res.output
    assert f"log: {runs_dir.resolve()}" in res.output


def _grouped_wave(directory: Path, by: str) -> tuple[Path, Path, Path]:
    """A wave workflow that groups tasks by `by`, and a board where `unit:a` or `P` groups two."""
    directory.mkdir()
    wf_file = directory / "wave.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {
                "name": "detach-units",
                "entry": "wave",
                "tasks": {"provider": "yaml"},
                "units": {"by": by, **({"label_prefix": "unit:"} if by == "label" else {})},
                "scheduler": {"land": "land"},
                "modules": {"work": {"type": "exec", "cmd": "true"}, "merge": {"type": "exec", "cmd": "true"}},
                "flows": {
                    "wave": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
                    "unit": [{"use": "work"}],
                    "land": [{"use": "merge"}],
                },
            }
        ),
        encoding="utf-8",
    )
    group: dict[str, Any] = {"labels": ["unit:a"]} if by == "label" else {"parent_id": "P"}
    tasks = [{"id": "T-1", **group}, {"id": "T-2", **group}, {"id": "T-3"}]
    tasks_file = directory / "tasks.yaml"
    tasks_file.write_text(
        yaml.safe_dump({"tasks": [{"title": t["id"], "status": "ready", **t} for t in tasks]}), encoding="utf-8"
    )
    return wf_file, tasks_file, directory / "runs"


def _wave_units(runs_dir: Path) -> tuple[list[str], dict[str, list[str]]]:
    """The units and their tasks in the `run_started` of the wave run under `runs_dir`."""
    for journal in runs_dir.glob("*/events.jsonl"):
        for line in journal.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event.get("wave_units"):
                return event["wave_units"], event["wave_unit_tasks"]
    raise AssertionError(f"no wave run under {runs_dir}")


@_POSIX
@pytest.mark.usefixtures("offline_harness_clis", "pool_order")
@pytest.mark.order_free
@pytest.mark.parametrize(("by", "unit"), [("label", "unit:a"), ("parent", "P")])
def test_a_detached_wave_forms_the_units_of_the_foreground_run(tmp_path: Path, by: str, unit: str) -> None:
    wf_file, tasks_file, runs_dir = _grouped_wave(tmp_path / "foreground", by)
    args = _detach_args(wf_file, tasks_file, runs_dir)
    foreground = CliRunner().invoke(app, ["run", *args[:-1]])
    assert foreground.exit_code == 0, foreground.output
    expected = _wave_units(runs_dir)
    assert expected == ([unit, "T-3"], {unit: ["T-1", "T-2"]})

    wf_file, tasks_file, runs_dir = _grouped_wave(tmp_path / "detached", by)
    args = _detach_args(wf_file, tasks_file, runs_dir)
    # the child is a process of its own: one account names its harness
    policy = tasks_file.parent / "policy.yaml"
    policy.write_text(yaml.safe_dump({"accounts": {"acct": {"harness": "claude"}}}), encoding="utf-8")
    res = CliRunner().invoke(app, ["run", *args])

    assert res.exit_code == 0, res.output
    pid = int(re.search(r"pid (\d+)", res.output).group(1))  # type: ignore[union-attr]
    assert "log: " in res.output
    assert _wait(lambda: not _alive(pid))
    log = next(runs_dir.glob("scheduler-*.log")).read_text(encoding="utf-8")
    assert f"{unit} (lanes): completed" in log, log
    assert _wave_units(runs_dir) == expected


@_POSIX
@pytest.mark.parametrize(
    ("script", "code"), [("echo boom; exit 3", 3), ("echo nothing to do", 0)], ids=["refused", "nothing-to-run"]
)
def test_detach_returns_the_exit_code_of_a_child_that_never_registers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, code: int
) -> None:
    wf_file, tasks_file, runs_dir = _setup(tmp_path, "true")
    real_popen = subprocess.Popen

    def child(argv: list[str], **kw: Any) -> Any:
        return real_popen(argv if argv[0] == "git" else ["sh", "-c", script], **kw)

    monkeypatch.setattr(cli.subprocess, "Popen", child)

    res = CliRunner().invoke(app, ["run", *_detach_args(wf_file, tasks_file, runs_dir)])

    assert res.exit_code == code, res.output
    assert "started detached" not in res.output
    assert script.split()[1].rstrip(";") in res.output
