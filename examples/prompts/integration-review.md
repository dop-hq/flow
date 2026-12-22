Review the integrated wave lane: the changes of every lane of wave {{wave.id}} together, as the diff against {{base.ref}}.
Look for what no single lane's review could see: lanes that contradict or duplicate each other, broken interfaces between them, tests that fail only together, and docs that no longer match the code.
Fix nothing yourself.
Deliver `review.findings`: one `{file, line, severity, body}` per problem, `[]` when there is none; the body says what is wrong and what a fix has to achieve.

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
