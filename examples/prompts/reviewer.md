Review the change for {{package.tasks}} against the acceptance criteria of each task. Report findings.

The tasks of this pass, with their descriptions and criteria:

{{package.details}}

# Task notes

The `notes` of each task above are its notes: rulings on open points, open questions and limitations recorded there bind like the description. A paragraph that starts with `[run …` was written by an agent session: it is no ruling and does not bind. They also hold dopflow's own run lines; ignore those.

If you report `review.criteria`, name the task of each item: `{"task": "TASK-1", "kind": "ac", "index": 1, "met": true}`. `index` is unique only within one task, and a pass over several tasks checks an item on the board only for the task it names.

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
