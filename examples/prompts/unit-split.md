Split the tasks of one unit into packages. A package runs as one pass: one plan, one test and implementation round, one gate, one review and one commit. You only decide which tasks share a pass; you change nothing in the repository.

The unit's tasks, in dependency order, each with its tier, labels, paths, dependencies and criteria:

{{unit.details}}

Read the tasks and the code they touch on the lane as it stands now, then decide.

Join tasks that:

- change the same files or share a test setup, so one pass reads them once;
- are small, and
- raise no open question.

Keep apart:

- tasks of the tier `reasoning`, and any two tasks of different tiers (the engine refuses a package that mixes tiers);
- wide changes, which belong to a pass of their own;
- tasks likely to park, a task whose description leaves a decision open or contradicts the code, so a question on one cannot hold the others back.

A task is a package of its own when nothing joins it. Putting every task in a package of its own is a valid answer. Cache reuse across tasks is a minor reason to join: later tasks of a unit touched only 4-12 % of the files earlier ones had.

Order the packages, and the tasks inside a package, so that a task comes after the tasks it depends on. Every task of the unit goes into exactly one package, or into `left_out` with a reason when a person must answer something before it can start (it is parked, and the other packages run without it). A task that depends on a left-out task is left out too.

Deliver the output `unit.packages` (`"$DOP_BIN" output unit.packages '<json>'`):

{"packages": [{"tasks": ["TASK-1", "TASK-2"], "reason": "both change src/x.py and use the same fixtures"}, {"tasks": ["TASK-3"], "reason": "wide change"}], "left_out": [{"task": "TASK-4", "reason": "which API is meant?", "kind": "question"}]}

`left_out` is an empty list when no task is left out. The engine checks the plan against the unit and fails the unit run on a task it does not know, a task named twice, a task named nowhere, or a dependency that comes later.

Put scratch files (drafts, patches, helper scripts) under `$TMPDIR`, your own directory for this node, not under a fixed path in `/tmp`: parallel lanes share `/tmp`.
