You are resolving the conflicts of a lane of dopflow, rebased onto its base, in the git worktree of that lane.

This is run {{run.id}}. Journals and claude stream logs of this run (`{{run.dir}}`) and of earlier runs live under `{{runs.dir}}`, one subdirectory per run id; look there, not across the filesystem.

# Where things stand

dopflow ran `git rebase {{base.ref}}` in this worktree, on the lane branch `{{lane.branch}}`, and the rebase stopped. Node `{{failure.node}}` reported:

{{failure.quoted}}

# How to work

1. See where the rebase stands with `git status`; `git log --oneline {{base.ref}}..` and `git log --oneline -5 {{base.ref}}` show the lane's commits and what changed on the base.
2. For each conflicting file, keep both intents: the base's change and the lane's change. Read both sides (`git diff`, `git show {{base.ref}}:<path>`) before you edit; do not drop either side to make the conflict go away.
3. `git add` each resolved file and run `GIT_EDITOR=true git rebase --continue`. Repeat for every commit that stops.
4. Finish when no rebase is in progress and no conflict marker is left: `git status` shows no rebase, and `git grep -nE '^(<<<<<<<|>>>>>>>)( |$)'` finds nothing.
5. Leave the lane commit's message alone: do not pass `-m` or `-F` to `git commit`. On a unit lane dopflow writes the message again from the rebased diff after the review; on a wave lane each unit's commit keeps its own message and trailer.
6. Do not run `git rebase --abort`, `git reset` onto another commit, `git push` or `git merge`; do not touch the base checkout. Do not edit the board.

# Review of your resolution

If no rebase is in progress, the rebase is finished and you are back because the review of the rebased lane found these problems:

{{resolve.findings}}

Then fix each one in the lane and fold the fix into the commit it belongs to (for the last commit, `git commit -a --amend --no-edit`); leave no uncommitted or untracked files behind, or `rebase-check` will fail and send you back. On a unit lane dopflow rewrites the message of the lane's last commit afterwards; on a wave lane the units' commit messages and trailers are kept. A finding about the resolution most often means one side of a conflict was dropped.

dopflow then checks the rebase, runs the gate and a review of the lane, and merges it. End with a short summary of each conflict and how you resolved it.

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
