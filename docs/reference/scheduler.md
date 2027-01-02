# Scheduler

`dop run <workflow.yaml>` runs a workflow in one of two modes:

- A workflow whose entry flow reaches a `pool` step is a wave workflow, and `dop run` runs it as one wave run ([Waves](#waves)).
- A workflow without a pool runs in scheduler mode: without `--only` the scheduler works through the board, one lane and one run per unit, and `dop run --only <task-id>` runs one task.
`<task-id>` is any spelling the task board knows, such as `task-7` for `TASK-7` on a Backlog.md board: the lane, the journal and the board name the task as the board spells it, and an id the board does not know stops the run before a run directory or lane exists.

The `scheduler` key of `workflow.yaml` holds `land`, `land_branch`, `release_landed` and `concurrency`.

`dop plan` names the effective lane count and its source, or for a wave workflow each pool's `concurrency`; `dop status` shows the scheduler or the wave while it runs ([runs.md](runs.md)).

## Waves

A wave is the set of units one wave run integrates on its wave lane and lands together.
`dop run` on a wave workflow starts one wave run, on a wave lane `wave-<run-id>` cut from the [base of the run](#the-base-of-a-run).
Its pool steps start a unit run per unit, each on its own unit lane cut from the wave lane's head, and each unit run that ends ok lands on the wave lane.
After its entry flow ends ok, the wave lands once on its base.
The wave for `examples/build.yaml`:

```mermaid
flowchart TB
    subgraph W["wave run, on the wave lane"]
        PRE["prepare, baseline-verify"] --> P1{{"build-lanes: pool, items: wave.units"}}
        P1 --> U1["unit run U1, own unit lane"]
        P1 --> U2["unit run U2, own unit lane"]
        P1 --> U3["unit run U3, own unit lane"]
        U1 & U2 & U3 -->|"each lands on the wave lane when it ends ok"| MID["lanes-verify, fixme-commit, integration-review, fix-triage, file-fixes"]
        MID --> P2{{"fix-lanes: pool, items: fix.created"}}
        P2 --> F1["unit run F1"]
        P2 --> F2["unit run F2"]
        F1 & F2 -->|"land on the wave lane"| FIN["final-verify, finish"]
    end
    B1[("base")] -->|"cut the wave lane"| PRE
    FIN -->|"scheduler.land: the wave lands once"| B2[("base")]
```

The wave run:

- `wave.units` are the units the intake admits when the wave starts, in board order, and the wave journal's `run_started` records them; `dop run --only <task-id>` runs a wave of the unit that holds that task, which the intake must admit.
- The wave's steps run once each, on the wave lane, and read `{{wave.id}}` (the wave run's id) and `{{wave.units}}`, never a task ([workflow.md](workflow.md#pools-and-waves)).
- When the intake admits no task, no wave starts.
- At most one wave runs per runs directory, and `dop run` refuses to start one while a scheduler or another wave runs there.
- A wave runs every `units.by`; a unit of several tasks runs its tasks one after another on its unit lane ([workflow.md](workflow.md#units-of-several-tasks)).
- A wave run in which no unit landed on the wave lane runs no land flow: it journals `land_skipped`, `dop run` says so, and the wave run ends ok without landing, so nothing blocks the next wave.
  Its wave lane is released like a landed one, and stays when the wave's own steps left commits or changes there ([Lane release](#lane-release)).
- An interrupted wave run is continued from its journal by `dop run` and `dop resume`, a failed one by `dop resume` once you repaired its wave lane; `dop run` starts no new wave while a failed one is neither landed nor closed, and `dop close <run-id>` closes a wave run with its open unit runs ([runs.md](runs.md#wave-resume)).

A pool step:

- forms its units when it starts: it reads each task its `items` names (`wave.units` or a declared output listing task IDs) again through the task provider, keeps out every task the intake refuses, and journals its units and each task it kept out with the reason (`pool_started`; [workflow.md](workflow.md#pool-items));
- starts a unit run per unit, among the units that may start now in the pool's `order`, at most `--concurrency <n>` (when given) else its `concurrency` (default 1) at once, capped by the combined `max_concurrent` of the accounts as in scheduler mode; an empty list starts none;
- starts a unit whose dependency is a unit of the pool only once that unit has landed on the wave lane, and one whose dependency landed on the wave lane in an earlier pool at once, and with `conflict_rule: hard-paths` keeps units with overlapping paths apart unless `dop move <task>` lifted the path rule for that waiting unit ([runs.md](runs.md#dop-move)); a dependency outside the wave must be `done`, as the start rules say ([tasks.md](tasks.md#start-rules));
- orders the units that may start by `order: critical-path` (default) or `order: board`: with `critical-path` the unit with the highest rank starts first, where the rank is the length of the longest chain of pool units that depend on it, directly or transitively, each unit counting 1; ties go to the unit with more transitive dependants, then to board order; `board` starts units in the order of `items`; the rank reads only `Task.dependencies` within the pool; a high-ranked unit whose paths overlap a running unit waits under `conflict_rule: hard-paths`, and the next startable unit by rank starts;
- takes the order from `dop run --order critical-path|board` over the step's `order` for that wave run; `pool_started` journals `order` and `order_source` (`workflow` or `cli`), a resume keeps the order the pool started with unless `--order` is given again, and then journals `pool_order`; `dop plan` prints each pool's start order with every unit's rank and number of transitive dependants, by the function the pool calls (`--order` applies to `dop plan` too);
- with `intake: live`, or once on `dop wave refresh`, takes in what the intake admits while it runs ([workflow.md](workflow.md#live-intake));
- accepts live changes from `dop wave add <task>`, `dop wave drop <task>`, `dop wave move <task> --up|--down` and `dop wave refresh`, each polled from `<runs-dir>/<wave-run-id>/wave_commands.jsonl` and journaled on the wave run (`pool_unit_added`, `pool_unit_dropped`, `pool_unit_moved`; [runs.md](runs.md#dop-wave));
- ends ok when every unit ended or can no longer start, and delivers `<pool id>.landed` and `<pool id>.not_landed`, lists of unit IDs that the steps after it read in templates and branch on with `when:`.

A unit run:

- has its own journal, with `wave_run` naming the wave run, and walks the pool's flow, an experiment arm's `flow` replacing it ([policy.md](policy.md#experiments)), then the `scheduler.land` flow;
  a unit of several tasks walks them once per pass, and the pool's `split` module may join its tasks into packages first ([workflow.md](workflow.md#packages));
- continues on the unit lane an earlier run of the unit left, with the unit's own commits only ([Kept unit lanes](#kept-unit-lanes));
- reads the outputs of the wave steps that ended before its pool under their keys, as `{{prep.note}}` or in `when:`, and its `run_started` journals them as `wave_outputs`;
- runs on the unit lane `lane-<unit-id>` (`lane-<task-id>` for a unit of one task), where `base.*` names the wave lane: `{{base.dir}}` is the wave lane's worktree and `{{base.ref}}` its branch, so a land flow's `base-write` node and `lock: base` act on the wave lane;
  the units of a pool are cut from the same wave-lane head, so a land flow that fast-forwards rebases onto `{{base.ref}}` first, as `examples/build.yaml`'s `merge` does, or every unit after the first fails to land;
- lands on the wave lane through `scheduler.land` even with `--no-land`, which skips only the wave's own landing on its base;
  unit runs targeting the same wave branch serialize their `scheduler.land` flow so at most one unit runs `scheduler.land` against that target branch at a time while other units keep running their pool flow in parallel, and the lock is released on every exit path (success, failure, park or cancellation).
  A unit run that has to wait for its turn journals the wait, and `dop status` shows the branch and the run that holds it ([runs.md](runs.md#dop-status)).

A unit run that fails, runs out of attempts or parks its task leaves its siblings running.
Its unit does not land, and its lane stays with its commits.
A unit whose dependency in the wave did not land never starts and does not land either.
A wave step that fails fails the wave run; the wave then does not land, and its lane stays.

A unit run that parks is resumable, and why it parked decides what its pool does:

```mermaid
flowchart TB
    P["unit run parks"] --> Q{"on an account limit?"}
    Q -->|"no"| S["set aside: other units start on"]
    Q -->|"yes, reset within the wait"| W["pool waits, then continues it"]
    Q -->|"yes, reset beyond the wait"| H["held: no further unit starts"]
    S -->|"nothing else can run"| R["wave run parks"]
    H -->|"no unit run runs"| R
    R -->|"dop resume"| C["unit run continues"]
```

A unit run that parks without an account limit, through an `exec` module's `park_on_exit` or a spent `retry_on_exit`, waits for a person, so it holds back no other unit:

- The pool sets it aside: it starts its other units on, and the parked unit run takes no place in the pool's `concurrency`.
- A unit that depends on it waits, neither started nor ended.
- Once nothing else can run, the wave run parks, naming each unit set aside with the reason.
- A resume continues a unit run set aside after the pool's other units.
  When it parks again, the pool sets it aside again.
- `dop close <unit run id>` leaves it out of the wave: after the next `dop resume` it counts as not landed and its task gets `failure`, unless other runs completed all its unit had left to do ([Units that other runs completed](runs.md#units-that-other-runs-completed)).

A unit run that parks on an account limit ([Accounts, quotas and limits](#accounts-quotas-and-limits)) is resumable, and its pool decides what follows:

- When the account's reset lies within `policy.wait_for_reset_up_to_min`, the pool waits for it inside the wave and then continues the same unit run, which resumes its node with its route and session.
  The pool's other units go on meanwhile, and the waiting unit keeps its place in the pool's `concurrency`.
- When the reset lies beyond that wait, the pool holds the unit: it starts no further unit and lets the running unit runs end.
  Each time a unit run ends, the pool checks the held units again and waits for any whose reset has come within the wait by then.
  Once no unit run runs and a unit is still held, the wave run parks.
- A unit run that parks again on the reset the pool already waited for is held.

A parked wave run ends interrupted, as a parked run does: no `run_completed`, no `pool_ended` for its pool, no task transition and no landing.
Its held unit runs stay interrupted at their waiting node with their sessions, and the units the pool did not start keep their board status.
`dop run` prints it as `parked (interrupted)` with the account that frees up last and when, and `dop run` or `dop resume` continues it from then on, as any interrupted wave run ([runs.md](runs.md#wave-resume)).

### Kept unit lanes

A unit lane stays when its unit run ends without releasing it, and a later run of the unit continues on it.
The lane was cut from a wave lane and possibly rebased onto it, so it can hold commits of other units and of that wave's steps, which a later wave lane lacks when the earlier wave never reached the base.

```mermaid
flowchart LR
    OLD["earlier wave lane: unit A landed"] -->|"cut"| B["kept lane of unit B: A's commit, B's commits"]
    B -->|"next unit run of B"| F["A's commit left out, B's commits replayed"]
    NEW["new wave lane, without A"] -->|"replayed onto"| F
```

Before the first node of a unit run, the engine leaves those commits out, so the lane brings the unit's work only:

- A commit is left out when the new wave lane lacks it, a wave lane of an earlier run of the unit held it, and no landing of the unit itself put it there.
  The engine reads which commits a wave lane held from the run journals.
- The git-worktree provider rebuilds the lane as the new wave lane plus the unit's commits, after it keeps the lane as it stood on `refs/dop/kept/<run-id>-<lane>`.
  Uncommitted work stays in the lane.
  The unit run journals `lane_commits_left_out` and `dop run` warns with the commits.
- When a commit of the unit does not apply without those left out, the unit has a merge commit on the lane, or uncommitted work is in the way, the lane stays as it is and the unit run fails, naming the foreign commits.
- A workspace provider without `commits_beyond_base` and `drop_commits` takes a kept lane over as it is.

#### A removed lane

The lane is its branch.
With the worktree of a kept lane removed and its branch left, the next unit run checks the branch out again and lands the tasks the lane holds.
Removing the branch as well (`git worktree remove --force <path>`, `git branch -D dop/lane-<unit id>`) gives up the work on the lane.

A pool asks the workspace provider whether a kept lane still exists (`has_lane`) before it counts on it: as the pool starts, as it reads the board for new units, and before it starts or continues a unit run, also one it held or waited with for a quota reset.
`dop wave refresh`, and `dop resume` as it compares the configuration, ask it too.
A pool over `wave.units` also asks for a unit it does not take, when the board holds one of the tasks that unit's kept lane held.
With `--only` it asks only for its own units, and so does a continued wave that started with `--only`.
It asks the same for the lane of a unit run it continues, whatever `units.by`, also when no pass of it has ended.
For a lane that is gone:

- The wave run journals `kept_lane_gone`, and `dop run` and `dop resume` warn with the tasks whose passes went with the lane, once.
- A task the board shows as done is not named: the status alone decides, without looking for the commit on the base, so a lane you merged and removed by hand gives no warning once its tasks are done.
  The lane holds such a task no more, so no later unit run names it in `landed_tasks` or warns about it.
  A task that is gone from the board, or that the board cannot read at that moment, counts as not done; a failing read ends no wave.
- A unit run on the new lane names none of them in `landed_tasks`, so the wave applies no `landed` to them.
- A dependency on one of them does not count as met by the kept lane.
- Their board status stays as it is: set a task back to `ready` to run it again.
- A task that the wave lane of this wave run holds already lands with the wave, also one that a landing of an unfinished unit run carried there.
  A land flow that merged and has yet to end carried the passes of earlier unit runs on the kept lane too: they are not lost, and the continued unit run names them when it lands.

Such a task depends on that wave run, also one the board shows as done: once you close it instead, a unit lane cut anew from its wave lane carries the task on, and the unit run that lands it names it.
Without such a lane the next wave names it among those whose passes went with the lane, unless the board shows it as done.
An intake that admits no task starts no wave, so nothing asks for a removed lane until a wave starts.
An interrupted unit run that its wave continues loses the passes that had not reached the wave lane like any other: they are among the `tasks` of `kept_lane_gone`, and the unit run names none of them in `landed_tasks`.

A pass that had not ended loses its work too when a step that writes the lane had ended and the land flow had not merged the pass onto the wave lane.
Its tasks are also in `under_way`, and the continued unit run fails at that pass, so they get `failure`: set them back to `ready` to run them again on the new lane.
A pass without such a step runs on the new lane.
There a node that had not ended starts over (`start_dropped`), as what it started on and what its session wrote went with the lane: it starts a new session on its route, and a restart goes back to the state of the new lane, never the removed one.
A `takeover` of such a node hands nothing over: the new session gets the node's prompt without the handover header and the old log.
A workspace provider without `has_lane`, or one that cannot tell, leaves this to the run journals, which count the tasks as held.

## Lanes and concurrency

The scheduler first continues interrupted runs of the workflow, oldest first.
It leaves a unit run of a wave to its wave run, and a run that another one overtook as it is ([runs.md](runs.md#resuming-a-workflow-with-extends)).
Then it starts every unit the intake admits and the start rules let start ([tasks.md](tasks.md)).
Its own lanes and the board's `in_progress` tasks count as running, as in `dop plan`.
It runs at most `scheduler.concurrency` (an integer of at least 1) units at once, else 1.
`dop run --concurrency <n>` (an integer of at least 1, also accepted by `dop resume` and `dop plan`) replaces `scheduler.concurrency` for that run, and `dop plan` names `--concurrency` as the source.
A wave workflow takes no `scheduler.concurrency`, which fails validation: each pool's `concurrency` counts its unit runs, and `--concurrency <n>` overrides every pool's `concurrency` for that run (`dop plan --concurrency <n>` shows each pool's effective count with `--concurrency` as its source).
The combined `max_concurrent` of the accounts an automatic route may take caps that number: every account but an `opt_in` one whose harness the run does not allow with `--allow-harness` ([policy.md](policy.md#opt-in-accounts)).
With `--harness <name>`, only the accounts whose harness is `<name>` form that cap, and a `--harness` that no account of the policy runs on stays uncapped.
With `dop run --route '*=<accounts>'`, only the accounts the `*` route names, those of the named routes and those of enabled experiment arms form that cap ([policy.md](policy.md#overriding-routes-for-one-run)); `--route` for a named key alone leaves the cap as it is.
Every lane's unit run, and a wave run's unit runs, apply the same `--prefer`, `--route`, `--allow-harness`, `--stop-at` and `--on-busy`.

All lanes share one router, so a node whose preferred accounts are at `max_concurrent` waits until a slot is released; with `on_busy: fallback` it waits only when no account of its route is free ([policy.md](policy.md#busy-accounts-on_busy)).
The count covers every `dop` process on the machine, so the slot can be held by another run ([policy.md](policy.md#limits-across-runs)).
A failing unit applies its `failure` or `exhausted` transition and the others go on.
A unit whose task parks applies its `parked` transition and the others go on as well ([tasks.md](tasks.md#parking-a-task)).
`units` other than `by: task` stop the scheduler with that reason.
One wave or scheduler runs on a runs directory at a time, and a unit whose run another process has in progress ends `failed`, naming that process ([runs.md](runs.md#run-ownership)).
It stops when the intake admits no further task and no unit runs, or when every account stays out of quota beyond `policy.wait_for_reset_up_to_min`; a run parked on quota or through an `exec` module's `park_on_exit` does not stop it.

`dop stop` or the first Ctrl-C starts no further unit and lets the running ones finish and land ([runs.md](runs.md#dop-stop)).
`dop stop --now`, a second Ctrl-C or SIGTERM leaves running sessions interrupted.
`dop run` or `dop resume` (interrupted runs only) continues them without repeating finished units.

### A lane from start to release

A lane goes from its acquisition through the entry flow and the land flow to its release, and stays whenever that way ends early:

```mermaid
flowchart TB
    A["acquire lane-&lt;task-id&gt; or wave-&lt;run-id&gt;"] --> E["entry flow<br/>(unit run: the pool's flow)"]
    E -->|"ok"| L["scheduler.land flow"]
    E -->|"ok, wave run with a land flow<br/>and no unit landed: land_skipped"| C
    E -->|"failed or exhausted"| K["worktree and branch stay"]
    E -->|"no scheduler.land, or --no-land"| K
    E -->|"task.park"| K
    E -->|"run parks"| I["run interrupted"]
    L -->|"run parks"| I
    I -.->|"dop resume, if it stopped here"| E
    I -.->|"dop resume, if it stopped here"| L
    L -->|"failed, exhausted or task.park"| K
    L -->|"ok: landed"| C{"release_landed, and the worktree clean,<br/>on the lane branch, merged into the base?"}
    C -->|"no"| K
    C -->|"yes"| X["released: git worktree remove, git branch -d"]
```

The run acquires its lane, cut from the base (a unit lane from the wave lane's head), and walks the entry flow, or a unit run its pool's flow, on it, then the `scheduler.land` flow.
A run that parks without `task.park`, such as on an account limit or through `park_on_exit`, stays interrupted with its lane, and `dop resume` continues it at the waiting node, in whichever flow it stopped.
A run that fails, runs out of attempts or parks its task keeps the worktree and branch, and so does a run with `--no-land` or without `scheduler.land`.
A wave run with a land flow (`scheduler.land`, without `--no-land`) in which no unit landed journals `land_skipped`, and its wave lane is released like a landed one.
A wave run with `--no-land` journals `land_skipped` too, once its entry flow ends ok, and keeps its wave lane.
A run outside a wave with a land flow and `--no-land` journals `land_skipped` once its entry flow ends ok, and keeps its lane.
Neither journals it when its land flow wrote the base in an earlier start of the same pass, and both keep their lane then too ([runs.md](runs.md#the-journal)).
[Lane release](#lane-release) describes when a landed or skipped lane is released and when it stays.
A unit run lands on the wave lane whatever `--no-land` says.

## Accounts, quotas and limits

A session that ends on an account limit (`end_kind: limit`) is no failed attempt.
The node journals `node_waiting` with the reason and reset time, waits for the account's reset, and continues its own session on the same account.
`dop status` shows such a wait, with its expected end, while it lasts ([runs.md](runs.md#quota-waits)).
The reset is the one of the window that blocks the account: with the weekly limit spent it is the weekly reset, also when the five-hour window resets sooner.
It does so at most `policy.limit_retries` times (default 3, at least 1) per node attempt; after that the node fails.

When the reset is further away than `policy.wait_for_reset_up_to_min` (default 20 minutes), `--on-harness-switch` decides:

- `takeover` (the default) hands the node to another account with the old log;
- `restart` brings the workspace back to the state the node started on and starts fresh ([Restarting a node](#restarting-a-node));
- `park` ends the run interrupted (no task transition), so `dop resume` continues it.

`takeover` and `restart` park too when no other account is free within the wait.
With `wait_for_reset_up_to_min: 0` dopflow waits for no reset: a node parks or switches, the scheduler stops instead of waiting when every account is out of quota, and a wave's pool holds a parked unit run whose reset lies ahead.
A wait for a free slot of an account at `max_concurrent` is no wait for a reset, and happens with `0` too.
Inside a git repository dopflow requires the `git-worktree` workspace provider (`dopflow[git-worktree]`), and stops before its first node naming the extra when it is not installed rather than falling back to `dir`.
That holds when `dop` runs from a subdirectory of a working tree or with `--repo` pointing at one, and a bare repository is refused before the first node.

A node that finds no account free waits for the soonest reset.
When that reset is further away than `policy.wait_for_reset_up_to_min`, it parks the run the same way.
The run ends interrupted with no task transition, the task stays `in_progress`, and the journal's `node_waiting` names the account, the wait and the limit.
A wait no account's reset bounds still fails the node.

A run that parks on quota stops only itself: the scheduler goes on starting tasks while an account is not blocked.
The quota check covers only the accounts the workflow's agent nodes can use: the accounts of the routes their `requires` resolve to, every account for a kind without a route, and the accounts of the experiment arms that apply.
It stops when every such account stays out of quota beyond `policy.wait_for_reset_up_to_min` (the reason names the next reset) or when the intake admits no further task.
`dop status` lists every parked run with its account and when it frees up, and the stop reason names each of them the same way.
In a wave, the pool of a unit run that parks on quota waits for the reset or parks the wave run instead ([Waves](#waves)).
After the reset, `dop resume` or the next `dop run` continues the run at the waiting node without repeating finished nodes.
`dop run` resumes interrupted runs before it picks new tasks.

A node that continues its session keeps the route it started with: harness, account, model, effort and experiment arm.
That holds for a node that an interruption or a quota park stopped, and for a node an edge sends back with `session: resume`.
It waits while its account is full or out of quota.
When the reset lies beyond `policy.wait_for_reset_up_to_min`, `--on-harness-switch` decides as for a session that ended on a limit: `park` parks the run, `takeover` and `restart` start the node on another account of its route (waiting for one that frees within the limit), and park the run when none does.
When the policy no longer defines that account, the run stops before the node starts, journals the account name as the reason, and points to restoring it in the policy or resuming with `--harness <name>` naming another harness to hand the node over.
Only `dop run` or `dop resume` with `--harness <name>` naming another harness moves it, and `--on-harness-switch` decides how: `takeover` (the default) and `restart` start the node on an account of that harness, and `park` keeps it on its route, waiting for its account and holding one of its slots as any continued session does.

### Restarting a node

`restart` undoes what the node's attempt did to its workspace, and only that.

- A writing node (`access` other than `read-only`) goes back to the HEAD and the uncommitted and untracked work it started on, so the commits of earlier nodes and of earlier tasks of the unit stay.
  The state is the one of the attempt's first start, journaled as `start_state`, so a restart after `dop resume` goes back to it as well.
- A `read-only` node resets nothing, and the fresh session sees the same diff as the first one.

`restart` changes the workspace only once it has a new account.
Before the change, the git-worktree provider keeps the lane's commits beyond its base on `refs/dop/kept/<run-id>-<lane>-<task-id>` and its uncommitted work, untracked files included, on the same ref with `-wip` appended.
Keeping comes first: when it fails, nothing changes.
Changes that were staged when the node started come back unstaged, except in a lane with unmerged files, whose index comes back as it was.
The run parks, and leaves the workspace as it is, when the workspace cannot go back: the lane stands on another branch than when the node started, a merge or rebase began, moved on or ended since, or neither the journal nor the workspace provider holds that state.
`dop resume --on-harness-switch takeover` then continues the node on the workspace as it is.
The dir provider has no commits and resets nothing, so `restart` starts the fresh session on the directory as it is.

## The base of a run

The base of a run is what its lanes are cut from and what it lands on.
The first start of a run resolves `--base-ref` once and journals it as `run_base`; every resume reads it from the journal, whatever `--base-ref` says then and whatever the base checkout is on.

- `name`: the name that follows the base as it moves; the default `HEAD` reads as the branch the base checkout is on, or as its commit when detached.
- `commit`: the commit of the base at that start.
- `branch`: the branch a landing into the base checkout writes: `name` when it is a local branch, else the branch the base checkout is on.

```mermaid
flowchart TB
    S["first start resolves --base-ref"] --> J["run_started: run_base"]
    J --> R["dop resume reads it"]
    J --> L{"land flow or base-write node:<br/>does a checkout have the branch?"}
    L -->|"yes"| W["base.dir is that checkout"]
    L -->|"no, or the branch is gone"| P["run parks"]
    P -->|"check it out, dop resume"| L
```

A run that lands into the base checkout, one without `scheduler.land_branch` outside a unit lane, never lands on another branch than `run_base.branch`.
Before a `base-write` node, and before a land flow node whose command names `{{base.dir}}`, the engine takes the checkout that has that branch checked out, the base checkout or another worktree, as `{{base.dir}}`.
It parks the run when no checkout has the branch, and before any land flow node when the branch no longer exists; `dop resume` continues it once the branch is checked out again.
A run started on a detached HEAD lands into the base checkout while its HEAD is detached and holds `run_base.commit`, and parks otherwise.

Each run resolves its own base, so a unit the scheduler starts after you switched the base checkout takes the branch it is on then.
A unit run of a wave lands on its wave lane and journals no `run_base`.

## Landing

Landing a lane is a flow of the workflow.
`scheduler.land: <flow>` names it.
After the entry flow ends ok, the engine runs it in the same run, journal and lane, for `dop run --only` and the scheduler alike.
In a wave, every unit run lands on the wave lane through it, and the wave run lands the wave lane on its base through it ([Waves](#waves)), so a wave workflow without `scheduler.land` fails validation.
`--no-land` skips it for one run; in a wave, it skips the wave's landing only.
A wave run in which no unit landed on the wave lane skips the wave's landing by itself ([Waves](#waves)).
Without `scheduler.land` (the default) nothing lands, and the lane stays In Review with its worktree and branch.
A land flow that fails or whose loop runs out fails the run, which applies `failure` or `exhausted`.
`scheduler.merge` does not exist and fails validation.

The minimal land flow fast-forwards the base checkout onto the lane branch:

```yaml
scheduler:
  land: land
modules:
  merge: { type: exec, access: base-write, lock: base, cmd: "git -C {{base.dir}} merge --ff-only {{lane.branch}}" }
flows:
  land:
    - use: merge
```

`{{base.dir}}`, `{{base.ref}}` and `{{lane.branch}}` are described in [workflow.md](workflow.md#placeholders).
In scheduler mode, only the merge holds `lock: base`; gate and review need no lock, so lanes land optimistically.
In a wave, unit landings onto a shared target branch serialize the entire `scheduler.land` flow per target branch so one unit finishes rebasing, gating and merging before the next enters `scheduler.land`, while other units continue their pool flow in parallel.

### Integration branch and wave pull request

`scheduler.land_branch` names an integration branch for the land flow so landing runs in a worktree of that branch and never touches the base checkout.
The value is a branch name such as `integration` or, in a wave workflow, a template such as `wave/{{wave.id}}`.
It requires `scheduler.land`, must not be blank, and a non-wave workflow may not reference `{{wave.*}}` in it.
In a non-wave workflow, `{{base.ref}}` in it is the `--base-ref` value of the run's first start, so `dop resume` names the same branch.

The `git-worktree` workspace provider acquires a worktree for that branch under `paths.worktrees` of the policy (`{repo}/.dopflow/worktrees/` by default), creating the branch when absent from the `name` of the [base of the run](#the-base-of-a-run) as it stands then, or reusing an existing worktree of that branch.
It refuses a branch that is checked out in the base checkout, so landing never writes to the base checkout even when it holds uncommitted edits.
A wave whose base branch no longer exists when it lands still lands on an existing integration branch; when that branch is still to be created, the wave parks until you restore the base branch and `dop resume`.
A wave that finds its integration branch checked out there when it lands parks; switch that checkout to another branch, then `dop resume`.

- In scheduler mode and `dop run --only`, each lane is cut from `scheduler.land_branch`, and `{{base.ref}}` and `{{base.dir}}` point to that branch and its worktree for the whole run.
- In a wave workflow, `{{wave.land_branch}}` holds the rendered branch name throughout the wave while `{{base.ref}}` stays the base branch during the entry flow; unit runs land on the wave lane as usual, and the wave's own `scheduler.land` flow targets the integration branch's worktree.

Opening, updating and marking a pull request ready is workflow content, not an engine feature: the core holds no pull request or forge type, and which forge command runs is opt-in.
`scripts/wave-pr.py` provides an opt-in helper for `exec` nodes that invokes `gh` (or `$DOP_FORGE_CMD` / `--forge-cmd`).

```mermaid
flowchart LR
    OPEN["open-pr: create branch and draft PR"] --> POOL{{"build-lanes pool"}}
    POOL -->|"each unit lands"| UPD["land/update-pr: update PR body"]
    UPD --> WLAND["wave land: merge into integration branch"]
    WLAND --> READY["land/ready-pr: final body and gh pr ready"]
```

Minimal wave workflow using `scheduler.land_branch` and `scripts/wave-pr.py`:

```yaml
version: 1
name: wave-pr
scheduler:
  land: land
  land_branch: "wave/{{wave.id}}"
modules:
  open-pr:
    type: exec
    cmd: "python scripts/wave-pr.py open --runs-dir {{runs.dir}} --wave {{wave.id}} --base {{base.ref}} --branch {{wave.land_branch}}"
  implement:
    type: agent
    prompt: prompts/implement.md
  rebase: { type: exec, cmd: "git rebase {{base.ref}}" }
  merge: { type: exec, access: base-write, lock: base, cmd: "git -C {{base.dir}} merge --ff-only {{lane.branch}}" }
  update-pr:
    type: exec
    lock: base
    cmd: "python scripts/wave-pr.py update --runs-dir {{runs.dir}} --wave {{wave.id}} --branch {{wave.land_branch}} --source-ref {{base.ref}} --landed-run {{run.id}} --landed-commit $(git rev-parse HEAD)"
  ready-pr:
    type: exec
    lock: base
    cmd: "python scripts/wave-pr.py ready --runs-dir {{runs.dir}} --wave {{wave.id}} --branch {{wave.land_branch}}"
flows:
  build:
    - use: open-pr
    - { id: build-lanes, type: pool, items: wave.units, concurrency: 1, run: unit }
  unit:
    - use: implement
  land:
    - use: rebase
    - use: merge
    - use: update-pr
      when: "run.id != wave.id"
    - use: ready-pr
      when: "run.id == wave.id"
```

A workflow that wants the run itself in the PR body adds the `pr-live` notifier, which rewrites a marked section of the body at the run's milestones ([Live pull request section](pr-live.md)).

Pass `--push` (and optionally `--remote <name>`) to `open`, `update` and `ready` when pushing the integration branch to a remote before calling the forge CLI.
Who merges the pull request into the base branch stays with the operator.

#### Pull request body format

`scripts/wave-pr.py` builds the pull request body from the wave journal and each unit run's journal (`dopflow.report.build_report`).
The body contains:

- a heading `# Wave <wave-id>` (matching the default PR title `Wave <wave-id>`);
- a summary line `Landed: <landed>/<total> · Cost: <cost> · Review rounds: <rounds>`;
- a Markdown table with columns `Task`, `Status`, `Run`, `Commit`, `Cost` and `Review rounds`:
  - each landed task shows `landed`, its run id, its 12-character commit SHA, its measured or estimated cost and its review rounds count;
  - each failed, parked, closed or unstarted task shows `not landed`, its run id (or `—`), `—` for commit, its cost and its review rounds count;
  - tasks not yet finished during an in-progress update show `running` or `pending`;
- a `## Not landed` section listing every task that did not land with its run id, status and first error line.

### dopflow.yaml's land flow and the resolve flow

dopflow.yaml's own `land` flow rebases the lane onto `{{base.ref}}` (`rebase`, whose exit code says whether it conflicts) and then merges.

Landing with this flow is a sequence between the engine, the lane and the checkout the lane lands on (`{{base.dir}}`):

```mermaid
sequenceDiagram
    participant E as engine
    participant L as lane worktree
    participant B as base.dir
    Note over E: unit run: holds the land lock of its target branch throughout
    E->>L: rebase onto base.ref
    alt conflict
        E->>L: resolve flow
    else rebased and rebase.moved
        E->>L: gate (red: repair-lane flow)
    end
    E->>B: base-clean waits for no uncommitted edits in the way
    E->>B: merge --ff-only lane.branch (lock: base)
    Note over E,B: a merge that fails goes back to rebase
    E->>B: base-tree compares the landed tree with gate.tree
    opt wave run (run.id == wave.id)
        opt gate.base_due
            E->>B: base-gate (lock: base, red: repair-base flow)
        end
        E->>E: wave-pr pushes and opens the pull request (lock: base)
        E->>E: close-prs
    end
```

The steps of the `land` flow and their loops are drawn from `dop diagram dopflow.yaml --format mermaid`.

```mermaid
flowchart LR
    subgraph land["Flow: land"]
        direction LR
        land__rebase["rebase (exec)"]
        land__gate["gate (exec)"]
        land__base_clean["base-clean (exec)"]
        land__merge["merge (exec)"]
        land__base_tree["base-tree (exec)"]
        land__base_gate["base-gate (exec)"]
        land__wave_pr["wave-pr (exec)"]
        land__close_prs["close-prs (exec)"]
        land__rebase -- "when: rebase.moved" --> land__gate
        land__gate --> land__base_clean
        land__base_clean --> land__merge
        land__merge --> land__base_tree
        land__base_tree -- "when: gate.base_due" --> land__base_gate
        land__base_gate -- "when: run.id == wave.id" --> land__wave_pr
        land__wave_pr -- "when: run.id == wave.id" --> land__close_prs
        land__call_rebase_fail_resolve["resolve (call)"]
        land__rebase -. "fail (max 2)" .-> land__call_rebase_fail_resolve
        land__call_rebase_fail_resolve -. "then" .-> land__base_clean
        land__call_gate_fail_repair_lane["repair-lane (call)"]
        land__gate -. "fail (max 2)" .-> land__call_gate_fail_repair_lane
        land__call_gate_fail_repair_lane -. "then" .-> land__base_clean
        land__merge -. "fail (max 3)" .-> land__rebase
        land__call_base_gate_fail_repair_base["repair-base (call)"]
        land__base_gate -. "fail (max 2, park)" .-> land__call_base_gate_fail_repair_base
        land__call_base_gate_fail_repair_base -. "then" .-> land__base_clean
    end
```

A step with a `when:` is skipped when the condition does not hold, and the flow goes on with the next one.
Each dotted edge is taken at most its `max` times, and `base-gate`'s `park` parks the run when that is spent.
The `repair-lane` and `repair-base` flows are described below.

The `resolve` flow, drawn the same way:

```mermaid
flowchart LR
    subgraph resolve["Flow: resolve"]
        direction LR
        resolve__resolve_conflicts["resolve-conflicts (agent, worktree-write)"]
        resolve__rebase_check["rebase-check (exec)"]
        resolve__gate["gate (exec)"]
        resolve__resolve_review["resolve-review (agent, read-only)"]
        resolve__lane_commit_message["lane-commit-message (agent, read-only)"]
        resolve__reword_last_commit["reword-last-commit (exec)"]
        resolve__resolve_conflicts --> resolve__rebase_check
        resolve__rebase_check --> resolve__gate
        resolve__gate --> resolve__resolve_review
        resolve__resolve_review -- "when: run.id != wave.id" --> resolve__lane_commit_message
        resolve__lane_commit_message -- "when: run.id != wave.id" --> resolve__reword_last_commit
        resolve__rebase_check -. "fail (max 2)" .-> resolve__resolve_conflicts
        resolve__resolve_review -. "findings (max 2)" .-> resolve__resolve_conflicts
    end
```

On a conflict `rebase` calls the `resolve` flow, at most twice:

- an agent with `prompts/resolve-conflicts.md` finishes the rebase;
- `rebase-check` confirms no rebase is open, no conflict marker is left, and no uncommitted change (outside `.backlog/`) remains;
- `resolve-review` (`prompts/resolve-review.md`, `standard` tier, read-only) reviews the resolution and delivers `resolve.findings`, leaving the build review's `review.criteria` alone;
- a medium or high finding of that review sends the lane back to the resolving agent's session;
- a finding it cannot fix in two rounds ends the run `exhausted` without landing;
- on a unit lane (`when: "run.id != wave.id"`), `lane-commit-message` writes the message again from the rebased lane's diff against `{{base.ref}}`, and `reword-last-commit` replaces the message of the lane's last commit with it and the trailer of `scripts/commit.sh` (the lane's other commits stay), so the journaled `commit.message` is the one that lands; on a wave lane, both steps are skipped so each unit's commit keeps its own message and trailer; the resolving agent is told to leave the message alone.

Before every merge, `base-clean` waits until the base checkout holds no uncommitted edit to a file the lane changes and no untracked file at a path the lane adds; either makes `git merge --ff-only` refuse.
It checks state, not history: a commit, a stash or a reset all clean the base.
It looks every 5 seconds, takes no lock, and exits 75 (`park_on_exit`) after 60 seconds naming the dirty files, so the run parks, frees its scheduler lane, posts the reason on the board and waits for `dop resume` once the base checkout is clean.

A clean rebase can still break the lane: a change the base brought in and the lane's change merge without a textual conflict but break each other, such as a test new on the base that imports a module the lane renamed.
So the gate after a clean rebase has `on_fail: {call: repair-lane, then: base-clean, max: 2}`, which calls the `repair-lane` flow:

- the `lane-repair` agent (`prompts/repair-lane.md`, `standard` tier, worktree-write) gets the gate's failure and fixes the lane;
- its prompt says the lane was rebased onto a moved base without a textual conflict, and names how to list the base commits the rebase brought in: the lane branch's reflog holds its tip before the rebase, so `git log $(git merge-base <lane>@{1} <base>)..<base>`;
- the gate runs again, and a red gate goes back to the agent's session at most twice;
- `lane-repair-review` (`prompts/repair-lane-review.md`) reviews only the repair and delivers `lane-repair.findings`, no `review.criteria`; a medium or high finding goes back to the agent's session at most twice;
- the repair is committed.

`land/gate` has `when: rebase.moved`: after a rebase that moved nothing ("is up to date") it is skipped.
`rebase` compares HEAD with `{{attempt.start_head}}`, the HEAD from when the node first started since it last completed ([workflow.md](workflow.md#placeholders)).
So a rebase that a resume repeats, because dopflow died after it moved the lane, still reports `rebase.moved` and the gate runs.
The skip is safe because `build/gate` already checked what `land/gate` would check: the `gate` module (`scripts/gate.sh`) first marks the files `scripts/commit.sh` will commit with `git add --intent-to-add` (`scripts/intent-to-add.sh`; ignored files stay unmarked), so a git-based check such as `git grep` sees a new, still untracked file at `build/gate`, and the committed tree is the tree the gate checked.

The flow ends with the lane gated green, so `base-clean` and the merge follow as after a clean rebase.
A lane repair that runs out fails the run, which applies `exhausted`.

The resolve, repair-lane and repair-base flows return to `base-clean`, not straight to `merge`.

A merge that cannot fast-forward because the base moved goes back to `rebase`, at most three times.
A commit to the base that `base-clean` waited for moves the base, so it takes this path.

A lane worktree holds only tracked files, while the base checkout also holds ignored ones (`.dopflow/runs/`, caches) and the operator's uncommitted edits.
So a test can pass in the lane and fail where the merge landed.
After the wave merges onto its integration branch, `base-gate` (`when: "gate.base_due"`) therefore runs the same pytest and ruff commands in `{{base.dir}}`, the integration branch's worktree, under `lock: base` so no other lane merges meanwhile.
It runs them with `PYTHONDONTWRITEBYTECODE=1`, `uv run --frozen`, `-p no:cacheprovider` and `ruff --no-cache`, so it writes no cache and does not re-resolve the lock file.

`base-gate` is skipped when `{{base.dir}}` holds the tree `wave/gate` checked, which is the case after a rebase that moved nothing; the journal holds the decision as `when_evaluated` with `holds: false`.

- In the wave flow, the step `gate` runs the module `wave-gate`: the checks and exit code of `gate`, plus the output `gate.tree`, the tree hash of `HEAD` of the wave lane that the checks ran on.
  It reads the lane at the start and at the end of the checks, in the same node that runs them.
- `gate.tree` is recorded when the checks pass, the lane holds no uncommitted or untracked file at either reading, and both readings give the same tree.
- `gate.tree` stays empty when a commit that changes the tree reaches the lane while the checks run, and when the lane is dirty at either reading.
  The files `gate` marks with `git add --intent-to-add` count as uncommitted, so a new file that nobody committed leaves it empty.
- A red `wave/gate` records no tree and ends the run before anything lands.
  A resume runs it again and records the tree it passes on, a repair committed on the wave lane included.
- A cancelled `wave/gate` gives its checks up to 10 seconds to end and records no tree.
- A `wave/gate` that completed is not run again by a resume, so it keeps its `gate.tree`: a commit that reaches the wave lane afterwards makes the landed tree differ.
- After the merge, `base-tree` delivers `gate.base_due`: false in a unit run, and false in the wave run only when the tree hash of `HEAD` in `{{base.dir}}` equals `gate.tree` and `git status --porcelain` there is empty.
- `base-gate` therefore runs when `wave/gate` was skipped, when no tree was recorded, and when the landed tree differs: the rebase brought in base commits, a resolution or a repair changed the lane, or a rebase that a resume repeats brought the lane onto a tree the gate has not seen.
- The gates of the land flow (`land/gate`, the resolve and repair flows) record no tree, so `base-gate` runs after every rebase that changes the tree.

A skipped `base-gate` checks no ignored file of `{{base.dir}}`; `wave/gate` checked the same tree with the ignored files of the wave lane.

When `base-gate` fails, `on_fail: {call: repair-base, then: base-clean, max: 2, park: true}` calls the `repair-base` flow.
Right after the fast-forward the lane branch is the base commit.
So the `repair` agent (`prompts/repair-base.md`, `standard` tier, given the base gate's failure) fixes the cause in the lane.
`repair-changed` fails the flow when the repair left the lane worktree unchanged, the board aside; else the gate runs again.
`repair-review` (`prompts/repair-review.md`) then reviews only the repair against the base gate's failure, since the task's change is on the base already, and the fix is committed.
That review delivers `repair.findings` and no `review.criteria`, so the board's criteria are checked from the build review.
Then `base-clean` and the merge run again, and `base-gate` runs again.
No agent writes the base checkout.
A repair that fails, or runs out after two rounds, parks the wave run on `base-gate` ([workflow.md](workflow.md#parking-on-a-failed-step)): the tasks are not `blocked` and the wave lane stays.
The likely cause is then uncommitted or host-only state in the base checkout: fix it and run `dop resume`, which gates the base again, applies `landed` and releases the wave lane.

dopflow.yaml lands each wave on the integration branch `wave/<wave id>` (`scheduler.land_branch`), never on the local `main`.
After `base-gate`, run or skipped, the wave run's land flow goes on (`when: "run.id == wave.id"`):

- `wave-pr` pushes the integration branch and, unless a pull request from it exists already (a resumed wave), opens one onto `main` with `scripts/wave-pr.py`, then marks it ready;
- `close-prs` closes each pull request a landed unit fetched (`pr:<nr>` tasks, [Landing pull requests in a wave](../recipes/pr-landing.md)), at the head its unit run pinned, naming the wave's pull request, and deletes its branch on `origin` when it lives in the same repository; one whose head moved stays open with its branch.

Who merges the wave's pull request into `main` stays with a person.

### Lane release

After a run that ended ok and whose land flow merged the lane, the engine releases the lane through the workspace provider, after the last board transition and snapshot.
A unit lane is released after it landed on the wave lane, and the wave lane after the wave landed on its base or skipped its land flow because no unit landed.
The git-worktree provider removes the worktree (`git worktree remove`) only when it is clean, stands on the lane branch and the base contains its HEAD (`git merge-base --is-ancestor`).
It then deletes the branch with `git branch -d`, which refuses unmerged work.
Git counts a branch as merged against the HEAD of the checkout `git branch -d` runs in, so it runs in the worktree that has the base branch checked out.
When no worktree has, it runs in the repo, and a repo on another branch can keep the branch; the run journals it as released, with the branch kept.

A dirty or unmerged lane, a failed run, a run with `--no-land` and a workflow without `scheduler.land` keep worktree and branch.
The dir provider keeps its directories.
Every completed run journals `lane_release` with whether the lane was released and why it stayed or what was removed.
Snapshot and keep refs under `refs/dop/` stay.

A run that ends ok after its land flow, while the lane holds uncommitted changes (staged, unstaged or untracked, ignored files aside), journals `landed_dirty`: landing merges commits, so those changes are not on the base.
The run stays ok and landed, and `dop run`, `dop status` and `dop report` show a warning that names the lane, the base and the worktree.
This holds for a unit lane and for the wave lane, also with `release_landed: false`.
A workspace provider without `dirty` ([api.md](api.md)) warns about nothing.

The release is on by default, since lanes are dopflow's own, under `.dopflow/`.
`scheduler.release_landed: false` keeps landed lanes, and `dop validate` rejects a value that is not a boolean.
