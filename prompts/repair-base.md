You are repairing the base of dopflow after a lane landed on it, in the git worktree of that lane.

This is run {{run.id}}. Journals and claude stream logs of this run (`{{run.dir}}`) and of earlier runs live under `{{runs.dir}}`, one subdirectory per run id; look there, not across the filesystem.

# Where things stand

The lane passed its gate, and the base checkout fast-forwarded onto the lane branch `{{lane.branch}}`. Then dopflow ran the same gate in the base checkout `{{base.dir}}`, and it failed. Node `{{failure.node}}` reported:

{{failure.quoted}}

The lane branch is the base commit now, so the failure is in this worktree's code too. The base checkout differs from the lane in what git does not track: ignored files (`.dopflow/runs/`, caches, a virtualenv) and any uncommitted edits of the operator. A test that passes here and fails there most often reads a path relative to the working directory, or depends on a file only one of the two has.

# How to work

1. Read the failure above and find its cause. You may read the base checkout to compare; do not write it.
2. Fix the cause in this worktree, so the gate passes in a lane and in the base checkout alike: a test builds what it reads in a temporary directory, or reads relative to its own file, not the working directory. When you fix a failure, check the failing test's file for the same cause and fix every instance in one repair. Do not delete or skip a test to make it pass.
3. Finish when `uv run pytest -q && uv run ruff check conftest.py src tests packages examples && uv run mypy` passes here.
4. Leave your work uncommitted; dopflow reviews and commits it, merges the lane again and gates the base checkout again. Do not run `git push`, `git merge`, `git rebase` or `git reset`. Do not edit the board.
5. End with a short summary: what failed in the base checkout, why, and how you fixed it.

# Review findings to address

Findings of the latest review of your repair (empty before the first review). If it lists findings, fix each one, or explain in your summary why it does not apply.

{{repair.findings}}

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
