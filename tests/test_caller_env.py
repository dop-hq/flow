"""No test reads a variable of the engine from its caller: a run that starts the suite, such as a gate
node, has its own `DOP_*` variables set, and the root `conftest.py` drops them."""

from __future__ import annotations

import os
import subprocess
import sys

from tracked_files import REPO

CALLER = {"DOP_FORGE_CMD": "false", "DOP_TRUSTED_AUTHOR": "someone", "DOP_LIVE_PR_LABEL": "caller"}
PROBE = "test_no_variable_of_the_caller_reaches_a_test"


def test_no_variable_of_the_caller_reaches_a_test() -> None:
    assert not CALLER.keys() & os.environ.keys()


def test_the_suite_drops_the_variables_its_caller_has_set() -> None:
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-n0", "-q", "-p", "no:cacheprovider", f"{__file__}::{PROBE}"],
        cwd=REPO,
        env={**os.environ, **CALLER},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
