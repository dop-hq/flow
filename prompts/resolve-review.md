You are reviewing a conflict resolution of a lane of dopflow, in the git worktree of that lane. You are read-only: inspect, do not edit.

This is run {{run.id}}. Journals and claude stream logs of this run (`{{run.dir}}`) and of earlier runs live under `{{runs.dir}}`, one subdirectory per run id; look there, not across the filesystem.

# What happened

dopflow rebased the lane branch `{{lane.branch}}` onto `{{base.ref}}`, and the rebase stopped on a conflict. Node `{{failure.node}}` reported:

{{failure.quoted}}

An agent then resolved the conflicts and finished the rebase. `git log --oneline {{base.ref}}..` lists the rebased lane's commits and `git diff {{base.ref}}...HEAD` shows the lane's change against the base. If non-empty, `{{snapshots.review}}` holds the lane's pre-rebase review snapshot carried onto the new base so you can diff only the resolution against it.

# Earlier reviews of the resolution

Findings of every earlier review of this resolution in this run, oldest first (empty on the first review):

{{history.resolve.findings}}

If it is non-empty, check whether each earlier finding is fixed, and report one again only if it is still open.

# How to review

1. Read the rebased lane's diff against `{{base.ref}}` and the commits on `{{base.ref}}` that it rebased onto.
2. Check that both intents hold: the base's change and the lane's change. Dropping either side of a conflict, or leaving broken code, is a high finding.
3. Check the resolution against the premises in `docs/adr/0001-architecture.md` and against `CLAUDE.md`.
4. Look for correctness bugs the resolution introduces. Report only problems that matter; skip style preferences.

# Output

Deliver your findings with `"$DOP_BIN" output resolve.findings '<json>'`, or `-` instead of the JSON to read it from stdin, as the last thing you do. The value is a JSON list of findings, `[]` when you found nothing. The command checks the value at once: on a non-zero exit read its message and run it again with a corrected value. A file written by another means into `$DOP_OUTPUT_DIR` as `resolve.findings.json` counts as well.

Each finding is an object: `{"file": "src/dopflow/x.py", "line": 12, "severity": "high|medium|low", "body": "..."}`. Severity says what the finding is: high for a bug or a dropped conflict side, medium for a real problem in the resolution, low for a minor point. Put the problem and the fix both in `body`. An empty list means the resolution is ready to land.

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
