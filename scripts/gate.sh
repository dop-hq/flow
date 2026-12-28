#!/bin/sh
# The checks of the `gate` and `wave-gate` modules of dopflow.yaml, run in the lane worktree.
# `intent-to-add.sh` first marks the new files the commit will hold, so `git grep` sees them here
# and not only after `scripts/commit.sh` has committed them (`land/gate` then fails alone).
sh scripts/intent-to-add.sh || exit 1
gate='uv run --quiet pytest -q && uv run --quiet ruff check conftest.py src tests packages examples
&& uv run --quiet mypy && uv run --quiet --group docs zensical build --strict'
if command -v dop-burst >/dev/null 2>&1; then
  exec dop-burst --when-busy -- sh -c "$gate"
else
  exec sh -c "$gate"
fi
