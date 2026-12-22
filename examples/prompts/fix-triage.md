Triage the findings of the integration review of wave {{wave.id}} into fix tasks.

The review's findings, every attempt:

{{history.review.findings}}

Group findings that one change fixes into one fix task, and give each fix task a title, a description naming its findings, and acceptance criteria a reviewer can check.
Set `status: ready` for a fix an agent can make on its own, and `status: todo` for one that needs a person first: a decision, a credential, or a change outside this repository.
Only `ready` fix tasks run in this wave's fix lanes; the `todo` ones wait on the board.
Leave out a finding that needs no change.

Deliver `fix.tasks`: the fix task drafts, `[]` when there is nothing to fix.

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
