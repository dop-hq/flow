"""Holds for every suite of the workspace: no test starts a real harness CLI or reads a `DOP_*` variable
of its caller, and a worker of a parallel run gets the environment of the run."""

from __future__ import annotations

import os
from collections.abc import Iterator
from importlib.metadata import entry_points
from pathlib import Path

import pytest

from dopflow.harnesses import HARNESS_GROUP

HARNESS_CLIS = ("claude", "agy")
STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "$(dirname "$0")/started"
echo "a test started a harness CLI: $(basename "$0") $*" >&2
exit 127
"""


OFFLINE = "#!/bin/sh\nexit 1\n"


def pytest_configure() -> None:
    """Prepare the environment of the run.

    Drop the engine's variables (`DOP_*`) that the caller of the suite has set, such as a run that
    starts it: a test sets the ones it needs.

    Take the terminal size out of the environment that children get, unless `os.environ` holds it.

    pytest imports readline before any test loads, and GNU readline writes `COLUMNS` and `LINES`
    there, 80x24 without a terminal, behind `os.environ`. A worker would inherit them, and a console
    created with `COLUMNS` set keeps that width whatever a test sets later."""
    for name in ("COLUMNS", "LINES"):
        if name not in os.environ:
            os.unsetenv(name)
    for name in [name for name in os.environ if name.startswith("DOP_")]:
        del os.environ[name]


def _bin_of(bin_dir: Path, script: str) -> Path:
    for cli in HARNESS_CLIS:
        stub = bin_dir / cli
        stub.write_text(script, encoding="utf-8")
        stub.chmod(0o755)
    return bin_dir


@pytest.fixture(scope="session")
def _harness_stubs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _bin_of(tmp_path_factory.mktemp("harness-stubs"), STUB)


@pytest.fixture(autouse=True)
def harness_marks(monkeypatch: pytest.MonkeyPatch, _harness_stubs: Path) -> Iterator[Path]:
    """Put stubs of the harness CLIs ahead on `PATH`, which a test's subprocesses inherit, and fail
    the test that started one. The value is the file a stub notes its call in; a test that wants a
    harness CLI puts a fake of its own ahead on `PATH`."""
    started = _harness_stubs / "started"
    started.unlink(missing_ok=True)
    monkeypatch.setenv("PATH", f"{_harness_stubs}{os.pathsep}{os.environ['PATH']}")
    yield started
    if started.exists():
        calls = started.read_text(encoding="utf-8")
        started.unlink()
        pytest.fail(f"the test started a harness CLI:\n{calls}", pytrace=False)


@pytest.fixture
def offline_harness_clis(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory, harness_marks: Path
) -> None:
    """Fake harness CLIs that answer nothing, for a test whose `dop` subprocess asks a runner adapter
    for its quota: the in-process patches of the adapters do not reach it."""
    bin_dir = _bin_of(tmp_path_factory.mktemp("offline-clis"), OFFLINE)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture(autouse=True)
def _no_user_projects(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Tests never read the host's `~/.config/dop/projects.toml` unless they set `DOP_PROJECTS`."""
    missing = tmp_path_factory.mktemp("no-projects") / "projects.toml"
    monkeypatch.setenv("DOP_PROJECTS", str(missing))


@pytest.fixture(autouse=True)
def _no_live_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never shell out to a host's live quota probe (`agy usage`, `claude -p /usage`): live
    quota state would block accounts in CLI tests. Every installed adapter's `read_usage` answers
    None; tests that exercise usage reporting give the router their own adapters, and an adapter
    distribution tests its own probe. A `dop` subprocess of a test needs `offline_harness_clis`."""
    for ep in entry_points(group=HARNESS_GROUP):
        factory = ep.load()
        if hasattr(factory, "read_usage"):
            monkeypatch.setattr(factory, "read_usage", lambda self, bucket=None: None)
