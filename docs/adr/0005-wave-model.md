# ADR-0005: One wave run fans out a pool step per unit

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-11 |
| **Amends** | [ADR-0001](0001-architecture.md), decision 1: the control steps gain `file-tasks` |
| **Relates to** | [ADR-0001](0001-architecture.md), P2, P3, P5, P6; [ADR-0004](0004-evidence-not-enforcement.md) |
| **Task** | TASK-0167 |

**Amendments**

| Changes | By | What changed |
|---|---|---|
| Decision 2, the P1 row | TASK-0252, 2026-12-20 | A unit of several tasks can split into packages before its first pass, and a pass runs one package. [Packages of a unit](#packages-of-a-unit) decides how a pool names the split, what it reads and delivers, what the per-task keys become, what parks, how `land_per` counts and how resume treats a split. |
| Decision 5 | TASK-0248, 2026-12-16 | A pool over `wave.units` with `intake: live` also takes in what the intake admits while it runs, journaled per unit (`pool_unit_added`); the default stays `fixed`. A resume reads the pool's units from the journal in both modes and goes on loading under `live`. The wave stays reproducible from its journal, the reason the option of reading the intake again on resume was rejected, because every loaded unit is journaled. A soft stop (TASK-0247) ends the loading. |

## Context

A build round has work that belongs to no single task: preparing the integration branch, a verify before the lanes start, an integration review and a full verify after they landed, and a fix phase for what the review found.
The workflow format has a `pool` step for this, but the engine runs a pool's flow once, in the task's lane, and never reads its `items`.
The fan-out is the scheduler's: one run and one lane per board task (the spike `docs/spikes/workflow-engines.md`, *Found on the way*).
The wave-wide steps of a build workflow therefore run once per task and see only that task, and a fix phase has nothing to fan out over.

Three ways out were on the table: describe today's pool and leave it, fan out per unit inside one run, or have the scheduler run wave-wide steps before and after a batch of tasks.
This ADR takes the second, the **wave model**.
It ends the rule "one run, one task, one lane".

## Decision

The wave model, drawn for `examples/build.yaml`:

```mermaid
flowchart TB
    subgraph W["wave run, on the wave lane"]
        PRE["prepare, baseline-verify"] --> P1{{"build-lanes: pool, items: wave.units"}}
        P1 --> U1["unit run U1, own unit lane"]
        P1 --> U2["unit run U2, own unit lane"]
        P1 --> U3["unit run U3, own unit lane"]
        U1 & U2 & U3 -->|"each lands on the wave lane when it ends ok"| MID["lanes-verify, integration-review, fix-triage, file-fixes"]
        MID --> P2{{"fix-lanes: pool, items: fix.created"}}
        P2 --> F1["unit run F1"]
        P2 --> F2["unit run F2"]
        F1 & F2 -->|"land on the wave lane"| FIN["final-verify, finish"]
    end
    B1[("base")] -->|"cut the wave lane"| PRE
    FIN -->|"scheduler.land: the wave lands once"| B2[("base")]
```

1. **A workflow with a pool runs as one wave run.**
   A workflow whose entry flow reaches a pool step is a wave workflow: `dop run` starts one **wave run** on a **wave lane** cut from the base, and its steps before and after a pool see every unit of the wave.
   A workflow without a pool keeps one run per unit.
   At most one wave runs per runs directory.
2. **A pool starts a run per unit.**
   Each **unit run** has its own journal and its own lane, cut from the wave lane's head when it starts.
   Resume, session continuity (P6), `dop report`, `dop audit` and the commit trailers then work per unit run as they work per run today.
   A unit run of several tasks walks the flow once per pass, and a pass runs one package: a task by default, or the tasks a split joined ([Packages of a unit](#packages-of-a-unit)).
3. **Units land on the wave lane, and the wave lands once.**
   A unit run that ends ok lands on the wave lane; the wave lands on its base after its entry flow ends ok.
   A task's `landed` transition waits for the wave's landing, so no task reads done while its change has not reached the base.
4. **A pool's items are units of board tasks, and every task passes the intake.**
   Items come from the built-in `wave.units` or from a declared output that lists task IDs (P3).
   When a pool starts, dopflow reads each task again through the `TaskProvider` and checks it with the intake rules: the board's state decides, never the output that named the task.
5. **A pool fixes its units when it starts.**
   The wave journal records them, and a resume reads them from it.
   A running pool changes only through operator commands the wave journal records.
6. **A failing unit leaves the wave running.**
   Its siblings go on, its unit does not land, and the pool ends ok with declared outputs that name the landed and the not-landed units, so later steps branch on them (P3).
7. **The board is written only by a step the workflow declares.**
   A control step `type: file-tasks` hands a node's task drafts, the `TaskSpec` model of `dopflow.protocols`, to `TaskProvider.create_task` and delivers the created task IDs.
   A triage step, not the core, turns review findings into drafts: grouping findings, a fix task's status and its labels need a decision.
   `task.park` stays an output with an effect: it is the node's outcome, like an exit code, and its board write is the `parked` transition the workflow declares.
8. **dopflow's own engine carries the wave model**, on the run-state object of TASK-0166.
   DRAFT-0003 describes the seam an execution backend would sit behind, and a SpiffWorkflow backend stays possible behind it.
   The spike found that SpiffWorkflow would carry only the walk across the parallel instances, about 420 lines; lanes, the journal, resume, the failure rule, concurrency and landing stay dopflow's code either way.

## Premise check

| Premise | How the wave model holds it |
|---|---|
| P1 | Sessions stay opaque; each pass of a unit runs its own sessions, and a pass runs one package, which is one task unless a split joined several. Acting on a running unit run waits for its own ADR (TASK-0183) and runner capabilities. |
| P2 | Fan-out, lanes, landing order, the journal and resume are step order, workspaces and cross-session state: dopflow's to decide. |
| P3 | Items come from `wave.units` or a declared, schema-valid output; the pool's results are declared outputs. |
| P4 | Lanes come through the configured `WorkspaceProvider`; a `file-tasks` step writes the board only where the workflow declares one. |
| P5 | Units come through the `TaskProvider` and lanes through `WorkspaceProvider.acquire`, unchanged; fix tasks reach the board through `create_task`, so the triage knows no board. |
| P6 | Each unit run keeps its runner and model across resumes and quota waits. |

The four-question test: the wave model acts on no tool call and no agent context, needs no adapter's internals, branches only on exit codes and declared outputs, and changes nothing in the environment without a setting.

## Considered options

- **Describe today's pool in the reference and leave it.**
  Rejected: wave-wide steps would keep running once per task and seeing one task.
- **Scheduler-level waves**, the scheduler running wave steps before and after a batch of tasks.
  Rejected: it adds a second place where steps run, outside any run's journal.
- **Units land directly on the base.**
  Rejected: a final verify could turn red after the units are on the base, and a wave-wide commit step has no workspace of the wave to commit in.
  Integrating units on a build branch per wave avoids breaking the base mid-wave.
- **One journal with a scope per unit.**
  Rejected: every reader (`dop report`, `dop audit`, `dop tail`, `dop status`) would split a run by unit, where a run per unit reuses resume, reports and trailers as they are.
- **A pool item as any JSON value.**
  Rejected: an item without a task has no transitions and no board lifecycle, and a lane is a unit's.
- **`landed` when a unit reaches the wave lane.**
  Rejected: a task would read done while its change never reaches the base if the wave fails.
- **Reading the intake again on resume.**
  Rejected: a wave would no longer be reproducible from its journal.
- **Units from an output skip the intake.**
  Rejected: a triage marks some fix tasks as needing a person, and only the intake keeps those out of the fix lanes.
- **An output whose name makes the core write the board** (any `<name>.tasks` creates tasks after its node, as `task.park` parks).
  Rejected: the write would not show in `workflow.yaml` or in its diagram.
- **The core creates a task per finding.**
  Rejected: grouping findings, the status of a fix task and its labels need a decision, which is the triage's.
- **The triage writes the board live with `dop board create` (TASK-0007).**
  Rejected for waves: the broker does not exist, and a resumed session cannot tell which tasks it already created.
  TASK-0007 waits for the `file-tasks` step and reuses its creation path.
- **The wave model only with a SpiffWorkflow backend.**
  Rejected for the reasons in decision 8.

## Consequences

- **Run**, **Pool** and **Lane** change meaning in `CONTEXT.md`, and **Wave**, **Wave run** and **Unit run** join it, when the wave model ships.
- Units of several tasks (`units.by: parent` or `label`), which the scheduler refuses, run in a wave; the scheduler mode keeps refusing them.
- Pausing, resuming or cancelling a single running unit run needs a control channel to the running process and gets an ADR of its own (TASK-0183).
- dopflow's own board speaks of waves for `dop run` batches in scheduler mode; the word fits again once `dopflow.yaml` becomes a wave workflow.
- The board's `adr:0005` label lists the tasks that build the wave model.
- A unit run of several tasks may run packages ([Packages of a unit](#packages-of-a-unit)); `CONTEXT.md` gains **Package**.

## Packages of a unit

A unit run walks the pool's flow once per task, so each task pays for its own plan, reviews and gates, and no step sees the unit as a whole.
Small tasks on the same files then cost mostly process: in a measured run, one small task spent $3.43 on plan and key review and $0.53 on the implementation.
A **package** is the tasks that run as one pass: one plan, one test and implementation round, one gate, one review, one commit.
The unit's tasks are split into packages by a step the workflow declares; without one, every task is a package, and a unit of one task is one package.

```mermaid
flowchart LR
    CUT["cut the unit lane from the wave lane"] --> SPLIT{{"split: reads every task on the lane tip"}}
    SPLIT -->|"unit.packages, checked by the engine"| PLAN[("unit_planned in the unit run's journal")]
    PLAN --> PA["pass for package 1: T-1 + T-2"]
    PLAN --> PB["pass for package 2: T-3"]
    PA --> PB
    PB -->|"land once, or after each pass"| WL[("wave lane")]
    SPLIT -.->|"left_out: parked, the rest runs"| PARK["T-4 parks"]
    PA -.->|"task.park: the package parks, the unit stops"| STOP["later packages wait, the lane stays"]
```

Placement (ADR-0001, "Where a feature goes"): the mechanism is core, the choice is the workflow's.
The core carries the split step, the check of its output, the journal of the plan and the pass over a package.
Which tasks to join is the split module's prompt (an `agent` or `exec` module, so a rule script works as well as an LLM), and the workflow declares the module; it can do without one.
The default, one package per task, keeps the behaviour of a workflow without the step.

### How a pool names the step, what it reads and what it delivers

- A pool step takes `split: <module>`.
  The module declares the required output `unit.packages` (an engine-defined output, like `task.park`) and no `task.park`: the split runs before any task of the unit has started.
- A unit run of two or more tasks runs the module once, as the node `<pool flow>/split`, on the unit lane as it stands, before its first pass and before any task's `start`.
  It reads the lane through its workspace like any node (the example module is `read-only`), so a kept lane's earlier work is in what it sees.
  A unit run of one task runs no split.
- The split runs as the node `<pool flow>/split`, so no flow of a workflow with a `split` names a step `split`.
- It reads the unit through the context: `{{unit.tasks}}` is still the IDs, and the new `{{unit.details}}` holds every task of the unit in pass order as `{id, title, description, kind, tier, labels, paths, dependencies, criteria, dod, flow}` (`flow` is the flow its experiment arm walks).
  Criteria and definition-of-done items are `{number, text, verifier}`.
- It delivers `{"packages": [{"tasks": [id, …], "reason": "…"}, …], "left_out": [{"task": id, "reason": "…", "kind": "question"}, …]}`: the packages in the order they run, each with its tasks in the order the pass works them, and the tasks left out (`left_out` defaults to an empty list; `kind` defaults to `question`).
  The first task of a package is its **lead**.
  The shape is checked like any declared output (P3), and `dop output unit.packages` checks it in the session.
- The engine then checks the plan against the unit, and a plan it refuses fails the unit run before anything starts (P3): the tasks keep their board status, the unit does not land, and its siblings go on.
  - Every task named belongs to the unit, and each is named once, in a package or in `left_out`.
  - Every task of the unit is named: a split leaves a task out only by saying so in `left_out`.
  - At least one package remains.
  - A task comes after the tasks of the unit it depends on, in its package and across packages, and no remaining task depends on a left-out one.
  - A package holds tasks of one tier and of one experiment arm, so the route and the flow of the whole pass are defined: the arms agree when each task has the same flow and the same arm in every enabled experiment, whatever the arms differ by (`flow`, `account` or `model`).
- The engine journals `unit_planned` (`source: split`, the packages with their reasons, `left_out`) and the node's own events.
  Without `split:` it journals nothing: one package per task is today's unit run.

Rejected: falling back to one package per task when the split fails or is refused.
A fallback would hide a split that does not work, and the workflow could not tell the two runs apart; a pool that wants the default leaves `split:` out.

### What replaces the task in a pass over several tasks

The lead task stands for the pass.
`{{task.*}}`, `$DOP_TASK_ID`, `{{task.tier}}` and the pass's experiment arm are the lead's, and because the engine refuses a package that mixes tiers or arms, they hold for every task of the package.
A pass over several tasks also has `{{package.id}}` (the lead's ID), `{{package.tasks}}` (the IDs in order), `{{package.ids}}` (the same, comma-separated), `{{package.details}}` (the entries of `{{unit.details}}` for the package) and `$DOP_TASK_IDS` (the IDs, comma-separated).
A pass over one task has the same keys with that one task.
A wave step has none of them, as it has no task.

Rejected: an empty `{{task.*}}` in a package, as in a wave step.
Every per-task key below (sessions, rounds, history, snapshots, node keys) needs one ID, and exec modules and scripts written against `$DOP_TASK_ID` keep working.
A prompt that must show every task of the pass reads `{{package.details}}`.
Rejected: the highest tier of the package, because the policy's tiers are names without an order.

### What the keys held per task become

| Key | In a package |
|---|---|
| node keys, sessions, sticky routes, edge rounds, `history`, snapshots | held per package, under the lead's ID: `<lead>::<node>`; the node events carry the lead's `task_id` |
| `dop reset <task>` | a reset of any task of the package starts the package's rounds again (journaled on the lead), and the pass spends the resets of all its tasks |
| experiment arms | one per package: the lead's, and the engine refuses a package that mixes arms |
| board transitions (`start`, `success`, `landed`, `failure`, `exhausted`, `parked`) | per task: every task of the package gets each, with its own comment and `board_transition` event |
| criteria | per task: only an item that names its task is checked on the board for that task (below) |
| `pass_ended`, `met_criteria`, `landed_tasks`, `task.runs` | per task |
| commit trailers | dopflow adds none; the commit module writes `Dopflow: <ids> | <run id> | …` with the first field naming every task of the package, comma-separated, lead first (`{{package.ids}}`), so each commit names its tasks |
| `dop report` | one entry per task; the nodes, cost and commit are the lead's, and each task of a package carries `package: {lead, tasks}`; the run lists `packages` and `left_out` |
| `dop audit` | reads the list in the trailer, and a commit of any task of a package resolves to its package: the report and journal events of all its tasks |

### `review.criteria` names the task of each item

`index` is unique only within one task, so an item carries `task`.
In a pass over one task `task` is optional and, when given, names that task.
In a package of several tasks an item counts only for the task it names, and an item without `task` counts for none: that task's criterion stays open, the `landed` transition falls back to `success` with a note naming it (as for any open criterion), and no task is checked on the verdict of another.
An unattributed verdict is not wrong output, so the engine does not fail the node on it; what it fails is the safe way.

### What parks

- **At the split.**
  A task the split cannot send into a package needs a person first, for instance a description that leaves a decision open.
  It goes into `left_out` with a reason, and the unit run applies the `parked` transition to it (reason, `kind`) before the first pass; the other packages run without it, the unit can land, and the task is not in `landed_tasks`.
  A split cannot leave a task out silently: the engine refuses it (above).
- **During a pass.**
  A node that delivers `task.park` stops its pass, as for a single task.
  Every task of the package gets `parked` with the park's reason, and a person reads the question there (a prompt for a package asks the session to say which task asked).
  The unit run ends parked: packages whose passes ended ok keep `success` and, with `land_per: task`, stay landed on the wave lane; later packages do not start and keep their board status; the unit does not land and the lane stays with the work of every pass, the parked package's included.
  A later unit run of the unit continues on that lane and plans again over the tasks the intake admits.
  A failed pass, or one that ran out of loops, stops the unit the same way, with `failure` or `exhausted` for every task of the package.
  Finished work is never lost: an ended pass's tasks keep their transition, its change sits on the lane or on the wave lane, and the journal holds it.
- Rejected: parking only the task that asked.
  The package's other tasks would stay `in_progress` with their work on the lane, a status the intake does not admit, so nothing would pick them up again.
- Rejected: dropping the asking task from the package and finishing the pass without it.
  The session that parked ended its node without the node's other outputs, and the lane holds its partial change, which the package's commit would carry.
- Rejected: running the remaining packages after a park.
  The lane holds the parked package's partial work, which would land with the unit.
  A split that keeps tasks likely to park apart bounds the cost of the stop: the package, not the unit.

### How `land_per` counts

`land_per` counts passes.
`unit` (the default) lands the unit once after its last pass, all packages in one landing; `task` lands after each pass, so each package lands on the wave lane before the next starts.
A package is the smallest thing that lands because it makes one commit; the key keeps its name, and a pass over one task is one task.
The workflow chooses it, the default stays `unit`.

### Resume, a kept lane and `intake: live`

- **Resume.**
  A resumed unit run reads its packages from `unit_planned` and does not run the split again, however the board changed since: the plan is part of what the journal reproduces (P6, as for the pool's units, decision 5).
  It starts the tasks of the package it continues that have not started, applies the `parked` transition of a left-out task only if the journal holds none, and continues the sessions of the interrupted pass.
  A split interrupted before its plan was journaled replays the split node from the journal.
  A unit run that began its passes without a plan (the workflow gained a `split:` while it was interrupted) goes on with one package per task.
- **A kept lane.**
  A later unit run of a unit whose earlier run stopped is a new run and plans anew, over the tasks the intake admits now, on the lane tip, which holds the earlier packages' work.
  The tasks of earlier packages that ended ok are not in it; a dependency on one counts as met, as before.
- **`intake: live`.**
  A split is final for its unit run.
  A unit run does not take in further tasks; a task the intake admits later for a unit that ended, or that already landed, runs in a unit run of its own, which splits those tasks anew.

### Premise check for packages

| Premise | How packages hold it |
|---|---|
| P1 | The split is one more `agent` or `exec` node; a pass is a session sequence as before, and dopflow does not look inside a session. The package gives the session a task list, nothing else. |
| P2 | The split's order, the check of its output, the journal of the plan, the per-task board writes and landing are deterministic or cross-session: dopflow's. Which tasks belong together is a judgment, and it stays in the module's prompt. |
| P3 | The plan is a declared, schema-valid output; the engine branches on its validity and refuses a plan that does not hold. `left_out` and `review.criteria` items name tasks by ID, never by text. |
| P4 | A workflow that declares no `split:` changes nothing; the split writes the board only through the declared `parked` transition. |
| P5 | The engine moves task IDs and generic task data between the board and the split; the module knows no board. `{{unit.details}}` is the provider-neutral `Task`. |
| P6 | The plan is journaled, so a resume, a quota wait and a takeover keep the same packages; sessions stay per package under the lead. |

The four-question test: the split acts on no tool call and no agent context, needs no adapter's internals, branches only on an exit code and a declared output, and changes the environment only through a transition the workflow declares.

### Options considered for packages

- **One package per task, with no split step** (today).
  Rejected: it leaves the cost of small related tasks as it is.
- **The core joins tasks by a rule** (shared paths, labels).
  Rejected: which tasks to join is a judgment two projects make differently; it is the workflow's prompt.
- **A step in the pool's flow instead of a pool key.**
  Rejected: the flow walks once per pass, and the split must run once per unit run, before the first pass, with no task started.
- **`split` outside the unit run, in the wave run.**
  Rejected: it would not see the unit lane's tip, which a kept lane has advanced.
- **Each task of a package keeps its own session keys.**
  Rejected: a pass has one session sequence, so the keys that follow it have one owner.
