# dopflow

dopflow drives tasks from a board through a declarative workflow, one isolated lane per task, by
starting sessions on external runners and deciding only what happens between those sessions.

## Language

### Work

**Board**:
Where tasks live as the user sees them (a Backlog.md folder, a GitHub project, a Jira board).

**Task**:
One item on a board that dopflow can carry through a workflow. `task` is the canonical term.

**Unit**:
A set of tasks dopflow schedules together under shared rules, such as running one after another on
the same lane. Which tasks form a unit is decided by configurable rules (parent task, label, …);
without one, every task is a unit of its own.

**Package**:
The tasks of a unit that run as one pass of its unit run: one plan, one test and implementation round, one gate, one review and one commit. A pool's `split` module splits a unit of several tasks into packages; without one every task is a package. The first task of a package is its lead, whose ID the pass's sessions and edge rounds are held under.

**Intake**:
The configurable rules that decide which tasks dopflow picks up from a board, such as a status
plus a label.

**Canonical status**:
dopflow's own lifecycle state of a task (`todo`, `ready`, `in_progress`, `in_review`, `done`,
`blocked`), derived from the board's own status and labels by configurable rules. `todo` means not
yet released for work; `blocked` means waiting on something.

### Workflow

**Workflow**:
The checked-in definition of what runs: modules plus named flows, one of them the entry.

**Base workflow**:
A workflow file another one names with `extends` and is merged over. Unrelated to the git base a
lane is cut from.

**Flow**:
An ordered list of steps.

**Module**:
A reusable node definition (`exec` or `agent`) referenced by steps.
An `exec` module's logic lives in its command: the command maps exit codes to its own exit status
and prints its declared outputs as JSON on stdout; the workflow branches on those with `when:` and edge
conditions. The workflow carries no inline script (ADR-0001 P3), so this is how a *decision node* is
built.

**Step**:
One use of a module inside a flow, or a control step such as a pool or `file-tasks`.

**Node**:
A step being executed for one task in one run; identified as `flow/step`.

**Task draft**:
A task that a node describes in a declared output (a `TaskSpec`) and a `file-tasks` step creates on
the board through the task provider.

**Pool**:
A control step of a wave run that starts one unit run per unit, at most its `concurrency` at once,
and delivers which units landed on the wave lane and which did not. Its `items:` names the units; a
pool's items are units, and *item* names no concept of its own.

**Wave**:
The units one wave run integrates on its wave lane and lands together. A wave has no task of its
own.

**Edge**:
A declared, bounded jump inside a flow (`on_fail`, `on_findings`): from which step, under which
condition, to which target, at most how often. A run *takes* an edge.

**Review**:
A role, not a node type: a session whose declared output is `review.findings`, whichever runner
performs it (a harness, an external tool, a person's pull-request review).

### Execution

**Run**:
One execution of a workflow, recorded in its journal and resumable from it. A run is either a wave
run or a unit run; the scheduler mode of a workflow without a pool keeps its run per unit.

**Wave run**:
The run of a wave workflow's entry flow and its land flow, on the wave lane. Its steps before and
after a pool see every unit of the wave (`wave.id`, `wave.units`), never a task.

**Unit run**:
The run of one unit through a pool's flow and the land flow, started by a wave run's pool, with its
own journal and its own unit lane cut from the wave lane's head.

**Journal**:
The append-only event log of a run; the source of truth for resume and audit.

**Lock**:
A name a node holds while it runs; nodes holding the same lock never run at the same time, across all lanes.
The policy can count a lock above 1, and a lock it counts holds across every run on the machine.

**Slot**:
One of the places an account's `max_concurrent` or a counted lock has on a machine; every `dop` process on it shares them.

**Attempt**:
One execution of a node within a run: the index into that run's journal that replay, per-attempt
files and snapshot refs use. A node runs again, as a new attempt, each time the run takes an edge
back to it. Where stats or board comments read attempts across runs, the run is named beside the
attempt.

**Round**:
One taking of a bounded edge (`on_fail` or `on_findings`) for `(task, node, edge kind)`. The round
count belongs to the task across runs by default (`rounds.across_runs: keep`), so `max` holds over
a new `dop run` unless earlier work was discarded or `dop reset <task>` started the rounds again.

**History**:
A task's declared outputs in a run, per node and per attempt, in order; derived from the journal
and readable by later nodes. The journal records everything that happened; the history holds only
the outputs.

**Evidence**:
What the journal and its exports show an assessor of a project's process: which task a change
served, under which configuration it ran, what checked it and with what result. dopflow supplies
evidence and leaves the process itself to the workflow (ADR-0004).

**Actor**:
The person behind an operator action in a run (start, resume, close, a park's answer, an accepted
configuration change), recorded only when the workflow asks for it. A session is never an actor.

**Session**:
One invocation of a runner for one node: a request goes in, a result comes out, and what happens
in between belongs to the runner.

**Runner**:
An external system that executes sessions: a harness, a local shell for `exec` nodes, or a remote
executor.

**Harness**:
A runner that executes LLM agent sessions (`claude`, `agy`).

**Opt-in account**:
An account with `opt_in: true` in the policy, such as one billed per token. It runs in an
automatic route only when the run allows its harness (`--allow-harness`), never in an experiment
arm, and always with an explicit `--harness`.

**Adapter**:
dopflow's own plugin code that speaks to something outside it: a runner adapter to a runner, a task
provider to a board. The runner or board is not dopflow's code; the adapter is.

**Async runner**:
A runner whose sessions outlive a dopflow process, such as a pull-request review; its session parks
the lane until a signal arrives.

**Signal**:
An external event an async runner reports, such as a review being submitted, that resumes a parked
session.

**Access level**:
What a node declares it may change: `read-only`, `worktree-write`, `lane-push`, or `base-write`
(the base checkout, without credentials).

**Output**:
A named, schema-checked value a session returns and the flow may branch on, such as
`review.findings`.

**Transition**:
A change of a task's canonical status, declared in configuration with the criteria that trigger it
(start, success, landed, failure, exhausted, parked).

**Handover**:
Moving a task's node from one runner to another mid-run, built only from what dopflow owns. Its
modes are *takeover* (the new runner continues the work in progress), *restart* (fresh from a reset
lane) and *park* (wait for the original runner).

**Park**:
Suspending a lane or unit with its work kept, until a condition releases it: the original runner
is available again, a signal arrives, or a person releases it. A node *parks its task* by
delivering the output `task.park` (`{reason, kind}`) when only a person can answer a question: the
run ends `parked`, neither ok nor failed, and applies the `parked` transition.

### Cost

**Account**:
Billable access to a runner, a subscription or a pay-per-token API key, with its models, its
concurrency and its quotas. A route is an ordered list of accounts. policy.yaml lists them under
`accounts:`; its older key `pools:` still loads, with a deprecation warning. Not the same as a
*pool* step.

**Quota**:
A limit on an account's use: a provider's usage window (five hours, seven days) or a limit the user
sets (cost, time).

### Isolation

**Lane**:
The isolated line of work for one unit, or for a wave: a workspace plus its branch.

**Wave lane**:
The wave run's lane, cut from the base the wave starts on. Its units land on it, and it lands on
its base once.

**Base**:
The branch a lane is cut from and lands onto; its checkout is the *base checkout*. It is relative:
a unit lane's base is its wave lane, and the wave lane's base is the base the wave started on.

**Workspace**:
The directory a lane's sessions run in.

**Worktree**:
The git implementation of a workspace.

**Land**:
Bringing a finished lane onto its base, through the flow `scheduler.land` names: in dopflow's own
workflow a rebase, conflict resolution by an agent, gate and review again, and a fast-forward merge.
A unit lane lands on the wave lane; the wave lane lands on its base. The task transition `landed`
means the task's change is on the wave's base.

**Keep**:
Saving a lane's uncommitted work to create-only refs under `refs/dop/kept/*` before the lane is
reset, so nothing is lost.
