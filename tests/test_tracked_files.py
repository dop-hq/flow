"""Tests read only the repo's tracked files: an untracked example does not reach them."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from tracked_files import REPO, tracked

EXAMPLE_TESTS = [
    "tests/test_example_commit_trailers.py",
    "tests/test_schema.py::test_every_example_workflow_validates",
    "tests/test_task_provider_options.py::test_every_example_workflow_validates",
    "tests/test_task_terms.py",
]


def test_tracked_lists_only_tracked_files(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "shipped.yaml").write_text("a: 1\n")
    subprocess.run(["git", "add", "examples/shipped.yaml"], cwd=tmp_path, check=True)
    (tmp_path / "examples" / "local.yaml").write_text("a: 2\n")
    assert tracked("examples/*.yaml", repo=tmp_path) == [tmp_path / "examples" / "shipped.yaml"]


def test_example_tests_pass_with_an_untracked_invalid_example(tmp_path: Path) -> None:
    # the checkout as a commit would hold it: tracked files plus new, not ignored ones
    files = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=REPO, check=True, capture_output=True, text=True,
    ).stdout.split("\0")
    copy = tmp_path / "repo"
    for path in (REPO / f for f in files if f and (REPO / f).is_file()):
        dest = copy / path.relative_to(REPO)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
    subprocess.run(["git", "init", "-q"], cwd=copy, check=True)
    subprocess.run(["git", "add", "-A"], cwd=copy, check=True)
    (copy / "examples" / "zz-local.yaml").write_text(
        "flows:\n  main: [no_such_module]\nmodules: {broken: {cmd: 'git commit -m x'}}\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n0", "-p", "no:cacheprovider", *EXAMPLE_TESTS],
        check=False, cwd=copy, env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
