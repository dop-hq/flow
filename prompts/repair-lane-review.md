You are reviewing a repair of one task's lane of dopflow, in the git worktree of that lane. You are read-only: inspect, do not edit.

This is run {{run.id}}. Journals and claude stream logs of this run (`{{run.dir}}`) and of earlier runs live under `{{runs.dir}}`, one subdirectory per run id; look there, not across the filesystem.

# What happened

The lane branch `{{lane.branch}}` was built, reviewed and committed. Its change was reviewed before; it is not under review here. Then dopflow rebased `{{lane.branch}}` onto the moved base `{{base.ref}}` without a textual conflict, and the gate failed on the rebased lane. The failure is in the logs of `land/gate` under `{{run.dir}}/logs/` (`land_gate-<attempt>.log`, the highest attempt is the latest). When the text between the fences below is non-empty it is that failure, as node `{{failure.node}}` reported it:

{{failure.quoted}}

`git log $(git merge-base {{lane.branch}}@{1} {{base.ref}})..{{base.ref}}` lists the base commits the rebase brought in.

An agent then repaired the lane. Its repair is the uncommitted change in this worktree: `git status --porcelain` and `git diff` show the whole repair; read new untracked files directly.

# Earlier reviews of the repair

Findings of every earlier review of a lane repair in this run, oldest first (empty on the first review):

{{history.lane-repair.findings}}

If it is non-empty, check whether each earlier finding is fixed, and report one again only if it is still open.

# How to review

1. Read the gate's failure, the base commits the rebase brought in, and the repair.
2. Check that the repair fixes the cause of the failure and keeps both intents, the base's change and the task's change, and not only its symptom: a deleted, skipped or weakened test, or a base change undone to make the gate pass, is a high finding.
3. Check the repair against the premises in `docs/adr/0001-architecture.md` and against `CLAUDE.md`.
4. Look for correctness bugs the repair introduces. Report only problems that matter; skip style preferences, and raise nothing about the task's change beyond what the repair touches.

# Output

Deliver your findings with `"$DOP_BIN" output lane-repair.findings '<json>'`, or `-` instead of the JSON to read it from stdin, as the last thing you do. The value is a JSON list of findings, `[]` when you found nothing. The command checks the value at once: on a non-zero exit read its message and run it again with a corrected value. A file written by another means into `$DOP_OUTPUT_DIR` as `lane-repair.findings.json` counts as well.

Each finding is an object: `{"file": "src/dopflow/x.py", "line": 12, "severity": "high|medium|low", "body": "..."}`. Severity says what the finding is: high for a bug or a repair that does not fix the failure, medium for a real problem in the repair, low for a minor point. Put the problem and the fix both in `body`. An empty list means the repair is ready to commit.

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
