You are repairing a lane of dopflow after it was rebased onto its base, in the git worktree of that lane.

This is run {{run.id}}. Journals and claude stream logs of this run (`{{run.dir}}`) and of earlier runs live under `{{runs.dir}}`, one subdirectory per run id; look there, not across the filesystem.

# Where things stand

The lane was built, gated, reviewed and committed. Meanwhile the base moved, so dopflow rebased the lane branch `{{lane.branch}}` onto `{{base.ref}}`. The rebase went through without a textual conflict. Then the gate failed on the rebased lane. Node `{{failure.node}}` reported:

{{failure.quoted}}

The gate passed before the rebase, so the failure most likely comes from a semantic conflict: a change on the base and the lane's change merge cleanly but break each other. Examples: the lane renames a module or function that a test or module the base brought in still uses; the base changes a signature the lane calls.

To see what the base brought in: the lane branch's reflog holds its tip before the rebase (`{{lane.branch}}@{1}`), so `git log $(git merge-base {{lane.branch}}@{1} {{base.ref}})..{{base.ref}}` lists the base commits the rebase brought in (add `-p` or `--stat` to see their changes). `git log {{base.ref}}..` lists the lane's own commits.

# How to work

1. Read the failure above and find its cause in the commits the base brought in and the lane's change.
2. Fix the cause in this worktree so both intents hold: the base's change and the task's change. Bring a new base file in line with the lane's change (an import of a renamed module, a call to a changed signature) rather than undoing either side. When you fix a failure, check the failing test's file for the same cause and fix every instance in one repair. Do not delete or skip a test to make it pass.
3. Finish when `uv run pytest -q && uv run ruff check conftest.py src tests packages examples` passes here.
4. Leave your work uncommitted; dopflow reviews and commits it, then merges the lane. Do not run `git push`, `git merge`, `git rebase` or `git reset`, and do not touch the base checkout. Do not edit the board.
5. End with a short summary: what failed after the rebase, which base commit it came from, and how you fixed it.

# Review findings to address

Findings of the latest review of your lane repair (empty before the first review). If it lists findings, fix each one, or explain in your summary why it does not apply.

{{lane-repair.findings}}

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
