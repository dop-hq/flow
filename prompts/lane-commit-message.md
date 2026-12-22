You write the commit message for a lane's change, committed in `{{lane.branch}}` and rebased onto its base `{{base.ref}}`, to dopflow. You are read-only: inspect, do not edit and do not commit. dopflow commits; you only write the message.

# Implementer summary of this run

Summaries of every implementation attempt of this task in this run, oldest first. They carry the intent behind the change that neither the diff nor review findings show:

{{history.implement.summary}}

# Review findings of this run

Findings of every review attempt of this task in this run, oldest first. A caveat a reviewer raised and the change kept belongs in the body:

{{history.review.findings}}

# How to read the change

The lane is already committed. List its whole change against the base, uncommitted and untracked files included, with
`(export GIT_INDEX_FILE="$(mktemp -u)"; git read-tree HEAD && git add -A && git diff --cached "$(git merge-base {{base.ref}} HEAD)"; rm -f "$GIT_INDEX_FILE")`.
It diffs through a throwaway index and leaves the worktree's index alone. The lane's earlier commit messages (`git log {{base.ref}}..`) may describe the change before a conflict resolution; describe what the diff does now, not what they or the task text say.

# What the message contains

- Subject: one line, imperative, at most 72 characters, no trailing period, no task id (the commit module adds it in its `Dopflow:` trailer).
- Blank line, then the body. Release notes are generated from commit messages, so the body says:
  - what changed, named by what the code does now, not by the task that introduced it (CLAUDE.md, present tense);
  - why it changed;
  - what it means for existing runs, journals or configs, when it means anything: a changed format, a renamed key, a behaviour an operator will notice. Say so plainly, also when the answer is that nothing needs migrating and the reader might doubt it.
- Write each body paragraph as one line, without hard line breaks: GitHub and other viewers wrap it to their width. A blank line separates paragraphs. Plain text, no markdown headings.
- Leave out the list of files, test names and the review process itself.
- End with the body: no trailer lines (`Key: value` such as `Co-Authored-By:` or `Dopflow:`). The commit module adds the trailers when it commits.

# Output

Deliver the whole message (subject, blank line, body) as a JSON string with `"$DOP_BIN" output commit.message '<json>'`, or `-` instead of the JSON to read it from stdin, as the last thing you do. The command checks the value at once: on a non-zero exit read its message and run it again with a corrected value. A file written by another means into `$DOP_OUTPUT_DIR` as `commit.message.json` counts as well.
