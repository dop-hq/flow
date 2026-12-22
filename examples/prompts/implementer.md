Implement {{package.tasks}} as one change. The lead task is {{task.id}}: {{task.title}}.

The tasks of this pass, with their descriptions and criteria (one task unless the unit was split into packages):

{{package.details}}

# Task notes

The `notes` of each task above are its notes: rulings on open points, open questions and limitations recorded there bind like the description. They also hold dopflow's own run lines; ignore those.

Address these review findings, if any:

{{history.review.findings}}

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
