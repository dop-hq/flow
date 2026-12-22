"""The repo's tracked files, the only files of the checkout a test reads.

A checkout may hold the operator's own git-ignored or untracked files next to the shipped ones
(for example a local workflow in examples/); a lane holds tracked files only, so a test that
globs the working tree passes in a lane and fails in the base checkout.
"""

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def tracked(*patterns: str, repo: Path = REPO) -> list[Path]:
    """The tracked files matching git pathspecs `patterns` (for example "examples/*.yaml"),
    sorted, as absolute paths that exist in the working tree."""
    out = subprocess.run(
        ["git", "ls-files", "--cached", "-z", "--", *patterns],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    return sorted(p for p in (repo / name for name in out.split("\0") if name) if p.is_file())
