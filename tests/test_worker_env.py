"""A worker of the parallel suite gets the environment the run was started with, and no terminal size
that a library added behind `os.environ`."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIZE = ("COLUMNS", "LINES")

# What GNU readline does when pytest imports it, on any Python: `putenv` leaves `os.environ` alone.
SIZING_PLUGIN = """import os

os.putenv("COLUMNS", "80")
os.putenv("LINES", "24")
"""

WORKER_TEST = """import os


def test_no_terminal_size() -> None:
    assert not {"COLUMNS", "LINES"} & set(os.environ)
"""


def test_a_worker_gets_no_terminal_size_that_os_environ_does_not_hold(tmp_path: Path) -> None:
    shutil.copy(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (tmp_path / "sizing.py").write_text(SIZING_PLUGIN, encoding="utf-8")
    (tmp_path / "test_in_worker.py").write_text(WORKER_TEST, encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if name not in SIZE}
    env["PYTHONPATH"] = str(tmp_path)

    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "1", "-p", "sizing", "-p", "no:cacheprovider"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )

    assert run.returncode == 0, run.stdout + run.stderr
