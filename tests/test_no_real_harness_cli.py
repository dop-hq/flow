"""No test starts a real harness CLI: the root `conftest.py` puts stubs ahead on `PATH`."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("cli", ["claude", "agy"])
def test_a_harness_cli_a_subprocess_starts_is_the_stub_that_marks_the_test(cli: str, harness_marks: Path) -> None:
    assert shutil.which(cli) == str(harness_marks.parent / cli)
    code = f"import subprocess; raise SystemExit(subprocess.run([{cli!r}, '-p', '/usage']).returncode)"

    res = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)

    assert res.returncode == 127
    assert harness_marks.read_text(encoding="utf-8") == f"{cli} -p /usage\n"
    harness_marks.unlink()  # started on purpose: this test must not fail for it
