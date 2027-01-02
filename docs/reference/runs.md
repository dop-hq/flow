# Runs

Every `dop run` and `dop resume` writes a run directory.
The commands that read runs write nothing: `dop status`, `dop tail`, `dop report`, `dop diff` and `dop audit`.

## Run ids

A run id names the UTC date, the UTC time to the minute and a short random suffix (`20261209-1429-9fda`).
A run that starts in the same minute as another draws a new suffix.
`dop run --run-id <id>` names the run explicitly.
Run directories with the older id form (`20261209T142905Z-9fdadbad`) stay readable.

Every place that orders runs orders by the UTC time either form names: `dop status`, `dop tail` and `dop report` picking a run without a run id, `dop report --since`, and the scheduler continuing interrupted runs oldest first.
Runs of the same minute are ordered by the time their journal started, then by id.

## Attempt references

An attempt number is the index of a node's execution within one run, used by replay, per-attempt logs and prompts, and snapshot refs.
An interrupted execution that a resume continues keeps its number; a failed one that a [wave resume](#wave-resume) runs again does not.
A round count belongs to `(task, node, edge kind)` across runs: each `edge_taken` journals the cumulative count, so `max` holds across runs when `rounds.across_runs` is `keep` ([workflow.md](workflow.md#edges-and-loops)).
Where a report, summary or comment reads attempts across runs, the run is named beside the attempt.
One attempt of a node is referenced as `<run>/<task>/<node>#<attempt>` (`20261209-1429-9fda/TASK-0033/implement#2`), `<node>` being the step's name in the workflow.
The runner (`claude:sonnet`, the harness and model the attempt actually ran on) is shown beside it, never inside, since a handover can change it between attempts.
A display drops what its context already names:

- `dop run --log` and `dop tail` show `<task>/<node>#<attempt>` on each `node_started` line;
- `dop status` shows it per node under its run header, and the live scheduler table shows each lane's flow breadcrumb with step, attempt, runner and account.

A prompt or command reads its own attempt through placeholders ([workflow.md](workflow.md#placeholders)).

## Run lifecycle

A run moves between the states of `RunState.status`, and the commands and events that move it are these:

```mermaid
stateDiagram-v2
    [*] --> running: dop run, dop run --detach (run_started)
    running --> completed: run_completed, ok
    running --> failed: run_completed, not ok, such as an exhausted loop
    running --> parked: run_completed with a park (task.park)
    running --> interrupted: node_waiting park, dop stop --now, SIGTERM, crash
    interrupted --> running: dop resume, dop run (run_started, resumed)
    failed --> running: wave run only, dop resume (run_started, resumed)
    completed --> running: dop run --only --run-id (run_started)
    interrupted --> closed: dop close (run_closed)
    failed --> closed: wave run only, dop close (run_closed)
    completed --> [*]
    parked --> [*]
    closed --> [*]
```

A run is `running` while a process owns it ([Run ownership](#run-ownership)).
The journal records no interruption: a run whose latest `run_started` is followed by neither `run_completed` nor `run_closed` reads as `interrupted` once no process owns it.
`dop run --detach` and `dop resume --detach` move a run as the attached commands do ([dop run --detach](#dop-run-detach)).

- `completed`: the run ended ok.
- `failed`: the run ended not ok without a park; a loop that ends exhausted with the outcome `fail`, and an `on_fail` edge that has spent its `max` without `park: true`, fail the flow ([workflow.md](workflow.md#edges-and-loops)).
  A failed wave run stays open to `dop resume` and `dop close` ([Wave resume](#wave-resume)); any other failed run is over.
- `parked`: a node delivered `task.park`, the run ended, and its task waits for a person.
- `interrupted`: the run has no end, so `dop run` and `dop resume` continue it.
  A node that parks the run journals `node_waiting` and no `run_completed`, as on an account limit that resets beyond the wait, through `park_on_exit` or through an `on_fail` edge with `park: true` ([The journal](#the-journal)).
  A node that waits for a reset within `policy.wait_for_reset_up_to_min` journals `node_waiting` too, and the run stays `running`.
  [`dop stop --now`](#dop-stop), a signal and a crash interrupt a run as well.
- `closed`: a person ran [`dop close`](#dop-close), and nothing continues the run.

`dop run --only <task> --run-id <id>` naming a `completed` run runs it from its first node again, in the same journal.
A resume of that pass, after it stopped, replays only what the pass itself ran.
Naming a run that ended `failed` or `parked` journals a `run_started` with `resumed: true` and replays the journal, where a failed node stays failed.
[`dop move`](#dop-move) changes no run's state: it lets a waiting unit start sooner, and the start of its run spends the move.

## The run directory

A run directory `<runs-dir>/<run-id>/` holds the journal `events.jsonl`, the logs under `logs/`, the files under `artifacts/`, the output directories of the agent node attempts that declare outputs under `outputs/` and the run's `owner.lock` ([Run ownership](#run-ownership)).
A wave run's directory also holds `wave_commands.jsonl` once [`dop wave`](#dop-wave) wrote a command.
`<runs-dir>` is `paths.runs` of the policy, `{repo}/.dopflow/runs` unless it sets another, unless `--runs-dir` names another ([policy.md](policy.md#paths)).
`{repo}` is the repository's main checkout, so a run started in a linked worktree writes its journal under the main checkout and removing that worktree removes no journal.

The journal names the files of the run directory that belong to its events:

```mermaid
flowchart LR
    R["run directory<br/>&lt;runs-dir&gt;/&lt;run-id&gt;/"] --> J["events.jsonl<br/>journal"]
    R --> L["logs/<br/>agent session .jsonl<br/>exec attempt .log"]
    R --> A["artifacts/"]
    R --> O["outputs/<br/>one directory per<br/>agent attempt with outputs"]
    R --> K["owner.lock"]
    R -->|wave run| C["wave_commands.jsonl"]
    A --> P["prompt-*.md"]
    A --> W["workflow-&lt;sha12&gt;.yaml<br/>policy-&lt;sha12&gt;.yaml"]
    J -.->|log_path| L
    J -.->|prompt_path| P
    J -.->|copy_path| W
```

The logs are:

- `<flow>_<node>-<attempt>.jsonl` per agent session;
- `<flow>_<node>-<attempt>.<n>.jsonl` for the session continued after the `n`-th account-limit wait;
- `<flow>_<node>-<attempt>.log` per exec node attempt.

Each agent node start writes its rendered prompt to `artifacts/` without overwriting an earlier one:

- `prompt-<flow>_<node>-<attempt>.md` for a first attempt;
- `prompt-<flow>_<node>-<attempt>.r<n>.md` for a resume or a fresh-session retry of the same attempt;
- `prompt-<flow>_<node>-<attempt>.<n>.md` after the `n`-th account-limit wait, with `.r<n>` added when that name is taken.

The journal's `node_started` names the prompt file as `prompt_path`, and as `prompt_kind: resume` marks a start that sent the follow-up `resume_prompt` in place of the full prompt ([workflow.md](workflow.md#prompts)).
A node's declared outputs reach the journal through `$DOP_OUTPUT_DIR` ([workflow.md](workflow.md#outputs)).

## Run ownership

One process at a time runs a run.
It owns what it works on through file locks under `<runs-dir>`, so a second process is refused instead of working in the same lane.

```mermaid
flowchart LR
    W["wave or scheduler<br/>(dop run, dop resume)"] -->|owns| D["runs directory<br/>scheduler.lock"]
    W -->|owns| WR["wave run<br/>&lt;run-id&gt;/owner.lock"]
    U["run of one task<br/>(dop run --only, a scheduler's unit, a unit run)"] -->|owns| L["lane<br/>lane-&lt;unit-id&gt;.lock"]
    U -->|owns| R["run<br/>&lt;run-id&gt;/owner.lock"]
    C["dop close"] -->|"owns while it closes"| R
    C -->|"owns while it closes"| WR
```

| Lock | Held by | Refused while it is held |
|---|---|---|
| `scheduler.lock` | the wave or scheduler, until it ends | another wave or scheduler on the same `<runs-dir>`: of two started at once, one proceeds |
| `lane-<unit-id>.lock` | the run of a task, until it ends or parks | another run of that task, new or resumed |
| `<run-id>/owner.lock` | the process running the run | resuming it, and `dop close` |

- A refusal exits with code 1 and names the owner by pid and command, as in `run 20261209-1429-9fda is in progress on lane lane-TASK-0033: pid 4711 (dop run workflow.yaml --only TASK-0033) owns it`.
- A refused process journals nothing.
  A scheduler that is refused one unit ends that unit `failed` with the refusal, and runs the others.
- The lock ends with its owner, also one that was killed or lost with a reboot, so its interrupted run resumes at once.
  Processes the owner started do not hold it.
- A lock file exists while it is held, and after its owner died until the next one; leave it in place.
- The locks hold among the processes of one machine that share a `<runs-dir>`.
- A dopflow version without these locks holds none; a wave or scheduler of it is recognised by `scheduler.json` alone.

`scheduler.json` names a wave or scheduler by its `pid` and `process`, the boot id and kernel start time of that process.
It counts as running while that very process is alive, so another process that got the same pid does not.
Without `/proc`, the pid alone counts.

## The journal

The journal records what each run was given, as applied.
It holds one JSON event per line, and a line ends at a newline character alone, so a text in an event may hold U+2028, U+2029 or U+0085.
A crash or a full disk can leave a half-written last line: readers skip it, and the next append drops it.
The same holds for `moves.jsonl`, `resets.jsonl`, `stops.jsonl` and `wave_commands.jsonl`.
Every `run_started` (the first start and each resume) carries:

- the task as the task provider returned it at that moment (`task`: id, title, description, criteria, definition of done, notes, and `meta`, everything the provider adds about the task, such as the backlog-md provider's `references`; a null task field such as `notes` is left out, while `meta` keeps its null values);
- the workflow and the policy the engine parsed (`workflow_file`, `policy_file`: path, sha256 and `copy_path`), with a copy kept as `artifacts/workflow-<sha12>.yaml` and `artifacts/policy-<sha12>.yaml`, so an edit between resumes keeps both versions; both hash and copy the text the scheduler parsed when it started, not the file as it reads at run start; `policy_file` is absent without a policy;
  for a workflow with `extends`, the copy holds the merged and expanded workflow, the sha256 is that of the copy, `path` names the file being run and `workflow_file.extends` lists the base files, nearest first ([workflow.md](workflow.md#extending-a-workflow));
  a workflow that names environment variables in an expanded place is copied with their values too;
- the `dopflow_version`, and the commit of the git checkout the running dopflow code was imported from (`dopflow_commit`) with whether that checkout had uncommitted or untracked changes (`dopflow_dirty`), both absent for a dopflow that git does not track;
- the `--prefer`, `--route`, `--allow-harness`, `--stop-at` and `--on-busy` the run was started with (`route_override`: `prefer`, `routes`, a mapping of route key to its `accounts` and `prefer`, `allow_harnesses`, a list of harness names, `stop_at`, a mapping of account or `*` to the `five_hour` and `seven_day` fractions it sets, and `on_busy`, absent without the option), absent without them ([policy.md](policy.md#overriding-routes-for-one-run), [policy.md](policy.md#thresholds-for-one-run));
- the commit the lane was cut from (`base_commit`, as the workspace provider resolved it, never a ref name), absent when it resolves none, as with the local-dir workspace;
- the name that follows the base (`base_name`, such as `main`);
- for a wave run and a run outside a wave, the base of the run (`run_base`: `name`, `commit`, `branch`, the branch a landing writes, and `ref`, the `--base-ref` value), resolved at the first start of a pass and repeated by every resume of it ([scheduler.md](scheduler.md#the-base-of-a-run));
- the workflow's outputs declared with `record: true` (`recorded_outputs`), absent when it declares none ([workflow.md](workflow.md#recorded-outputs-and-experiment-arms)).

`run_started` of a run started under [`--intake`](tasks.md#narrowing-the-intake-with-intake) carries `intake_filters`, its clauses as `<field>=<value>` or `<field>!=<value>`; without a filter the field is absent.
A wave run's `run_started` carries `wave_units`, the units of the wave as the intake admitted them, `wave_unit_tasks`, the task IDs of each unit that is not its own one task, and no task.
The `run_started` of a wave run, a unit run and any other task run carries `worktree`, the name of the folder the run works in, as the workspace provider gave it.
A unit run's `run_started` carries its task (the first of a unit of several), `unit_tasks`, the task IDs of a unit of several tasks in the order of their passes, `wave_run`, the id of the wave run that started it, and `wave_outputs`, the outputs of the wave steps that ended before its pool, which it reads as its own.
The wave run journals each pool's units (`pool_started`: `node_id`, `units`, `unit_tasks` (the tasks of each unit that is not its own one task), `titles` (the title of each task by its ID), `items`, `order` (`critical-path` or `board`) and `order_source` (`workflow` or `cli`), for a pool over `wave.units` also `intake` (`fixed` or `live`) and `intake_source` (`workflow`, `cli` or `only`), and `kept_out`, each task its `items` named that the intake kept out, as `task` and `reason`), which unit run carries which unit (`unit_run_started`: `node_id`, `unit`, `run_id`, `lane`), each unit's end (`unit_run_ended`: `node_id`, `unit`, `run_id`, `landed`, `landed_tasks` (the unit's tasks that reached the wave lane), `status` as `ok`, `failed`, `parked` (a task of it parked), `closed` (a person closed its unit run, which other runs did not overtake) or `not_started` (the pool does not run it; a `run_id` then names the unit run that other runs overtook, which stays open unless a person closed it, see [Units that other runs completed](#units-that-other-runs-completed), or the unit run of a unit whose task the board no longer holds), and `error`), `pool_order` (`node_id`, `order`, `order_source`) when a resume takes the order from `--order`, `pool_intake` (`node_id`, `intake`) when a resume takes the mode from `--intake-mode`, and each pool's end (`pool_ended`: `node_id`, `landed`, `not_landed`).
When a unit run parks on an account limit or through an `exec` module's `park_on_exit`, the wave run journals `unit_run_parked`: `node_id`, `unit`, `run_id`, `account`, `until` (when the account frees up, epoch seconds), `wait_seconds`, `reason` (for a non-quota park) and `waits`.
`waits: true` means the pool waits for that reset and then continues the unit run, which journals another `unit_run_started` with the same `run_id`.
`waits: false` with an `account` or `until` means the reset lies beyond `policy.wait_for_reset_up_to_min`, so the pool holds the unit and starts no further one; without both, the pool sets the unit aside and goes on with its other units ([scheduler.md](scheduler.md#waves)).
A held unit whose reset comes within the wait later journals `unit_run_parked` again, with `waits: true`.
A parked unit run has not ended: it journals `unit_run_parked` instead of `unit_run_ended`, and `unit_run_ended` once the continued run ends.
A wave run that skips its land flow, because no unit landed or because of `--no-land`, journals `land_skipped` (`flow`, `reason`).
A run outside a wave journals it too when it ends ok under `--no-land` and its workflow has a land flow.
Neither journals it for `--no-land` when its land flow wrote the base in an earlier start of the same pass: the work is on the base then, whatever the last start was told.
A pass begins with a `run_started` without `resumed`, so what an earlier pass of a completed run landed does not count for the next one.
The land flow wrote the base when one of its `base-write` nodes moved the base's `HEAD`.
It wrote it too when at least one `base-write` node of it ran and every one that has to run completed.
Those that have to run are the ones that started, and every `base-write` step of the land flow, its `subflow` steps and its `switch` cases.
A step whose `when:` was decided false does not count, nor does what such a `subflow` or `switch` step runs, or a case its `switch` did not choose.
A step whose `when:` or `switch` is not decided yet counts, and so does every case of that `switch`.
An edge whose `goto` or `then` names a step of its flow takes back the decisions of the steps from the earliest of those on.
A unit run that leaves commits of other work out of its kept lane journals `lane_commits_left_out` (`lane`, `commits`, `refs`, the refs that keep the lane as it stood) before its first node ([scheduler.md](scheduler.md#kept-unit-lanes)).
A unit run of several tasks journals `pass_ended` (`task_id`, `landed`, `met_ac`, `met_dod`) for each task of a pass that ended ok, and its `run_completed` lists `landed_tasks`, the tasks the land flow landed.
A later unit run of the unit reads `pass_ended` to know which tasks a kept lane holds.
A kept lane holds a task until its latest pass has reached the base.
The pass of a unit run reaches the base once it landed on a wave lane and that wave run completed without `land_skipped`.
A wave run that has not completed, because it failed, parked or was closed, brought its lane there only if a `base-write` step of its land flow moved the base; a later step, such as a publish, can fail after that.
A wave run that skipped its land flow brought nothing there.
A task that a run outside a wave landed is on the base too.
A lane the engine released (`lane_release` with `released: true`) holds no task.
The passes of a unit run you closed stay on the lane, as its branch carries their commits: the next unit run of the unit that lands names them.
A lane somebody removed holds no pass from before, also none of a unit run that its wave continues: only what reached the wave lane stays.
The wave run that finds it gone journals `kept_lane_gone` (`node_id`, `unit`, `lane`, `tasks`, the tasks whose passes went with the lane, `done`, `under_way`, those of a pass that had not ended, and `on_wave_lane`, those the wave lane of this wave run holds) before a unit run of the unit starts or continues, or when its pool starts for a unit it does not take ([scheduler.md](scheduler.md#a-removed-lane)).
Its `done` lists those of the gone tasks that the board shows as done: `tasks` leaves them out, `on_wave_lane` keeps them, and no warning names them.
An event whose tasks are all in `done` is no warning.
The tasks in `on_wave_lane`, also those in `done`, are off the unit lane while that wave run can still bring them to the base, or has.
Once it is given up, a unit lane cut anew from its wave lane holds them again.
A continued unit run replays a pass it lost with its lane, names its task neither in `landed_tasks` of `unit_run_ended` or `run_completed`, and does not complete it.
It fails at a pass of `under_way` without replaying it, as the lane lacks what its nodes wrote ([scheduler.md](scheduler.md#a-removed-lane)).
A node it had not ended starts over on the new lane: before the lane is cut anew, the unit run journals `start_dropped` (`node_id`, `task_id`, and `session_id` when the node had bound a session).
The node's next start takes its workspace state from the new lane, which a restart (`--on-harness-switch restart`) and `attempt.start_head` then use, and it starts a new session on its route; no later resume returns to the dropped session or state, and a `takeover` passes on neither.
The unit run that lands a kept lane lists the tasks the lane holds from earlier unit runs in `landed_tasks`, beside its own passes, and the wave applies `landed` to them with the criteria their latest pass met.
A task that unit run was given again is listed only when it passed in that run.
A unit run that you closed or its wave left open names the passes it landed only in `pass_ended` (`landed`).
Each such landing also carried the tasks the unit's kept lane held then, which dopflow reads from the journals.
A task a landing carried stays among the unit run's `landed_tasks`, with its met criteria, when the unit lane is removed afterwards.
A unit run of several tasks whose pool names a `split` module journals `unit_planned` before its first pass: `source` (`split`), `node_id` (the split node, `<pool flow>/split`), `packages` (each `tasks` in pass order, lead first, and `reason`) and `left_out` (each `task`, `reason`, `kind`).
A resumed unit run reads its packages from that event and runs no split again; a unit run without a `split` journals none and runs one package per task ([workflow.md](workflow.md#packages)).
The nodes of a package carry the lead's `task_id`, and each task of the package has its own `board_transition` and `pass_ended` events.
It records which units a pool holds, never the text of their tasks.
A `run_completed` carries `board_owed`, the configured board transitions this end of the run owes: for each `task_id` and `event`, the `note`, `reason`, `kind` and `findings` of a `failure`, `exhausted` or `parked` write, or `landed`, `on_wave_lane`, `residual_error` and `met` of a `success` or `landed` write.
A `board_transition` carries `ok` and `error`, `applied` (the parts a failed write made), `owed_from` (the `ts` of the `run_completed` that owes a write made up later) and `superseded` ([tasks.md](tasks.md#failed-and-missing-board-writes)).
`dop report`, `dop audit` and the `Dopflow:` trailer work per unit run as per any run; a wave step's commit names the wave id where a unit's names its task ([dop audit](#dop-audit)).

When the workflow file at run start differs from the workflow the engine parsed, the run journals a `workflow_changed` event right after `run_started` (`path`, `parsed_sha256`, `file_sha256`, absent when the file is gone) and goes on with the parsed workflow.
For a workflow with `extends` or variables, both hashes are of the merged and expanded workflow; `file_sha256` is that of the file's own bytes when the file no longer reads, such as after a base was deleted.
When the policy file at run start differs from the policy the scheduler parsed, the run journals a `policy_changed` event with the same fields and goes on with the parsed policy: a scheduler reads its policy once, when it starts.
`dop run` prints either as a warning, and `dop status` and `dop report` show it with the hint to restart the scheduler to run the file as it is now.

Every `node_started` carries the enforcement the node runs under: its `access` level, the `sandbox` provider that confines it (or `none`) and whether its credentials are withheld (`credentials_withheld`).
Every `node_started` also carries the workspace `head` the attempt starts on (absent when the workspace provider resolves none) and `dirty`, whether the worktree held uncommitted changes (staged, unstaged or untracked; absent when the workspace provider cannot tell).
A writing agent node's `node_started` also carries `start_state`, the snapshot of the workspace its attempt started on, which `--on-harness-switch restart` goes back to; it is absent with a workspace provider that restores no snapshot ([scheduler.md](scheduler.md#restarting-a-node)).
Every module `node_started` also carries `fingerprint`, a sha256 digest of the module's definition and its prompt file's content.
A `node_started` of an agent node that the router chose an account for also records the key of the route that chose it as `route` (or `<key> (after <account>)` when an `after` branch matched; absent when no route matched and every account was a candidate) and the route's preference as `prefer` (`order`, `least-busy`, `least-headroom` or `most-headroom`), as `--route` and `--prefer` replaced them; a node that resumes its account repeats the route and preference that first chose it, and an experiment arm records none.
`dop status`, `dop plan` and a step comment name the account, harness, model, effort, experiment and arm of an attempt as its own `node_started` journaled them, and read its session log as that harness writes it.
A start that continues an attempt that has not ended keeps the attempt's route, unless its `switch_mode` is `takeover` or `restart`.
An interactive `exec` node's `node_started` also records its `stdin`: `terminal` when it ran on `dop run`'s terminal, `closed` when it ran without one.
The event that ends an `exec` attempt (`node_completed`, `node_failed`, or `node_waiting` for `park_on_exit`) records the rendered command as `cmd` and its exit code as `exit_code`.
It also records what the command reported in `$DOP_EXEC_META_FILE` ([workflow.md](workflow.md#runner-cost)): `cost_usd`, its runner total, and `runs`, one entry per remote run with `target`, `backend`, `run_id`, `cost_usd`, `duration_ms`, `command_ms`, `cpus`, `memory_gib` and `cost_source`; each is absent when not reported.
`unlisted_estimated_usd` is the part of `cost_usd` that runs left out of `runs` marked as `estimated`, absent without one.
The reports of the calls of a retried command add up in the one event.
A cancelled `exec` node whose command had reported a cost or remote runs journals `node_cancelled` with `node_id`, `task_id`, `cost_usd`, `runs` and `unlisted_estimated_usd`.
It ends no attempt: the node stays interrupted and `dop resume` runs it again, and what that run reports counts on top.
`dop status`, `dop report` and `dop run --log` count the cost of the runs marked `estimated` as estimated, at most `cost_usd`, and the rest of `cost_usd` as measured.
Where every listed run with a cost is estimated, a rest of at most $0.00005 is the runner's rounding of its total and counts as estimated too.
A `node_completed` of a node that moved the workspace's HEAD records the new HEAD as `head`.
When the node added commits on top of the HEAD it started on, it also records their size as `commit_size`: `files`, `added` and `deleted` lines, a binary file counting 0 lines.
The size is taken when the node ends, because a later rebase replaces those commits and git may drop the replaced ones.
A node that replaced its start HEAD, such as a rebase, records no `commit_size`, and neither does a workspace provider without `commit_stats` ([api.md](api.md)).
An `exec` module with `park_on_exit` that exits with that code journals `node_waiting` with the command's stderr or stdout as `reason` and ends the run interrupted with no `run_completed` and no task transition, posting the reason as a board comment when the task provider declares `can_comment`.
An `exec` module with `retry_on_exit` runs its command again within the same attempt while it exits with a listed code, and parks the run the same way once the reruns are spent ([workflow.md](workflow.md)).
An `on_fail` edge with `park: true` parks the same way, with `parks_step: true` on the `node_waiting` of the failed step ([workflow.md](workflow.md#parking-on-a-failed-step)).
A node whose `lock:` is not free at once, a unit run that has to wait for its turn to land on its target branch, and an agent node that waits for a slot of accounts at `max_concurrent` ([policy.md](policy.md#busy-accounts-on_busy)) journal `lock_waiting` before the wait: `node_id` (for a landing, the land flow), `task_id`, `kind` (`lock`, `land` or `account`), `lock` (the lock's name, for `land` the target branch, for `account` the full accounts joined by commas) and `holders`, each with `run_id`, `task_id` and `node_id`.
A lock with a count above 1 names every holder.
A holder of a listed lock or of an account can be a run of another `dop` process and another runs directory ([policy.md](policy.md#limits-across-runs)).
`holders` is empty when another process holds the slot and its slot file names no run.
A wait for an account is journaled only where the machine's slots count it, and follows the `node_waiting` that names the accounts.
`lock_waiting` is journaled again when the holders change while the wait goes on, also when a landing run moves to another node, so the last one names the current holders.
A holder that has its turn to land and runs no node yet has no `node_id`.
`lock_acquired` (`node_id`, `task_id`, `kind`, `lock`; for `account`, the account the node got a slot of) ends the wait, and a lock or slot that is free at once journals neither.
The wait comes before `node_started`, so it is no part of the node's duration.

An `interactive: true` module with `on_detached: skip` that runs without an attached terminal journals `node_skipped` (`node_id`, `flow`, `step_id`, `module`, `task_id`, `reason`) instead of `node_started`, and the run goes on as if the node had completed ([workflow.md](workflow.md#modules)).
`dop resume` or the next `dop run` continues the run at that node without repeating finished nodes.

A run that ends ok with a landed lane that holds uncommitted changes journals `landed_dirty` (`task_id`, `lane`, `path`, `base`) before `run_completed` ([scheduler.md](scheduler.md#lane-release)).
`dop run` prints it as a warning, `dop report` lists it under `warnings`, and `dop status` shows it, also for the other unit runs of the last scheduler or wave.

A `file-tasks` step journals as a node of type `file-tasks`: `node_started`, then one `task_created` per task it creates (`node_id`, `attempt`, the draft's `index`, the `created` task ID and the `labels_dropped` by the board), then `node_completed` with its `into` output.
A resumed run continues an interrupted step and creates only the drafts no `task_created` names.

A `switch` step journals `switch_taken` (`node_id`, `flow`, `step_id`, `by`, `value`, `target`) before its target flow's first node.
A `parallel` step journals `parallel_ended` once all its members have ended: `node_id`, `flow`, `step_id`, `attempts` (the attempt of each member, by module), `failed` (as its `into` output), `min`, `into` and `outcome`, one of `ok`, `failed` and `waits`.
With `waits` it also carries `account`, `until` (epoch seconds) and `wait_seconds`, and the failed members run again as their next attempt.
The `node_started` of a member names the step in `parallel`.
A resumed wave runs every member again that a failed `parallel` step names in `failed`.
A resumed run continues in the journaled target flow without repeating finished nodes.

Each decision of a step's or an edge's `when` journals `when_evaluated`: `node_id`, `flow`, `step_id`, `edge` (`on_fail` or `on_findings`, absent for the step's own `when`), `when` (the expression), `holds`, and `forced`, true when it holds without being evaluated ([workflow.md](workflow.md#when-a-condition-is-decided)).
A resumed run reads the decisions back in order and evaluates a `when` only where the journal holds none.
The next attempt of a step that parked the run, or of a node that failed a resumed wave, decides anew every `when` and `switch` decided after the earlier attempt started.

Each live board write from an agent session through `dop board` ([tasks.md](tasks.md#agent-board-channel)) journals a `board_write` event (`node_id`, `task_id`, `attempt`, `op`, `target_task_id`, `request_key`, `result`, `labels_dropped`, `ok` and `error` when failed).
`dop board search` and `dop board show` are reads and journal nothing.
When an interrupted execution resumes, the broker matches incoming requests by `op` and `request_key` against the execution's successful `board_write` events and returns the recorded `result` without repeating the write on the board.

When a new run starts a task under `rounds.across_runs: keep` (the default), it reads only the latest run recorded in the task's `runs` list (`Task.runs`) and never scans every journal.
It journals `rounds_carried` (`task_id`, `from_run`, `edge_counts`, `commit`) when it carries counts forward, so the latest run's journal always holds the cumulative counts.
When the earlier run's commit is no longer reachable in the lane (`WorkspaceProvider.contains`), or its journal is missing under `--runs-dir`, the run prints a warning, journals `work_discarded` (`task_id`, `discarded_run`, `commit`, `reason`, `prior_edge_counts`) and counts from 1 again.
When `dop reset <task>` reset the task's rounds, the next run consumes it and journals `rounds_reset` (`task_id`, `from_run`, `reason`, `actor`).

## Silent steps

A running agent or `exec` step that writes nothing to its log for longer than `policy.silent_step_after_min` ([policy.md](policy.md#policy-options), default 20 minutes) journals `step_silent`: `node_id`, `step_id`, `task_id`, `attempt`, `last_write`, `log_path` and `after_min`.
`last_write` is the time of the last write to the log, or the start of the session or command when it has written nothing.
It is a report only: the step is neither stopped nor retried, and its outcome is that of a step without the report.
One silence is reported once; a step that writes again and falls silent again is reported again.

```mermaid
stateDiagram-v2
    Writing --> Silent: nothing written for longer than the limit
    Silent --> Writing: the log is written
    note right of Silent: step_silent, once
    Writing --> [*]: the step ends
    Silent --> [*]: the step ends
```

An agent session's log grows with each line its runner writes.
An `exec` command's output reaches its log when the command ends; until then each piece of output moves the log's modification time, so a command that prints is not silent.
A command that buffers its output or redirects it elsewhere is silent for dopflow.
An interactive `exec` command on the terminal writes nothing to its log and is not watched.
Waiting for an account's reset and the pause of `retry_on_exit` count as no silence.
No notifier receives the report.

## dop run --log

`dop run --log` prints each journal event live, one line each.
A node start shows runner, model and session log path; a completion shows duration, tokens, cost and outputs; failures, denials and edges taken get a line too.
A [silent step](#silent-steps) gets a `step_silent` line with task, step, attempt, the time of the last write and the whole path of the log.
The runner's own stream stays in the session log file named on the node's start line.
Outputs print as summaries, paths relative to the run directory, and lines are cut to the terminal width, except a `step_silent` line.
`--log-full` prints declared outputs whole as JSON and never cuts a line.

## dop run --detach

`dop run --detach` and `dop resume --detach` start the scheduler, or for a wave workflow the wave run, as `dop run --log` (or `dop resume --log`) in a new session, print its pid and log file, and return.
They report it as started once it has registered itself in `<runs-dir>/scheduler.json`, and wait for that as long as it takes.
A scheduler that ends before it registers, for example on a wave run that a failed wave run blocks, is not reported as started: the command prints the last 20 lines of its log and the log file, and exits with the scheduler's exit code.
That code is `0` when there is nothing to start, as for a wave whose intake admits no task.
The scheduler has no controlling terminal and its stdin is closed, so it keeps running when the calling shell ends.
Its stdout and stderr go to `<runs-dir>/scheduler-<utc-time>-<caller-pid>.log`; `--log-full` is passed on.
`<runs-dir>/scheduler.json` names its pid, so `dop status` and `dop tail` follow it as they follow an attached scheduler; [`dop stop`](#dop-stop) stops it.
The detached scheduler runs in the current directory and loads no Python module from it.
`--detach` refuses `--only`, which runs one task without the scheduler.
A detached wave run forms its units by every `units.by`, as an attached one does.
It checks the setup before it starts the scheduler: a workflow, policy, task board or sandbox that does not load, `units.by` other than `task` in a workflow without a pool, a `--harness` that is not installed, or another scheduler alive on the runs directory exits 1 without starting one.
It also refuses a workflow with an interactive step that has `on_detached: fail`, and warns for one with `run` or `skip`.
For `dop resume --detach`, the runs outside a wave count only if the resume continues them, now or once the wave run they wait for ends: the newest such run of each task that no other process runs, each with the workflow it goes on with.
An older run of the same task, a run another process has in progress and a run that another one overtook refuse nothing.
Without `--detach`, the scheduler runs in the calling process.

## Intake filters

The `--intake` clauses of `dop run` are journaled as `intake_filters` on the `run_started` of each run it starts: the wave run and its unit runs, or each run of the scheduler.
`dop run --detach` passes them to the scheduler it starts.

A continued run keeps the filters it started with, and `dop resume` takes no `--intake`.
A continued wave run takes new units by them, also in a pool with `intake: live`.
`dop run --intake` with other clauses than the waiting wave run started with is refused and names both; the same clauses, or none, continue it.
`dop wave add` and `dop wave refresh` read the filters of the running wave.

## dop status

While the scheduler runs it keeps `<runs-dir>/scheduler.json` current.
A wave run keeps it the same way, with `wave` naming the wave run and `units` its unit runs, so `dop status`, `dop tail` and `dop close` see the wave as they see the scheduler.
The wave writes it at each journal event of the wave run and its unit runs and every ten seconds, so the accounts show their running sessions and their current quota.
The quota probes of the ten-second write run off the scheduler's event loop, and an adapter's cache decides when a probe starts.
`dop status` shows a compact header (status, progress bar, unit counts, total cost and tokens, and any parked alerts with reset countdowns), a compact table of active lanes (lane, run id, unit, flow breadcrumb, last decoded session line when enabled, runner and account, run and step elapsed time, agent session activity or quiet duration, cost and token breakdown), accounts with utilization bars against their stop thresholds and, in the state column, the time left until each quota window resets with its local clock time (for a blocked account, until it frees up), waiting tasks, recent journal events and unfinished runs.
It redraws every two seconds on a terminal and prints once otherwise.
On a terminal, a footer lists the active toggles and scroll controls: arrows, PgUp/PgDn, Home/End or `j`/`k` scroll a tall frame, `d` toggles completed wave units, `u` toggles unfinished runs outside the scheduler, `t` toggles the last decoded session line per lane, `e` toggles recent events, `s` requests a soft stop as [`dop stop`](#dop-stop) does and pressed again undoes it, and `q` or Ctrl-C leaves the view and prints the last frame once.
A window whose reset time is unknown or has passed shows none.
The `Active` column of an account with `max_concurrent` counts the sessions of every `dop` process on the machine.
Below the accounts, and after the latest run when no scheduler runs, `Slots in use by all runs` lists each account and listed lock with a held slot, how many, and the runs, tasks and nodes that hold them ([policy.md](policy.md#limits-across-runs)).
While a [silent step](#silent-steps) stays silent, `dop status` shows its report as a warning, in the scheduler view and for the latest run; the warning goes when the log is written again, the step ends, or no process owns the run.
A run that waits for a lock or an account's slot shows it in its lane row, such as `waiting for lock 'base' held by run 20261227-1614-5c97 (TASK-2, land/gated-merge)`, `waiting for a slot of account 'claude-sub' held by …` or `waiting to land on 'dop/wave' held by …`, every holder of a counted one included.
In place of the step time, the row shows how long the wait has lasted, and it shows no session activity or log line until the wait ends.
Without a running scheduler, the latest run shows the same text on a `Waiting:` line.
A wait shows only while a process owns the run and ends with the run or its resume.
A node that waits for an account's quota shows as [Quota waits](#quota-waits) describes.
`dop status` also shows every run parked on quota or through an `exec` module's `park_on_exit` with its reason.
The header counts done units with the failed and the parked ones apart.
`dop status` also shows the running wave, or else the wave of the latest run (that run, or the wave run that started it): the wave run, whether it runs, and a chain of the wave's pools and its own steps in journal order, such as `build-lanes ✓ 11/13 → verify-after-lanes● 12m`.
A pool shows its landed units over all its units, a step the marks of the lane breadcrumb (`✓` done, `✗` failed, `⏸` waiting, `●` running) and, from the second attempt, its attempt number, so a repair call such as `wave-repair#1` appears in the chain.
The chain lists the steps that ran or run, not the steps still to come, and a long chain is trimmed at its start.
While a wave step outside a pool runs or waits, `Active Lanes` has a `wave` row for it, also when no unit runs: the step, its module, the runner, model and account of an agent step, the run and step age, active or quiet, the waiting reason, the last log line (toggle `t`), and at most the latest configuration change of a resume, on one line.
The header's cost and token totals and `Recent events` include the wave run's own steps.
Each pool of the wave then has a table of its units in start order, with the order, the unit run, the unit's status and its lane, and, once a unit run split its tasks into packages, a `Packages` column (`T-1 + T-2, T-3`: the tasks of a package joined by `+`), and a line `waiting by start order` that lists the units whose unit run has not started.
A unit's status is `waiting` (not started, or its unit run waits for its account's reset), `running`, `interrupted` (held beyond the wait) or the end of its unit run: `ok`, `failed`, `parked`, `closed` or `not_started`.
A pool the flow runs more than once shows its latest run.
Without a running scheduler, `dop status` shows the latest run, with status `parked` and the park's kind and reason when a node parked its task, or status `interrupted` and the parked reason when a node parked the run (on quota or through `park_on_exit`).
When unfinished runs exist (runs without `run_completed`), `dop status` lists them and whether each is interrupted (with its parked reason when one is journaled) or closed.
`dop status` writes nothing.
Besides the runs directory it reads the machine's slots directory.

### Quota waits

While a run waits for the quota of an account ([scheduler.md](scheduler.md#accounts-quotas-and-limits)), its lane row names the node that waits, the reason and the local time at which the wait is expected to end, such as `build/challenge waiting: parked on agy-claude: 5h quota 87% (>= 80%) · until 17:30`, with the weekday when that is another day.
In place of the step time, the row shows how long the wait has lasted, and it shows no session activity or log line until the wait ends.
A wave step outside a pool shows the same in its `wave` row.
Without a running scheduler, the latest run shows the same text on a `Waiting:` line.

`quota_wait` of a unit in `dop status --json` holds the same: `node_id`, `reason` without control characters and line breaks, `since` and `until` as epoch seconds.
It is read from the run's last `node_waiting` without `parks_step` that carries a reset time (`resets_at`) or a duration (`wait_seconds`): `since` is the time of that event, `until` its reset time, else `since` plus the duration.
The wait lasts only while a process owns the run.
It ends when the node starts, completes or fails, when the run ends or is resumed, and when the node goes on to wait for something else, such as a lock or a free slot of an account.

### Parallel members

While a run is at a `parallel` step, its lane row names every running member and then each waiting one with what it waits for, such as `review-opus, review-neon running · review-carbon waiting for a slot of account 'agy-gemini' held by run …`.
The latest run shows the same on a `Parallel:` line, and the list of open runs names the node of each such member.
In `dop status --json` the unit then holds `members` in place of `lock_wait` and `quota_wait`.

### dop status --json

`dop status --json` prints one JSON object once and never redraws, also on a terminal.
With `--watch` it stays open and streams the object ([below](#watching-for-changes)).
It is the contract for consoles; `scheduler.json` itself has none.
Its keys:

- `workflow`: the workflow's name;
- `live`: `true` while a scheduler runs, `false` otherwise;
- `started_at`, `updated_at`, `stopped_at`: UTC times, `null` when unknown;
- `stop_reason`: why it stopped, `null` while it runs;
- `units`: a list, each with `id`, `title`, `status`, `lane`, `run_id`, `current_node` (the node id the unit's run is at, `null` before any started), `account`, `harness`, `model` and `effort` (those of the current attempt at that node, `model` as the runner reported it, else the requested one; each `null` when unknown, as for a step without an agent) and `error`, and, only while its run waits for a lock, `lock_wait`: `{kind, lock, node_id, since, holders}` as in `lock_waiting` ([The journal](#the-journal)), `since` being when the wait began, and, only while its run waits for the quota of an account, `quota_wait`: `{node_id, reason, since, until}` ([Quota waits](#quota-waits)), and, only while its run is at a `parallel` step, `members`: a list of `{node_id, status, waiting, account, harness, model, effort}` with `status` `running` or `waiting` ([Parallel members](#parallel-members));
- `waiting`: the tasks that wait to start, or the units of a running wave that its pools have not started, each with `id`, `title` and `reason`;
- `accounts`: each account's state as the scheduler sees it (`name`, `harness`, `active`, `max_concurrent`, `shared`, utilization and reset time of each window, `blocked`, `reason`, …); with `shared: true`, `active` counts the sessions of every `dop` process on the machine; `five_hour_resets_at` and `seven_day_resets_at` are epoch seconds, `null` when unknown;
- `slots`: only while a run on the machine holds one, each account and listed lock with a held slot: `kind` (`account` or `lock`), `name`, `in_use` and `holders`, each with `run_id`, `task_id` and `node_id`;
- `summary`: a list of lines that sum the wave or the scheduler up: workflow, landed units of all, failed and parked ones, lanes in use, waiting units and cost, then each account in use with its utilization and each blocked account with its reset;
- `rows`: a list with one entry per unit, for a console to show as a table ([rows](#rows)).

While a scheduler runs, `units` are its units with its unit status (`running`, `ok`, `failed`, `parked`, `interrupted`).
A wave's unit also reads `waiting` while its pool waits for its account's reset, and `interrupted` while the pool holds it beyond the wait.
Without a live scheduler the object describes the latest run with `live: false`: one unit, the run's task, with the run's status (`completed`, `failed`, `parked`, `interrupted`, `running`, `closed`), `stopped_at` the end of its latest segment (`null` while it runs or after an interruption), `stop_reason` its close reason, task park or waiting reason, and empty `waiting` and `accounts`.
For a running or the latest wave, `wave` holds `{run_id, workflow, status, live, step, pools, steps}`, `steps` the chain as `{node_id, kind, status, attempt, landed, total}` in journal order (`kind` is `pool` or `step`, `status` is `ok`, `failed`, `running` or `waiting`, `landed` and `total` count a pool's units and are null for a step), each pool `{node_id, units, waiting}` with `units` as `{id, title, tasks, order, run_id, status, lane, error, packages}` in start order (`title` the title of the unit's first task with the number of its others, as in `Move the header (+1)`, `tasks` its tasks as `{id, title}`, `packages` the lists of task IDs a unit run split its tasks into, `null` before it planned them or without a split) and `waiting` the unit ids that have not started; any other run has no `wave` key.
While a process runs the wave, `wave.status` is `running`.
With no runs it prints the same keys with `null` values and empty lists, `summary` says so, and it exits 0; `slots` is there too while a run of another runs directory holds one.

#### rows

`rows` holds every unit of the running or latest wave once, or without a wave the units of the scheduler or the latest run.
Units that failed, parked or were interrupted come first, then the running ones, then the waiting ones in start order, then the landed ones, the latest first.
While a wave step outside a pool runs or waits, and when the wave ended at one without success, a row with the id `wave` stands for it.
A key that does not apply is `null`.

- `id`, `title`, `tasks`: the unit, its title and its task IDs;
- `status`: the unit's status as in `wave`; a unit whose wave no process runs any more reads `interrupted`;
- `tone`: how a console colours the row: `good` (landed), `bad` (failed), `warn` (needs a look), `live` (runs) or `dim`;
- `run_id`, `lane`: the unit run and its lane;
- `worktree`: the name of the lane's folder on disk, `null` for a run journaled without it;
- `step`, `attempt`: the step the unit is at, with its round from the second one on (`review ↻3`), and the attempt number of that step; between two steps the one that ended, with a `✓`;
- `runner`: runner, model, effort and account of an agent step, `null` for any other;
- `started`, `step_started`, `ended`, `last_activity`: the start of the unit run and of its step (between two steps, the end of the last one), its end, and the last write to the running session's log, in epoch seconds;
- `cost_usd`, `cost_usd_estimated`: the recorded cost and, apart from it, the estimated one, a running session included;
- `place`: the place of a waiting unit in the start order of its pool;
- `note`: one line on why the unit failed, parked, waits or needs a look;
- `detail`: the lines of a detail panel: how long the unit run took (while it runs, since when) with its cost, the tasks of a unit of several, the current step with who does it, the last session activity with its time, the error or park reason, the unit run, and then every step the run started, the latest first, with its mark, start, duration, cost (`~` before an estimate), who did it (the model of an agent, `script` for a command) and what it came to: its verdict and findings, `clean` for none, or the error of a failed step in full, up to its last 200 lines; a command that went well is `dim`;
- `accounts`: the lines of a side panel, the same in every row: each account with its sessions in use, both windows as a bar with the limit and the reset, and its block, then the tokens of all runs shown.

The verdict is a step's output `<module>.verdict` when it holds a short word, such as `pass`.

A line of `detail` and `accounts` is a string, `{text, tone}`, or a list of both that make up one line.
No text names an age, only the time something happened, so a console counts ages on from the epoch seconds.

Units of a wave land one after the other, and the journal of a unit that waits for its turn says nothing.
So when a unit has run no step for 30 seconds while another one lands, `note` names that one as the probable reason.

A round begins when a step starts again after it completed or after it sent the flow back itself.
A start after an error, a wait or a resume belongs to the round before.

A running row turns `warn` in two cases, and `note` and `detail` say which:

- its step runs for more than a minute and longer than twice the median and than each of the step's last ten green runs in the same workflow, counted from three such runs on (a command that left findings is no green run);
- its agent session has logged nothing for ten minutes.

#### Watching for changes

`dop status --json --watch` prints the whole object as one line at once, and again as one line after each change.
It looks once a second for a write to a journal, to `scheduler.json` or to the log of a running session, and reads everything anew every 30 seconds, since a row turns `warn` without a write.
A change of `updated_at` or of an account's `wait_seconds` alone prints no line.
The stream goes on when a wave ends and when the next one starts, and writes no file.
It ends on SIGINT, on SIGTERM and when nobody reads its output any more.
`--watch` goes with `--json` and without `--context`.

The keys before `rows` read the same with and without `--watch`.
Titles, reasons and session lines come from outside dopflow; every text of the object is free of terminal escapes and control characters.

[examples/yard-tui.toml](https://github.com/dop-hq/flow/blob/main/examples/yard-tui.toml) is a manifest for yard-tui, a terminal console that reads the JSON CLIs print: a Wave view over the stream of `dop status --json --watch` (`rows` with `summary`, the row's `detail`, `dop report <run_id>` on `z`, `accounts` as a side panel on `m`, [`dop diff <run_id>`](#dop-diff) on `D` and the [outline](#dop-session-outline) on `L`), Waiting (`waiting`) and Accounts (`accounts`) views over `dop status --json`, a Runs view over `dop report --json --since` (the outline on `L` too), and a Sessions view over [`dop session list --json`](#dop-session) whose detail is the selected session's prompt.
Its `[context]` header reads `dop status --json --context` for pipeline stages, scheduler counts, optional burst profile and spend, and host load.
`dop init` writes this manifest to `.dopflow/yard-tui.toml` of a project ([policy.md](policy.md#dop-init)); start `yard-tui --manifest .dopflow/yard-tui.toml`.
Its `cwd = ".."` is relative to the manifest and names the project root, where the commands run and find the runs directory.

## Actor

With `journal.actor: true` in the workflow ([workflow.md](workflow.md)), the events of an operator action carry `actor`, an object with `name` and `email`: `user.name` and `user.email` of git config in the repo the run works on.
The operator actions are the start of a run and its resume (`run_started`, also when a parked task is run again after its answer), accepting configuration changes on resume (`resume_changes_accepted`), and `dop close` (`run_closed`).
`dop close` reads git config in the working directory, and records the actor only for a run whose `run_started` carries one.
With the setting off no event carries `actor`.
A session is never an actor.
A run with the setting on whose git config lacks `user.name` or `user.email` stops before its first node, and `dop close` of such a run closes nothing; both name the missing key.

## Configuration changes on resume

A resume compares the configuration at this start with the first `run_started` and the journaled `node_started` events of the interrupted run's latest pass (the events from the last `run_started` without `resumed` on):

- `workflow`: the parsed workflow file's sha256 (a workflow with `extends` keeps the one it started with, [below](#resuming-a-workflow-with-extends));
- `policy`: the parsed policy file's sha256;
- `dopflow_version` and `dopflow_commit`: the running dopflow version and checkout commit;
- `node:<key>`: each journaled node's `fingerprint` compared against the current module definition and prompt file, and any journaled node key the current workflow no longer has.
  The split node `<pool flow>/split` of a unit run is compared against the `split` module of the pool that started the run.
  A pool whose `split` names no module of the current workflow leaves the split node without one, so it counts as removed.
  A templated prompt path (`prompt`, `resume_prompt`) renders for this with the journaled node's own task, as the board holds it now (its ID alone once the board no longer has it), the run's unit, the node's `package.id`, `package.tasks` and `package.ids`, and the outputs its pass had delivered when the node started ([workflow.md](workflow.md#prompts)).
  The comparison holds no other template value, such as `attempt.*`, `run.*`, `wave.*`, `base.*`, `lane.*`, `failure.*`, `history`, `snapshots` or a `details` list, and renders no path of a wave step, so a node whose path reads one can count as changed.

`resume.on_change` in `workflow.yaml` decides what a difference does ([workflow.md](workflow.md#top-level-keys)).
With `warn` (the default), the resume journals one `resume_config_changed` event (`run_id`, `changes` of `{item, old, new}`), shows each change in the resume plan (`dop plan`, `dop run`, `dop resume`), warns on stderr and goes on.
`dop status` sums the event up in one line, such as `resumed with changes: workflow, policy, dopflow 58049a4 → 7680956, 21 steps in 4 tasks (1 removed)`; `dop report`, `dop run --log` and `dop audit` print every change.
With `stop`, the resume stops before its first node without writing to the journal, names every unaccepted change and names the `--accept-changes` command that accepts them.
Running `dop resume --accept-changes` or `dop run --only <task> --accept-changes` journals `resume_config_changed` and `resume_changes_accepted` (`run_id`, `changes`, and `actor` when `journal.actor` is on) and goes on.
A later resume under the same already-accepted changes goes on without asking again; any further change stops again.

### Resuming a workflow with `extends`

A run of a workflow with `extends` resumes on the merged workflow it started with, read from the copy under `artifacts/`, also under `dop run` and in each unit run of a wave.
Such a run belongs to the workflow file it started from, so another file of the same workflow name does not continue it, and a moved file does not find it.
A run of a single-file workflow belongs to its workflow name.
`dop resume` takes the workflow name and whether there is a pool from the merged workflow of the unfinished run, so it continues the run after either changed in the files.
`dop run` continues such a run only while the file declares the name it started with and, as before, a pool or none.
Else it starts a new run as usual and names the unfinished run that waits for `dop resume`, unless another process runs that one.
It names a run that waits for a wave run ([below](#resuming-a-workflow-with-extends)) with that wave run.
A wave run that waits keeps a file that still has a pool from starting a new wave, so under a new name `dop run` refuses and names `dop resume`.

One file can have unfinished runs of both kinds, after its pool was added or removed.
One `dop resume` then continues both: the wave run first, then the runs outside a wave.

```mermaid
flowchart TB
    R["dop resume"] --> W{"unfinished wave run of the file?"}
    W -->|yes| V["continue the wave run"]
    V --> S{"signal or soft stop?"}
    S -->|yes| N["name the runs left unfinished"]
    S -->|no| L{"runs outside a wave that may be continued?"}
    W -->|no| L
    L -->|yes| C["continue them in lanes"]
    C --> N
    L -->|no| N
```

The exit code is that of the last part that did not end ok.
Which runs outside a wave may be continued is decided after the wave run, so a resume continues none the wave run just overtook.
At its end it names every unfinished run of the file that it did not continue: an overtaken run with `dop close`, a waiting run with the wave run it waits for.
It names a unit run only when other runs completed what it had left to do ([Units that other runs completed](#units-that-other-runs-completed)).
A scheduler runs one run of a task at a time, so with two unfinished runs of one task it continues the latest and names the other.

Two rules hold a run of a workflow with `extends` back:

- A run whose task another run, started from the same file, completed after it started is overtaken and not continued.
  When that other run started does not matter: what counts is when it brought the task to the base.
  A run of a task that was done before and set back to `ready` is therefore not overtaken by the earlier completion.
  Each pass of a run outside a wave counts on its own: what a later pass of a completed run does, or skips, changes nothing about an earlier one.
  A run outside a wave completes its task when it completes ok, unless it skipped its land flow (`--no-land`, journaled as `land_skipped`), as its work then did not reach the base.
  A run finished with `--no-land` after its land flow wrote the base, such as one that parked at a step after its merge, completes its task.
  A unit run, also of `units.by: parent` or `label`, completes each task it landed, also from a kept lane and also when it failed or parked a task afterwards (`land_per: task`).
  Once it completed, it also completes each task whose pass ended ok, so never one its `split` left out, nor one whose pass it lost with its removed lane ([The journal](#the-journal)).
  A unit run that passed a task itself is overtaken for it only by a completion after that pass, as the newer pass has yet to reach the base.
  A unit run you closed lands nothing more, so only a pass it landed counts for this: a completion that came before a pass it never landed overtakes it too.
  What a unit run completes counts when its wave run completes; a wave run that failed, was closed or skipped its land flow (`land_skipped`) brought nothing to the base.
  A unit run you closed completes the tasks whose pass landed (`land_per: task`), with those of the kept lane its landings carried along.
  So does a unit run its wave left open ([Units that other runs completed](#units-that-other-runs-completed)).
  `dop run` starts a new run of the task instead, `dop run --only <task> --run-id <run-id>` refuses the overtaken one, `dop plan` previews no resume of it and `dop resume` takes no settings from it.
- A unit run of an unfinished wave may yet complete the task of a run outside the wave.
  `dop resume` therefore does not continue that run while an unfinished wave run of the same file has a unit run that holds its task, and takes no settings from it.
  An open or completed unit run holds the tasks of its unit, without those its `split` left out, and those on its unit's kept lane; a failed or parked one holds what it landed, and a closed one the tasks whose pass landed, with those of the kept lane its landings carried along.
  A unit run its wave leaves out, as other runs completed its tasks, holds only what it landed.
  The run waits until that wave run completes or is closed, and is continued then unless the unit run overtook it.
  This rule is one of `dop resume` alone: while the file declares the name the run started with and no pool, `dop run` continues the run and `dop plan` previews that, also while the wave run is unfinished.

Changes to the file being run or to a base apply to new runs: the resume journals `workflow_changed` and makes no `workflow` change that `resume.on_change` acts on.
Prompt files are not part of the copy: they are read from their directories as they are now, and a changed one is a `node:<key>` change.
`dop resume` needs no base: when the workflow file no longer loads, it continues with the merged workflow of that run and says so.
`dop run` picks new tasks too, so it needs the files to load.
A copy that is missing, changed or no longer valid stops the resume of its run, and `dop close` closes such a run; the other runs continue.
`dop plan` stops with the same message while it is the run to preview.
To apply a corrected file to an unfinished run, close the run and start a new one.
`dop plan` previews the merged workflow of the run it would resume, and `dop wave add` and `dop wave refresh` use that of the running wave.

## dop stop

`dop stop` ends the running wave or scheduler, attached or detached, in one of two ways:

| Way | Command | Attached run | Running units | Waiting units |
|---|---|---|---|---|
| soft | `dop stop` | first Ctrl-C | finish and land | do not start and keep their board status |
| at once | `dop stop --now` | second Ctrl-C | their sessions are cancelled; the run ends interrupted and `dop resume` continues it | start after `dop resume` |

```mermaid
stateDiagram-v2
    running --> stopping: dop stop, first Ctrl-C, s in dop status
    stopping --> running: dop stop --undo, s in dop status
    stopping --> ended: running units landed, the wave landed
    running --> interrupted: dop stop --now, SIGTERM
    stopping --> interrupted: dop stop --now, second Ctrl-C
    interrupted --> running: dop resume
```

- After a soft stop a wave runs the steps after its pool and lands, as any wave does.
  Its waiting units end `not_started`, so `<pool id>.not_landed` names them.
  A pool over a declared output, such as the fix tasks of the wave's review, still runs: its work belongs to finishing the wave.
- A unit run that waits for an account's reset counts as running, so a soft stop waits for it too.
- `dop stop --undo` takes a soft stop back while units still run; with none to undo it exits with code 1.
- A soft stop appends `stop_requested`, and `--undo` appends `stop_undone`, to `<runs-dir>/stops.jsonl`, each with the `pid` and `started_at` of the running process, so it never reaches a later run.
  The wave journals `pool_stopping` (`node_id`, `stopping`), and `scheduler.json` shows `stopping`.
- `dop stop` refuses with exit code 1 when nothing runs, and when the running process is older than the command; `--now` works there too.
- `--now` signals the recorded process only: a pid that belongs to another process since a crash exits with code 1.
- SIGTERM and a closed terminal cancel at once, and so does the first Ctrl-C of `dop run --only` on a workflow without a pool.

Runners and `exec` commands run in a session of their own, so a Ctrl-C reaches dopflow only.
The processes they start end with them ([Node processes](#node-processes)).
An `interactive` `exec` command shares dopflow's terminal and receives the Ctrl-C as well.
A cancel ends it too, after a Ctrl-C only once it had 10 s to end by itself ([Node processes](#node-processes)).

## Node processes

Each runner and each `exec` command leads a process group of its own, and the group ends with the node; an `interactive` command on the terminal is the exception, described at the end of this section.
An operating system error of a session or command, such as a runner that cannot be started or an argument list that is too long, ends the node with `node_failed`: its error names the size of the prompt or command, and the node's `on_fail` edge and the failure transition apply as for any failed node.
An operating system error while dopflow sets the node up, such as a full disk or an unwritable temp directory, ends it the same way.
The account of an agent node is free again for the next session.
An `exec` command that ran keeps its result when the end of its log cannot be written.
A node that succeeds but leaves its lane missing or unreadable, such as a command that removes its own worktree, ends with `node_failed` too.
dopflow sends it SIGTERM, then SIGKILL, when:

- the runner or command exits and leaves processes running, such as a server started with `&`, whether or not they redirect their output;
- reading a session's output raises, such as on a full disk or a line over 64 MiB, and the node ends with that error;
- dopflow cancels the node; a cancel that arrives while the process starts takes effect once it has started, and ends the group too.

The node keeps the exit code of the runner or command and the output written until then.
A process that moved into a session of its own (`setsid`) is outside the group and runs on; dopflow stops reading its output after 1 s.
An `interactive` `exec` command on the terminal is in dopflow's process group, since it needs the terminal's session, and dopflow never signals that group.
When dopflow cancels the node, it ends the command, which is the shell that runs `cmd` and every process running below it, and the run ends only after they have exited:

```mermaid
flowchart LR
    CANCEL["node cancelled"] -->|"Ctrl-C"| WAIT["command ends by itself<br/>up to 10 s"]
    CANCEL -->|"SIGTERM, closed terminal, dop stop --now"| TERM["SIGTERM"]
    WAIT -->|"still runs, or SIGTERM to dopflow"| TERM
    WAIT -->|"only background jobs left"| TERM
    WAIT -->|"exited"| ENDED["run ends"]
    TERM -->|"exited"| ENDED
    TERM -->|"still runs after 10 s"| KILL["SIGKILL"]
    KILL --> ENDED
```

- After a Ctrl-C, which the command got itself, dopflow first gives it 10 s to end, so a program that handles `SIGINT` can finish its clean-up.
  When all of the command ends in that time, dopflow sends it no signal, and the run ends then.
  A `SIGINT` sent to dopflow alone counts as a Ctrl-C.
- `dop stop --now`, SIGTERM and a closed terminal send SIGTERM at once, also during those 10 s and after an earlier Ctrl-C.
- A further Ctrl-C goes to the command as well, and may make dopflow send SIGTERM at once.
- A process that still runs 10 s after SIGTERM gets SIGKILL.

The 10 s after a Ctrl-C are for the shell of `cmd` and every process below it at the cancel.
A background job ignores the Ctrl-C, since a shell without job control starts it with `SIGINT` and `SIGQUIT` ignored and its stdin from `/dev/null` or a pipe.
dopflow decides once, at the cancel, which processes are background jobs: the ones that ignore both signals and whose stdin is no terminal, is closed or cannot be read.
`bash` leaves the terminal as stdin of the first process of a `&` pipeline, so a sibling that ignores both and writes into a pipeline pipe a job reads, and any process below such a job that still ignores both, count as jobs too.
A `bash` `&` pipeline whose first stage redirects its own output away from the pipeline pipe, or whose pipe-reading stage has already exited, keeps the full 10 s.
A non-shell that ignores both, blocks `SIGCHLD` on any thread and has a child that does not ignore both is no job: `system()` (`os.system`) ignores them and blocks `SIGCHLD` in its caller and not in the command it runs, while a shell job whose program installs its own `SIGINT` handler stays a job.
Once the shell of `cmd` has exited and only those jobs are left, dopflow sends them SIGTERM without waiting further.
A process that ignores the signals later is no background job, so a clean-up that calls `system()` or runs a shell trap that starts with `trap '' INT QUIT` keeps its 10 s.
A clean-up whose stdin is no terminal and that runs such a trap before dopflow looks counts as a background job, since the commands of the trap ignore both signals as well.
A job started with stdin from the terminal (`server < /dev/tty &`) does not count as one.
A clean-up that ignores only `SIGINT`, to guard itself against a further Ctrl-C, keeps its 10 s.
Without `/proc` dopflow cannot tell what a process ignores or reads from, so a background job below the command makes it wait the full 10 s.
A shell that dies from the Ctrl-C while its program still runs, as one does while it `wait`s for a `&` job, leaves that program without its parent, so it runs on.
A cancel that arrives while the command starts takes effect once it has started.
A process whose parent exited before the cancel is no longer below the command and runs on, as it does after the command's own exit: `sh -c 'server &'` leaves `server` running.
A closed terminal hangs up the shell as well as the program it runs, so a program that ignores the hangup loses its parent and runs on.
A process that dopflow may not signal, such as one that runs as another user, runs on too: dopflow names its pid in a warning after the grace and ends the run.

## dop close

`dop close <run-id>` marks an unfinished run closed by appending a `run_closed` event to its journal, with an optional `--reason`.
`dop run` and `dop resume` skip closed runs, and `dop run --run-id <run-id>` refuses to continue one.
Its lane, keep refs and journal stay in place.
Closing an already-closed run does nothing; closing a completed or parked run, a run in progress, or a failed run that is no wave run, exits with code 1.
A run is in progress while a process owns it ([Run ownership](#run-ownership)); a wave run is too while one of its open unit runs is owned, and nothing is closed then.

Closing a failed wave run is the one case where `dop close` takes a run that ended: a failed wave run stays open to `dop resume` until it lands or you close it ([Wave resume](#wave-resume)).

A wave run ends interrupted when a signal stops it, or when it parks on an account limit: a wave step parks on one, or a pool holds a unit run whose account resets beyond `policy.wait_for_reset_up_to_min` and no other unit run runs ([scheduler.md](scheduler.md#waves)).
A parked wave run journals no `run_completed` and applies no task transition; its held unit runs stay interrupted at their waiting node with their sessions, as any parked run does.
A wave that another process still runs counts as running, not interrupted: `dop run` and `dop resume` refuse with the owner's pid instead ([Run ownership](#run-ownership)).
Closing a wave run closes its open unit runs as well, with the reason that names the wave run, and `dop close` prints each of them.
Their tasks keep the board status their `start` transition gave them (`in_progress` by default), so the intake takes them into a later wave only once you set them back to a status it takes.

## Harness-switch mode

`--on-harness-switch` (`park`, `takeover`, `restart`) applies whenever a node's account is out of quota beyond `policy.wait_for_reset_up_to_min`: after a session that ended on an account limit, and before a resumed node's session starts because its sticky account is blocked that long.
`park` ends the run interrupted.
On a resume with `--harness <name>` naming another harness, `park` keeps the node on its own account: it waits for that account, holds one of its slots and continues its session, and the run ends interrupted only when the account is blocked beyond the wait.
`takeover` and `restart` start the node on another free account of its route, with a fresh session, and journal `switch_mode` and `takeover_from` on `node_started`; `restart` first brings the workspace of a writing node back to the state the node started on ([scheduler.md](scheduler.md#restarting-a-node)).
The run parks instead when no other account frees within the wait ([scheduler.md](scheduler.md#accounts-quotas-and-limits)).

## Wave resume

A wave run resumes from its journal, in the same run directory and on the same wave lane.
`dop run` and `dop resume` continue the interrupted wave run of the runs directory before they start a new wave.
`dop resume` also continues a failed wave run of the workflow, once you repaired its wave lane, and starts no new wave; with nothing to continue it prints that and exits 0.
`dop run` starts no new wave while a failed wave run is neither landed nor closed: it names the run and offers `dop resume` and `dop close <run-id>`.
`dop run --only` starts a new wave, so it refuses while a wave run waits to be continued.
A wave run of another workflow, interrupted or failed, is not continued: it blocks `dop run` and `dop resume` until you close it.
For a wave run of a workflow with `extends`, another workflow means another workflow file ([Resuming a workflow with `extends`](#resuming-a-workflow-with-extends)).
A unit run is continued only by its wave run: neither a scheduler nor `dop run --only` takes it up.

A resume appends a `run_started` with `resumed: true` and the wave's units to the wave journal.
The wave's steps replay from the journal as any run's do: a step that ended returns its journaled outputs and runs nothing, and an interrupted one continues with its session.
A failed wave run also runs again the node whose failure ended it, continuing its session, where any other failed node replays as failed.
A gate or review that did not pass runs again whatever its `when` says at the resume, since the journaled decision stands ([workflow.md](workflow.md#when-a-condition-is-decided)).
The rerun is the node's next [attempt](#attempt-references): after a failed `implement#1` it is `implement#2`, with its own prompt, log, output directory and snapshots, and `#1` stays in the journal as it ended.
It does not repeat the board writes and drafts the failed attempt made, and the edge rounds taken stay spent.
For `stop_on_stagnation` and `{{attempt.previous_findings}}` the attempt before it is the one before the failed attempt ([workflow.md](workflow.md#edges-and-loops)).

```mermaid
flowchart TB
    S["pool_started: units fixed"] --> E{"unit has a unit_run_ended?"}
    E -->|yes| K["skipped, result from the wave journal"]
    E -->|no| R{"its unit run's own journal"}
    R -->|"completed, failed, parked"| K2["skipped, result from that journal"]
    R -->|"closed or interrupted"| L{"other runs completed all its tasks?"}
    L -->|"no, unit run closed"| C["not landed, task gets failure"]
    R -->|"no unit run started"| L
    L -->|yes| O["left out, not_started"]
    L -->|"no, unit run open"| I["continues with its sessions"]
    L -->|"no, none started"| N["starts, the start rule applies"]
```

A pool step that had started reads its units and any operator changes (`pool_started`, `pool_unit_added`, `pool_unit_dropped`, `pool_unit_moved`) from the wave journal and never evaluates `items:` again, so the wave stays reproducible from its journal; an intake that admits more tasks now changes nothing.
A pool that had not started evaluates `items:` when the walk reaches it, as a new wave's pool does: it reads each task from the board again and applies the intake.
A pool that ended (`pool_ended`) replays its `<pool id>.landed` and `<pool id>.not_landed` and starts no unit run.
Per unit of a pool that had started:

- A unit with a `unit_run_ended` in the wave journal is skipped with that result.
- A unit run that ended without it, because the wave stopped first, is read from its own journal: `completed` lands on the wave lane, `failed` and `parked` (its task parked) do not.
- A unit run you closed with `dop close <unit run id>` counts as not landed, its unit ends with status `closed`, and the task it stopped at gets the `failure` transition, unless other runs completed all its unit had left to do ([Units that other runs completed](#units-that-other-runs-completed)).
  In a unit of several tasks, a task that another run completed gets no `failure`.
  The tasks whose pass it had landed on the wave lane (`land_per: task`) are the unit's `landed_tasks`, with the tasks of the kept lane those landings carried along, and the wave lands them.
  When every task it stopped short of had landed, no task gets `failure`.
  A unit whose task the board no longer holds ends `not_started`, and what its unit run had landed still lands with the wave.
- An interrupted unit run continues with its sessions (P6), as `dop resume` continues any interrupted run, and counts in the pool's `concurrency`; its unit starts before the units that had not started.
  It keeps the packages its journal recorded (`unit_planned`), whatever the board says now, and runs no split again; a unit run that began its passes before it had a plan runs one package per task ([workflow.md](workflow.md#packages)).
- A unit that had not started starts under the start rule, and a unit whose dependency did not land does not start.
- A unit run the pool set aside (parked without an account limit) continues after the pool's other units ([scheduler.md](scheduler.md#waves)).

### Units that other runs completed

A resume of a wave run of a workflow with `extends` leaves a unit out when other runs, started from the same file, completed all it had left to do, whether its unit run is interrupted, you closed it or it never started one, also in a pool that had not started.
Another run completes a task as under [Resuming a workflow with `extends`](#resuming-a-workflow-with-extends).
For an interrupted or closed unit run, what completed after it started counts; for a unit without one, what completed after the wave run started, and for a unit the pool took in later (`pool_unit_added`), only what completed after that.

- The unit ends `not_started`, and its `error` names each run that completed its tasks.
- Its interrupted unit run stays open: the `error` names `dop close <unit run id>`, and so does the end of every `dop resume` until you close it.
  You may close it at any time, also before the wave is resumed: the unit ends the same way, and its tasks get no `failure`.
- The tasks its unit run had landed on the wave lane (`land_per: task`) stay landed, and the wave lands them.
- The other units go on.
  A unit that depends on a task of the unit that did not land on the wave lane does not start.
- A pool with `intake: live` does not take the unit back by itself, though the board may admit its tasks; `dop wave refresh` does.

A unit of several tasks is left out only when each task was completed by another run or had already landed on the wave lane, without those its `split` left out.
With `units.by: parent`, `label` or `chain`, the tasks on the unit's kept lane, passed in an earlier unit run and neither on the base nor on this wave's lane, count among them for a unit without a unit run and for an interrupted unit run its wave can still continue: the unit runs and lands them.
For such a kept-lane task, what completed after the newest pass of it counts, also before the current unit run or wave run started.
A closed unit run lands nothing more, and neither does one whose wave run is over or has ended its unit, so kept-lane tasks do not count for them.
Else it runs as before, and the resume warns which runs completed which of its tasks.

A wave that you resume and that lands applies `landed` to the tasks of its landed units then, also to those a failed wave gave `failure`.
A wave that fails again applies `failure` as before.
A wave in which no unit landed runs no land flow, also on a resume of one that failed in it ([scheduler.md](scheduler.md#waves)).

## dop move

`dop move <task>` lifts the path rule for one waiting unit, in scheduler mode or in a running pool: the next free lane starts it once its dependencies are met, beside running units whose paths it overlaps, so its landing may conflict and run the resolve flow.
It names the running units (board `in_progress` and a live scheduler's or wave's lanes) and the path pairs the unit overlaps, and appends a `unit_moved` event with them and the task's status to `<runs-dir>/moves.jsonl`.
`--dry-run` names the overlaps and records nothing.
A running scheduler or pool picks the move up within two seconds; a moved unit takes the next free lane before units that were not moved.
A move applies once: any run of the task that starts (a scheduler's lane, a pool's unit run or `dop run --only`) appends `move_used` with its run id, which ends the move.
The move also holds only while the board shows the task in the status it was moved in; once the task is finished by hand, blocked or started elsewhere, the move no longer applies and the next scheduler or pool appends `move_used` with the reason, so reopening the task does not revive it.
`dop plan` applies moves to its start order, and `dop status` marks a waiting moved unit `(moved)`.
A task the intake skips, a task that runs already and a task the board does not list exit with code 1.

## dop reset

`dop reset <task>` starts a task's edge round counts from 1 again on its next run, for example after the task text changed.
It appends a `rounds_reset` event (with an optional `--reason`) to `<runs-dir>/resets.jsonl`.
It reads the task board of the workflow (`--workflow`, default `workflow.yaml`; `--tasks` and `--repo` as for `dop move`) and records the id as the board spells it; an id the board does not know exits with code 1.
A workflow that names `tasks.provider` and whose board is not found, for example when `dop reset` runs in a subdirectory without `--repo` or `--tasks`, exits with code 1 and records nothing.
A workflow that names no `tasks.provider` and has no board records the id as you typed it.
The next `dop run` of `<task>` consumes the reset by appending `reset_used` to `<runs-dir>/resets.jsonl`, journals `rounds_reset` in its own `events.jsonl` and starts every edge's round count from 1 instead of carrying over the earlier run's counts.
A package of several tasks holds its round counts under its lead task, and a reset of any of its tasks starts them again; the run journals `rounds_reset` for the lead and spends the resets of the other tasks too.

## dop wave

A running pool changes through [`intake: live`](workflow.md#live-intake) and through `dop wave`, which writes commands to `<runs-dir>/<wave-run-id>/wave_commands.jsonl` for the running pool to poll and apply.
The pool reads the board again for `add` and `refresh`, so a task you changed on the board during the wave counts as it is now.
Every command refuses with exit code 1 when no wave runs, before a pool starts, or after the pool has ended.

- `dop wave update --policy`, `--prompts` or both has the running wave take the [policy or the prompt files](#taking-a-changed-policy-or-prompt) as they are now.
- `dop wave add <task>` adds the unit holding `<task>` to the running pool; the intake must admit `<task>`, and `--workflow` defaults to the running wave's workflow file.
  The pool re-checks the intake and journals `pool_unit_added` (`node_id`, `unit`, `unit_tasks`, `titles`, and `source` as `add`, `refresh` or `intake`) in the wave journal.
- `dop wave refresh` loads once, now, what [`intake: live`](workflow.md#live-intake) loads by itself, also into a pool with `intake: fixed`, and journals `pool_unit_added` for each unit.
  It takes in units the pool does not hold, new tasks of landed units, and units that ended without landing (parked, not started, failed).
  An ended unit stays ended when the intake does not admit the task it stopped at, or when it depends on a task that stays ended.
  It exits with code 1 when there is nothing to take in, and when the scheduler process is older than the command.
- `dop wave drop <task>` removes a waiting unit from the running pool (matching `<task>` as a unit id or a task of the unit) and journals `pool_unit_dropped` (`node_id`, `unit`).
  The unit stays out of this pool until `dop wave add` names it.
  For a unit that already started, it refuses with exit code 1 and names the unit run.
- `dop wave move <task> --up|--down` moves a waiting unit one place earlier (`--up`) or later (`--down`) in the running pool's start order and journals `pool_unit_moved` (`node_id`, `unit`, `direction`, `order`).
  Dependencies and `conflict_rule: hard-paths` still apply; to lift the path rule for a waiting unit, use `dop move <task>`.
  Passing neither or both of `--up` and `--down`, or naming a unit that already started or ended, exits with code 1.

A command the pool cannot apply, such as one whose board read fails, is logged and tried again at the next poll, while the running units go on.
After 5 failed tries the pool rejects it, with the error as `reason` in `wave_commands.jsonl`.

`dop status` reflects added, dropped and moved units from the wave journal, and `dop resume` replays them so a resumed pool keeps the same units and start order.

## Taking a changed policy or prompt

A wave keeps the policy and the prompt files it started with, so an edit made while it runs does not reach it by itself.
`dop wave update` takes the new state into the running wave, at any step of it; sessions that run go on undisturbed, and the command prints each value or prompt file that changed and journals `wave_updated`.

- `--policy` reads the wave's policy file again.
  The router chooses by the new accounts, limits and routes from then on, and `--stop-at`, `--route` and `--prefer` of the run still hold over it.
  A unit parked on a limit comes back with `dop wave refresh`, and a session that already waits for a reset waits it out.
  `enforcement`, `notifiers` and `paths` take effect at the next `dop resume`.
- `--prompts` reads the prompt files below the workflow's directories again, for every step that starts afterwards.
  A file a module reads from its lane (`prompt_source: lane`) is read as the lane holds it at any time.

A policy that does not load, does not fit the workflow, drops an account or moves one to another harness is refused with the reason, and the wave takes nothing of that call.
The workflow file itself is not taken: `dop stop --now` and `dop resume` read it again.

## dop tail

`dop tail [run-id]` follows a run.
Without a run id it follows the one open run, a run without `run_completed` or `run_closed`.
While a scheduler runs, only that scheduler's runs count, as named in `<runs-dir>/scheduler.json`.
With two or more open runs it follows none, lists each (run id, task, current node) and exits with code 2, so you pass a run id.
With none open it takes the run that started last.
A wave run counts as one open run with its unit runs: `dop tail` follows the wave, not each unit run; when the latest run is a unit run, it takes its wave run.

It prints one line per journal event, as `dop run --log` prints it, and one line per step of each agent node's session (tool call, first line of assistant text).
The lines are interleaved as they arrive and cut to the terminal width on a terminal.
A node's session log is read through the `decode_log_line` of the harness the node ran on, the optional `LogDecoder` capability of a `RunnerAdapter`; claude has one.
For a harness without it, `dop tail` shows raw lines.
Only a node that ran on a harness has a session; an exec node's log is not followed.

It exits after `run_completed` or `run_closed`; for a run that already completed or closed, it exits at once after printing it whole.
A resumed run goes past the `run_completed` of an earlier segment (a `run_started` follows it) and ends at the last one.
A run without `run_completed` or `run_closed` is followed until Ctrl-C, so a `dop resume` of it shows.
After two minutes without a new line, stderr says the run may be interrupted.
A session started again into the same log (a failed resume) prints only its new lines.

`dop tail` on a wave run follows the wave's events and the events and session lines of its unit runs, from each unit run's start, in arrival order.
A line of a unit run starts with `[<unit>]`; the wave's own lines have no such prefix.
It exits with the wave run's last `run_completed` or `run_closed`, after the lines the unit runs wrote before.

## dop session

`dop session` reads back what each agent node of a wave or run was given and what its session did with it.
It reads the run directory and writes nothing.

| Command | Prints |
|---|---|
| `dop session list [run-id]` | one row per session start: its reference, runner, context, result and time |
| `dop session prompt <session>` | the prompt dopflow handed to the session |
| `dop session diff <session>` | what changed in the prompt since the node's previous session in the same run, such as the findings of a review |
| `dop session said <run-id or session>` | only what the agents wrote to be read, without tool calls |
| `dop session log <session>` | what the session did: assistant text, tool calls and their output |
| `dop session outline <run-id>` | every attempt of a run as one JSON [outline](#dop-session-outline) |

`<session>` is the [attempt reference](#attempt-references) `dop session list` prints, such as `20261209-1429-9fda/TASK-0033/implement#2`.
A later start of the same attempt (a resume, or the start after an account-limit wait) adds its number: `implement#2.2`.
When two flows of the run have a step of the same name, the reference names the flow too: `land/review#1`.

`dop session list` goes back over the last five waves and runs of their own (`--last <n>`), the newest first; a run id lists that run, and a wave's id the wave with its unit runs.
An `exec` node has no session and no row.
`--json` prints `{sessions: [...]}` with `ref`, `wave`, `run_id`, `task`, `node`, `attempt`, `start`, `runner`, `harness`, `account`, `effort`, `context`, `result`, `error`, `duration`, `duration_ms`, `tokens`, `cost_usd`, `cost_usd_estimated`, `started_at`, `prompt`, `prompt_path`, `log_path` and `previous` (the reference `dop session diff` compares with).

`context` says what the session knew besides its prompt:

- `fresh`: a new session, so the prompt is all dopflow gave it;
- `resumed`: the runner went on with a session the node had before, whose earlier turns the prompt does not repeat;
- `takeover` and `restart`: a new session after a [harness switch](#harness-switch-mode).

`result` is one of:

- `ok`, or `clean` and `<n> findings` for a node with a findings output;
- `failed`, with the reason in `error`;
- `limit`: the session ended on an account limit;
- `running`: the live scheduler runs it;
- `interrupted`: the session ended without a result;
- `open`: the session has no result and no scheduler runs, so it was interrupted or belongs to a `dop run --only` that still runs.

The prompt is dopflow's part alone: what the harness adds by itself, such as its system prompt, `CLAUDE.md`, skills and hooks, is not in it.
`dop session prompt` prints it as Markdown that keeps every line break and indents a line of JSON over several lines; `--raw` prints the file unchanged.
A prompt that is no longer in the run directory lists as `prompt: gone`, and printing it exits with code 1.
A prompt that cannot be examined, such as one below a folder that cannot be entered, lists as `prompt: kept`, and printing it exits with code 1 and says why.

`dop session said` prints the steps in between and the closing words of every session of a run, or of one session, under a heading with the step, its start, duration, cost, model with effort, verdict and result; below it stand what the step's `<module>.summary` output says and the command that prints the session with its tool calls.
A link to a local file shows its name alone, and a wave's id gives the wave's own steps without its units.
It follows the work without its tool calls; `--newest-first` begins with what was said last.

`dop session log` reads the log through the `read_log` of the harness the node ran on, the optional `LogReader` capability of a `RunnerAdapter`; claude and agy have one, and the log of a harness without it prints as raw lines.
Each step prints as a Markdown block of its own, and a long tool output shows its first 6 and last 12 lines unless `--full` is given.
Starts of one attempt that wrote to the same log print together.
The command prints what the log holds now; `dop tail` follows a running session.

### dop session outline

`dop session outline <run-id>` prints one JSON document for a yard-tui window with `show = "outline"`: `title`, `note`, `live` and `sections`, each with foldable `entries`.
The manifests open it on the key `L` of the Scheduler and Runs views with `follow = 2`.

```mermaid
flowchart LR
    R[run] --> S[one section per attempt]
    S --> I[Input]
    S --> L[Session]
    S --> O[Output]
    R --> U[unit runs of a wave]
```

Each attempt of a step has a section of its own, in journal order.
A step that is neither an `agent` nor an `exec` step, such as `file-tasks`, says that it runs no command and writes no log.

| Entry | Holds for an agent step | Holds for an exec step |
|---|---|---|
| Input | the prompt as sent, one after another when several starts of the attempt sent one | the command |
| Session | the log, read and shortened as `dop session log` does | the command's log, shortened the same way |
| Output | declared outputs, findings with their severity, the error, the edge taken | the same, with the exit code |

From the second attempt of an agent step on, Input holds the difference between the last prompt of the previous attempt and the first prompt of this one, and the whole prompt is a folded entry after it.
The section of a running attempt is open and every other one is folded.
A failed attempt, an exit code other than 0 and a `high` finding mark the Output entry `red`, which `n` in the window jumps to.
A failed attempt the run parks on reads as `waiting` and keeps its error, exit code and `red` mark.
Once its step runs again, that attempt reads as `failed`, and its Output entry names the park reason as `parked`.
The `file` of an entry is the prompt file or the log, which `e` opens whole.
`live` is true while a process runs the run, so yard-tui reads it again and holds what was logged since.
A prompt that was not kept, a missing log and a harness without a `read_log` are named in the entry; the harness's log shows as raw lines.
A log or prompt file that cannot be read is named in its entry, with the error and where it lies, and the rest of the outline shows.
A file that cannot be examined counts as one that cannot be read: one below a folder that cannot be entered, such as the run's `logs/` or `artifacts/`, behind a dead mount or behind a link that loops.
A wave run shows the attempts of its own steps and, in a section `unit runs`, each unit run with its status and the command that outlines it.
Prompts, logs and findings are printed without terminal escapes and control characters.
An unknown run id or an unreadable journal exits with code 1.

## dop diff

`dop diff <run_id>` shows what a run has changed: whether a running or parked unit is on the right way shows best there.
It prints Markdown: what is compared, a file list with line counts, then one `diff` block per file.

| The run | `dop diff` shows |
|---|---|
| has its lane and has not completed with a landing | the lane: commits, uncommitted and new files together, ignored files left out |
| completed and landed | its landed commit |
| has no lane of its own any more, and landed | its landed commit |
| has neither | a message, exit code 1 |

The lane is compared with the commit the run's first start cut it from, after a rebase onto a moved base with the new fork point, so the base's own commits stay out.
A later run of the same task takes the lane over; the earlier run has no lane of its own from then on.
The landed commit is the one the base stood on after the run's last landing, shown against its first parent; commits landed before it in the same run are not part of the output.

`<run_id>` names a run of the runs directory, never a path.
The command only reads, so an agent may be working in the lane: it builds the diff in a temporary index and object directory and takes no lock.
The `diff.*` figures of a run are built the same way, so neither writes an object into the repository.
`--repo` names the repository (default: the current directory), and its workspace provider reads the lane; `dir` has no diff.

The diff is outside text: control characters are removed, and each code block's fence is longer than any run of backticks in it.
A binary file is listed as `binary` without content, and a file that git cannot compare without its filter as [`filtered, not compared`](#files-a-filter-converts).
The blocks hold at most 3000 lines and 200000 characters, then a line says how many diff lines are not shown; the file list names at most 500 files.

### Programs git would start

Every step of a run can write the git config that all worktrees share and name a program in it.
`dop diff`, `dop audit`, `dop report` and the `diff.*` figures of a run therefore call git so that it starts none of the programs that config, a lane's `.gitattributes`, `.git/info/attributes` or `core.attributesFile` name:

- no filter (`filter.<name>.clean`, `.smudge`, `.process`);
- no hook, those of `hook.<name>.command` included, and no file system monitor (`core.fsmonitor`);
- no external diff and no textconv;
- no signature check, so `log.showSignature` starts no `gpg.program`;
- no fetch, so no `uploadpack`, remote helper or ssh command of a promisor remote.

This holds for a repository nested in a lane too, such as a submodule, at any depth: git runs `git status` in one the index holds, under its own config, and dopflow turns off what that config names as well.
The filters of the operator's own global config are off too.
So git cannot compare a [file a filter converts](#files-a-filter-converts) as it lies in a lane.
In a partial clone no missing object is fetched: `dop diff` and `dop audit` of a commit the repository does not hold exit 1, and a diff that needs a missing file content fails with git's message, or leaves the `diff.*` figures out.

What still starts such a program:

- every other git call of dopflow, such as those of a run that check the status, snapshot, check out, commit, rebase or merge a lane: it runs what the shared config names, with the environment of `dop`;
- a program that a step still running names after dopflow has read the config and before its git call.

Only a [sandbox](policy.md#enforcement) that keeps the steps from the shared `.git` closes both.

### Files a filter converts

A file is filtered when its `filter` attribute (`git check-attr filter`) names a filter that the git config, the global one included, gives a `clean`, `smudge` or `process` program, as for Git LFS and git-crypt.
As in git, the last value of a setting holds, so an empty one in the repository switches a global filter off.
Such a file lies in a lane in another form than the repository stores, and only its filter turns one into the other.
`dop diff` and the `diff.*` figures therefore never add it and compare what git can tell without the filter: the stored forms, and the size, mtime and inode of the file against those of its index entry.
The ctime does not count, so a change of permissions or a new hard link leaves a file untouched, and so does an edit in place that keeps the size and puts the mtime back.

| The filtered file in the lane | `diff.files`, `diff.touches_tests` | `diff.lines` | `dop diff` |
|---|---|---|---|
| has the size, mtime and inode of its index entry, which holds what the base holds | not counted | none | not shown |
| has the size, mtime and inode of its index entry, which holds a committed or staged change | counted | the lines of the stored forms | the stored forms: an LFS pointer, `binary` for git-crypt |
| is new against the base, committed or not | counted | none | listed as `filtered, not compared` |
| has another size or mode than its index entry, or is in a merge conflict | counted | none | listed as `filtered, not compared` |
| has the size of its index entry and another mtime or inode, or the entry has no stat data | counted only for a committed or staged change | none | named as `filtered, not compared` |
| is deleted, or a folder or link took its place | counted | the lines git counts | as any file |

The last but one row is a file that may or may not have changed: an edit that keeps the size, not yet added, is in no figure.
An index entry of size 0 (an empty file, an entry without stat data, or one git marked after it found a change within the second the file was written) has no size to compare once the mtime or inode differ, so it falls in that row too.
Where the mtime and inode do match and the file is not empty, its size differs from the entry's, and the file counts as changed.
A file that `git update-index --assume-unchanged` or `--skip-worktree` marks is not looked at, as by git: its index entry stands for it.
`git reset`, `git stash pop` and `git read-tree` can leave an index entry without stat data, also for an edited file, which then is in no figure.
A node taken back to its start (`--on-harness-switch restart`) leaves the index without stat data.
From then on `dop diff` can name a filtered file of the lane's HEAD as `filtered, not compared`, also an untouched one, and the figures leave out an uncommitted edit of it, one from before the restart included.
`git status` in the lane, with the filter at work, writes the stat data of the untouched files again.
The patch of a file listed as `filtered, not compared` holds its committed or staged stored forms only, never the file as it lies in the lane.
A step that writes the git config and the attributes can make any file filtered: `dop diff` then names it without its content.
A landed commit is compared in its stored forms throughout.

## dop report

`dop report [run-id …]` (default: the latest run) summarizes runs from their journals: outcome, cost, tokens, time, review rounds, loop state per node, checked criteria and commit.
Every cost comes from the journal: a session's cost is the sum of the per-attempt costs its node events recorded from the adapter's `SessionResult.cost_usd`.
A resumed attempt records only what the session added: dopflow hands the adapter the sum of the session's journaled `cost_usd` and `cost_usd_estimated`, which a runner reporting cumulative costs subtracts.
What the command of an `exec` node reported in `$DOP_EXEC_META_FILE` is runner cost ([workflow.md](workflow.md#runner-cost)).
The report adds it to the node and run totals, its estimated part to the estimated total, so each dollar counts once; an `exec` node that reported none costs zero rather than `unknown`.
The report reads no session log, so it depends on no runner's log format ([ADR-0001](../adr/0001-architecture.md) P5) and a harness reports its cost through its adapter alone.
A session whose runner reports no dollar cost (agy), or whose account sets `billing: subscription`, carries its dollar figure as `cost_usd_estimated` on its node events and never in `cost_usd` ([policy.md](policy.md#billing-and-prices)).
While an agent attempt is still running, `dop status` and `read_run` read its live tokens and token split through the harness's `SessionStatsReader` (cached by file size and modification time) and compute a live cost estimate from the journaled policy's `prices`.
Once the session ends, the journaled values — for Claude, the final tokens and dollar figure from its `result` event — replace the live reading.
The report, `dop status` and `dop run --log` show an estimate as `~$0.0400 est.` and keep the estimated total (`cost_usd_estimated`, per task `cost_usd.estimated` and `cost_usd.estimated_total`) apart from the measured total.
A session with measured and estimated parts counts each part in its own total, so its cost is their sum, shown as `$0.2000 + ~$0.1000 est.`.
In the report, a cost that is estimated as a whole shows as the estimate alone, `~$0.1000 est.`.
A session cut off before any attempt of it ended (no result, so no cost reported) shows as `unknown`, like a session whose runner reports no dollar cost and whose model has no price; one cut off in a later attempt shows the cost of its ended attempts.
A session log would not know more: the cut-off attempt wrote no result event there either.
agy reports a conversation's tokens cumulatively, so its adapter subtracts the session's journaled tokens and token split the same way, and the estimate follows from what is left.
An agy attempt holds at least what its own steps used, and one that ends without a result event holds exactly that.
Where the journaled token split misses some of the journaled tokens, the attempt's split is the sum of its steps.
A journal can hold resumed agy attempts that booked the conversation's totals again.
Each `node_started` with a harness records the adapter's contract version as `adapter_contract`, and an adapter declares as `resumed_usage_since` the contract version from which it books a resumed attempt's own figures.
The report marks every resumed attempt that ran under an older contract, or under none, as counted too high.
It lists them per task (`overcounted`: `node`, `attempts`, where a number repeats for each pass of the run that has it), counts them per run, wave sum and total (`overcounted_attempts`), and leaves the journaled tokens and costs as they are.
The mark needs the adapter installed where the report runs.
It also covers a resumed attempt that ended without a result event and so holds its own figures: the journal does not tell the two apart.
A run recorded before 2026-12-09 13:14 UTC journaled the cumulative cost of a resumed session in each attempt, so the report counts such a session's earlier attempts again.
A run's outcome is `completed`, `failed`, `parked` or `interrupted`, and the total row counts failed and parked runs apart.
A segment of a run goes from a start (the first or a resume) to its `run_completed`, or else to the last event before the next start or `run_closed`.
A run's `duration_ms` sums its segments, so the time between an interruption and a resume or `dop close` does not count.
Its `wall_clock_ms` goes from the first start to the `run_completed` of the latest segment, or else to the last event before any `run_closed`.
Each task has an outcome of its own, from its own events:

- `completed`: its pass ended ok (`pass_ended`) or the run landed it (`run_completed.landed_tasks`), whatever stopped the run afterwards.
- `parked`: a node of the task delivered `task.park`, or the unit plan left the task out; the task carries its park (`kind`, `reason`).
- `not_run`: the run failed or parked on another task before a node of this one started.
- Otherwise the run's outcome, such as `failed` for the task the run failed on.

A task carries the run's `error` when its outcome is the run's, and `criteria_checked` only when it is `completed`.
A wave run's `Wave steps` entry and the tasks its journal names that did not land have the wave run's outcome.
A run's warnings (`workflow_changed`, `policy_changed`, `resume_config_changed`, `work_discarded`, `node_skipped`, `route_fallback`, `landed_dirty`, `lane_commits_left_out`, `kept_lane_gone`) print as `warning:` lines under its head line, and `--json` holds them as `warnings`.
Each task's `attempts`, `review_rounds`, `loop_decisions` and `agents` carry `run_id` beside the attempt, and the plain-text report names `(run <run-id>)` beside each attempt and review round.
Each attempt in `duration_ms.attempts` carries `head`, `dirty`, `cmd` and `exit_code` when journaled, and the plain-text report prints `head <sha12> (clean|dirty)` and, for `exec` attempts, `exit <code>` and `cmd <command>` on the attempt's line.
Each task's `commit` carries `size`, the `commit_size` its commit node journaled (`files`, `added`, `deleted`), or `null` when the journal holds none; the plain-text report appends `· <files> files +<added> -<deleted>` to the commit line.
Each task's `records` maps every output the run's `recorded_outputs` names to the task's latest delivered value, `null` when the task never delivered it.
Each task's `experiments` maps each experiment the task runs in to its arm: the arm the policy assigned (`experiment` and `arm` of its `node_started`) and the latest value of each declared `experiment.<name>` output ([workflow.md](workflow.md#recorded-outputs-and-experiment-arms)).
The plain-text report prints `experiments:` and `records:` lines under the commit when a task has any.
Each task's `reviews` lists, per node and findings key, what became of the node's findings ([workflow.md](workflow.md#finding-ids-and-verdicts)):

- `node`, `key` and `rounds`, the number of rounds the node delivered the key in;
- `findings`, the distinct findings: findings of different rounds with the same `id` count once, a finding without `id` (a journal from before ids) on its own;
- `by_severity`, the distinct findings by their latest severity;
- `fixed` and `rejected`, the distinct findings whose latest verdict says so, and `came_back`, the fixed ones a later round delivered again;
- `unanswered`, the distinct findings no verdict answers, and `left_open`, the findings of the node's last round;
- `cost_usd`, the node's measured cost, `cost_usd_estimated`, its estimate, each `null` when it has none, and `cost_unknown`, whether a session of it has an unknown cost.

Each task's `verdicts` maps each finding id to its latest verdict, `{id, verdict, reason, node}`, with `node` the node that gave it.
The plain-text report prints the `reviews` under `findings per review node`, one line per node, such as `build/review review.findings: 5 distinct (high=1 medium=2 low=2) · fixed 3 (1 came back) · rejected 1 · unanswered 1 · left open 0 · $0.4000`.
A journal written before these fields existed reports `records` and `experiments` empty, unless it holds `experiment.<name>` outputs, and `commit.size` as `null`; its findings carry no `id`, so each counts as its own finding and none has a verdict.
A run with runner cost or remote runs prints the agent cost beside it under its head line, then one line per target with the runs, minutes and cost:

```text
agents $2.0000 · runners $0.4000 + ~$0.3000 est. · 3 remote runs · 12.5 min
  gcp-spot: 2 runs · 10.0 min · $0.4000
  rwx-reserve: 1 run · 2.5 min · ~$0.3000 est.
```

A wave run's `Wave sum` and the total row of several runs have the same lines over their runs.
The part of the runner cost that no listed run accounts for shows as `not split by target`, and a run without a cost or a duration is named on its target's line as `of unknown cost` or `of unknown duration`.
In `--json`, each task, run, `sum` and `total` carries `agent_cost_usd`, `agent_cost_usd_estimated` and `runners`: `cost_usd` (measured), `cost_usd_estimated`, `runs`, `duration_ms`, `minutes`, `runs_without_cost`, `runs_without_duration`, `untargeted` (the two costs no run accounts for) and `by_target`, which maps each target to its `backend` and the same figures as `runners` itself.
`cost_usd` and `cost_usd_estimated` of a run include the runner cost.
Remote runs an agent starts in its session are reported by no `exec` node, so the report does not show them.
Each task's `agents` lists every agent node once per range of consecutive attempts that ran with the same harness, model, effort and account, from `node_started`: `{run_id, node, attempts: [first, last], harness, model, effort, account}`.
With a feedback file ([dop feedback](#dop-feedback)), `--feedback <path>` naming it as `dop feedback` does, each task carries `feedback`, its current verdicts that name the run or no run, and the plain-text report lists them under `feedback:`.
A run's report then carries `feedback`, the aggregates over its tasks, a wave run's `sum` the aggregates over the wave and its unit runs, and the total row of several runs the aggregates over all of them; the plain-text report prints them on a `Feedback` line.
A task that ran in several of the runs counts once, with the cost of all its runs:

- `tasks`, `judged` (a current verdict names the task and one of its runs, or no run), `unjudged`, `defect_tasks` (a current verdict is `defect` or `reverted`) and `clean_tasks` (every current verdict is `ok`); a task without verdict is unjudged, never clean.
- `escaped_defect_rate`: `defect_tasks` over `judged`, `null` without a judged task.
- `human_rework_minutes`: the sum of the known `human_minutes` of the verdicts other than `ok`, `null` when none is known, beside `human_minutes_unknown`, how many are unknown.
- `rework_cost_usd` and `rework_cost_usd_estimated`: the sums of the known rework costs, each `null` when none is known, beside `rework_cost_unknown`, the verdicts with neither.
- `true_cost_per_clean_task`: the run cost of every judged task plus its rework, over `clean_tasks`, as `cost_usd` (measured) and `cost_usd_estimated` beside `cost_unknown_nodes` and `rework_cost_unknown`; each cost is `null` when no node and no rework had such a value, and the whole is `null` without a clean task.

Without the file the report holds no `feedback` at all.
A wave run's report lists the wave's own steps, journaled under the wave's run id, as an entry with `wave: true` (`Wave steps <run-id>` in plain text): its cost, time and review rounds count, but it is no task.
The task counts of a wave's `sum`, of the total row and of the feedback aggregates hold unit tasks only; a task that both the wave's journal and one of its unit runs name counts in the unit run.
The run summary comment on the board ([tasks.md](tasks.md#comments)) is built from this report.
Its `agents:` section has one line per such range, such as `- build/implement attempts 1-2 (run 20261211-1355-ed2d): claude/sonnet-medium via claude-sub` (harness/model, `-<effort>` when set, ` via <account>` when the policy routed the attempt), or reads `agents: none`.
Each step comment names the same route in its header line: `dopflow run <run-id> · implement attempt 2 · claude/sonnet-medium via claude-sub · step comment:`.
It writes nothing.

With one run id, `--json` prints that run's report as a flat object `{run_id, workflow, outcome, …, tasks}`.
Several run ids, or `--since <run-id>`, print one block per run and a total row, and `--json` prints `{runs: [<flat report>, …], total}`, also when `--since` matches one run.
`--since` takes every run that started at or after it, in the order runs are listed ([Run ids](#run-ids)).
An id whose run directory is absent names only its minute, so the suffix may be left out (`--since 20261209-1429`).
A run id given twice counts once.

A unit run that split its tasks reports `packages` (the lists of task IDs in pass order) and `left_out` (each `task`, `reason`, `kind`), and the plain-text report prints a `Packages:` line.
Each task of a package of several tasks carries `package: {lead, tasks}`.
The package's nodes, cost, attempts and review rounds belong to its lead; the other tasks of the package report the same `commit`, `outcome`, `error` and `park`, their own `last_transition`, and in `criteria_checked` the criteria their own `review.criteria` items met.
A wave run's report adds `unit_runs`, the flat report of each unit run it started, and `sum`, the totals of the wave run and its unit runs (`runs`, `tasks`, `cost_usd`, `cost_usd_estimated`, `cost_unknown_nodes`, `duration_ms`, `review_rounds`, `open_findings`, `tokens`).
The text report prints a `Wave sum` line, then each unit run's block indented under the wave run.
With several run ids or `--since`, a unit run listed with its wave run is reported under it and not again, and the total row counts the wave run and its unit runs once each.

## dop audit

`dop audit <rev>` shows the run that made a commit: that run's `dop report` block narrowed to the commit's task, then the task's journal events as `dop run --log` prints them, including every configuration change event (`workflow_changed`, `policy_changed`, `resume_config_changed`) and acceptance (`resume_changes_accepted`) of the run.
Both the report block and the journal lines show each attempt's starting `head` and uncommitted-changes flag (`clean` or `dirty`) and, for `exec` attempts, the rendered `cmd` and `exit_code`.
Under each `run_started` line that carries a task, a `meta of <task id>:` line shows that task's `meta` as JSON.
`<rev>` is a sha or any git revision (`HEAD`, a branch); `--repo` names the repo it is in.
It writes nothing, and git [starts no program](#programs-git-would-start) for it.

The audit prints what the journal holds, unredacted, in the text, the Markdown of a range and `--json` alike: each `cmd`, `error` and finding, the task `meta`, declared outputs and the paths of the workflow and policy files.
A secret that a step printed, or that stands in its command, is in the output.
Read an export before you pass it on.
A commit of a unit run also names the wave run it belongs to: the head line reads `unit run of wave run <id>`, and `--json` holds it as `wave_run` (`null` for any other run).

The task and the run come from the commit's `Dopflow:` trailer, one line `Dopflow: <task id> | <run id> | <anything>`.
`dop audit` reads the first two fields and ignores the rest; an empty first field means no task.
The first field of a commit of a package of several tasks names them all, comma-separated, lead first (`Dopflow: T-1,T-2 | <run id>`, from `{{package.ids}}` or `$DOP_TASK_IDS`).
The audit then narrows the report and the events to those tasks, and `--json` adds `tasks`, their list.
A commit found through the journals, or whose trailer names a task of a package, resolves to the whole package.
A workflow's commit module adds the trailer, for example with `git commit … --trailer "Dopflow: $task | $run"`; dopflow adds no trailer on its own.
The trailer survives the rebase that landing does, so the landed commit names its run as well.
A commit without a `Dopflow:` trailer is looked up in the journals: the oldest run with a node that moved the lane's HEAD (commit, rebase) or the base HEAD (merge) to it.

The trailer is taken as written: `dop audit` does not check that the run it names made the commit.
Whoever writes a commit message can name any run of the runs directory, and the commit is then listed with that run's task, configuration and results.
`found by trailer lookup` says only where the run id comes from.
A sha that the run journaled as `head` or `base_head` (`--json`, `events`) is one the run made or landed.
A missing one proves nothing: a rebase or squash outside the run changes the sha, and of several commits one node made only the last is journaled.

Run journals stay on the machine that ran them.
A commit whose run is not under `--runs-dir`, or that no run made, exits with code 1 and says which.
`--json` prints `{commit, run_id, task, found_by, report, events}`, with `found_by` `trailer` or `journal`.
With a feedback file ([dop feedback](#dop-feedback)), the report block shows the task's current human verdicts; `--feedback` names the file as for `dop report`.

### Revision ranges

`dop audit <a>..<b>` gives the evidence of every commit in a range, such as the change set of a baseline: `dop audit v1.1..v1.2`.
The range means what it means to `git log`: the commits `<b>` holds and `<a>` does not, merge commits included, with an omitted side read as `HEAD`.
The commits come oldest first by commit date, parents before children.
Each commit's run is found as for a single commit.

```mermaid
flowchart LR
  range["a..b"] --> commit["each commit"]
  commit --> found{"run journal found?"}
  found -- yes --> evidence["run, task, configuration, results, changes"]
  found -- no --> reason["sha, subject, reason"]
```

The default output is Markdown with one section per commit:

- the run, the wave run it belongs to, and how it was found (`trailer` or `journal`);
- the task and its `meta` as `run_started` journaled it, unchanged; a task whose text no `run_started` holds, such as a later task of a unit of several, reads `not journaled`;
- the run configuration of each start of the run that differs: workflow name, workflow and policy file with their sha256, `dopflow` version and commit;
- gate and review results: every finished `exec` attempt with its exit code and command, every `exec` attempt that parked on its exit code (`park_on_exit`, a spent `retry_on_exit`) with its reason, every attempt that failed or delivered findings or `review.criteria`, each skipped node and each loop that ran out;
- every configuration change the run journaled and every acceptance.

Commit subjects, task `meta`, findings and other outside text print as code spans on one line, without control characters.

With `--json` the output is an array with one object per commit.
A commit with a run has the keys of a single commit's audit (`commit`, `run_id`, `wave_run`, `task`, `tasks`, `found_by`, `report`, `events`) and `subject`.
A commit whose run journal is not found, or cannot be read, is listed as `{commit, subject, reason}`, and as `No run journal:` in the Markdown; it does not change the exit code.

An empty range prints that it holds no commit (`[]` with `--json`) and exits 0.
A range git cannot read, such as one with an unknown revision, exits 1 with git's reason, and `a...b` is refused.
A revision that holds `..` but names one commit, such as `HEAD^{/a..b}`, is audited as a single commit.

`dop audit` also accepts an [attempt reference](#attempt-references) in place of a git revision: `<run>/<task>/<node>#<attempt>`, or `<run>/<node>#<attempt>` for a task-less run.
Any argument that does not match that form with a valid run id and numeric attempt is resolved as a git revision.
This form prints the declared outputs that the finished node attempt delivered, read from its terminal journal event (`node_completed` or `node_failed`), including for a parked, failed or uncommitted run without a commit.
It matches the last segment of `node_id` against `<node>` and reads only `--runs-dir`, not git or the worktree the run started from, so it answers after the worktree is removed as long as the runs directory is still present.
In plain text it prints a header (`Attempt <ref> · <outcome>`, with `: <error>` when failed) followed by each declared output in full under `## <key>` (strings as they are, other values as JSON), or `(no declared outputs)` when none were delivered.
With `--json`, it prints `{ref, run_id, task, node, attempt, outcome, error, outputs}`, where `outcome` is `completed` or `failed`, `error` is `null` when completed, and `task` is `null` for a task-less run.
A run missing from `--runs-dir` or without a matching finished attempt exits with code 1.

## dop feedback

A run's journal ends with the run, but whether its work held shows later: a person finds a defect, reworks the change or reverts it.
`dop feedback` records that verdict in a feedback file, apart from the run directory, which is gitignored and pruned.

`dop feedback <run-id|task-id> --outcome <ok|defect|rework|reverted>` appends one line to the feedback file:

- A run id names that run, and `--task <id>` its task when it ran several; on a wave run `--task` names the unit run of the wave that ran the task.
- A task id names the latest run that ran it, a wave run's unit run included.
- An unknown run, a task no run ran and an unknown finding exit with code 1 and write nothing.

The feedback file is `--feedback <path>`, else `$DOP_FEEDBACK`, else `paths.feedback` of the policy ([policy.md](policy.md#paths); default `{repo}/docs/evaluations/feedback.jsonl`); a relative path counts from the current directory.
A project may keep it in another repository than its code.
The first write creates the file and its directory; nothing else does.

Each line is one JSON object:

- `v`: the format version, `1`; a line without `v` is version 1.
- `ts`: when the verdict was given, an ISO time; a hand-written line may hold a bare date.
- `run_id`, `task_id` and `wave`, the wave run the run belongs to (absent for any other run).
- `outcome`: `ok`, `defect`, `rework` or `reverted`, and `cause` (`--cause`), a free tag such as `spec`, `wiring`, `agent`, `review`, `engine` or `operator`.
- `defect` (`--defect`, required with `--outcome defect`): the defect's own short id, so a task can have several.
- `found_by` (`--found-by`): who found it first, free text such as `machine walk` or a node.
- `seen_by` (`--seen-by <finding id>` or `<run id>:<finding id>`, repeatable): the findings that had named it, each `{run_id, node, attempt, finding, severity, file, line, left_open}`, looked up in the run's journal; `left_open` is whether the node's last round still held the finding.
- `should_have_seen` (`--should-have-seen`): the node that should have caught it, absent while not judged.
- `human_minutes` (`--human-minutes`), `rework_cost_usd` (`--rework-cost`, measured), `rework_cost_usd_estimated` (`--rework-cost-estimated`) and `rework_tokens` (`--rework-tokens`).
- `session`: what `--from-session` read, `{path, harness, duration_ms, tokens, cost_usd}`.
- `fix_commits` (`--fix-commit`, repeatable), `follow_up_task` (`--follow-up-task`) and `note` (`--note`).
- `actor`: the person, from git config, only when the run journaled an actor ([Actor](#actor)).

A value not given is left out of the line and reads as `null`, never as `0`, and a measured cost stays apart from an estimated one.
A reader keeps fields it does not know, so a hand-written line may carry more.
`seen_by.finding` is the finding's id in its run ([workflow.md](workflow.md#finding-ids-and-verdicts)); a line written before finding ids names the finding by `file` and `line` alone.
The file is append-only: a later line for the same `task_id` and `defect` (an `ok` line has none) is the current one, and the reports read only current lines.
A line that is no JSON object or holds a field of the wrong type is named on stderr and left out.

`--from-session <log>` reads the session log of the rework once, through the harness that wrote it (`--harness`, else the first installed harness that reads it), and fills `session`, and `rework_tokens` and `rework_cost_usd` unless given.
The harness reads the log through its optional `SessionStatsReader` ([api.md](api.md)), so no report parses a runner's log ([ADR-0001](../adr/0001-architecture.md) P1).
`claude` reads a `claude -p` stream-json log, whose result events carry the measured cost, and an interactive Claude Code transcript, which reports tokens and timestamps but no cost: from it `rework_cost_usd` stays absent.
A log no harness reads exits with code 1.

## dop compare

`dop compare [<experiment>]` sets the arms of each experiment side by side across runs, or of the one experiment named, and names where runs lose time and money.
It is plain code over the journals, the policy and the feedback file, costs no LLM call and writes nothing.

The arms are the ones `dop report --json` lists under each task's `experiments`: the arms policy.yaml assigns and the ones a workflow picks itself through an `experiment.<name>` output ([workflow.md](workflow.md#recorded-outputs-and-experiment-arms)).
One sample is one task, counted in the arm of the run that committed it, summing only the runs of that task that carried that arm.
The committing run is chosen generically from the journal and report without workflow-specific node names: a run that landed the task (`base_head` on a completed node, `pass_ended` with `landed`, or `commit.landed_sha`) outranks a run that committed on its lane (`head` on a completed node not cleared by a later `work_discarded`, or `commit.sha`), which outranks a run that completed without a VCS commit (`pass_ended` or `outcome` `completed`).
Among runs of the same tier, the latest wins; a task with no committing run takes the arm of its latest run that carried one.
The task's outcome is that of its latest included run.
A unit run listed with its wave run counts once, and a wave run's own steps are no sample.
An experiment known to neither the policy nor the runs exits with code 1.

The runs are those under `--runs-dir`, the ones that started after `--after <run-id>`, and of these the last `--last <n>`.
A run's start is the time its id names, and among runs whose ids name the same minute the time of their first journal event.
`--after` therefore takes a run whose journal, with that first event, is under one of the `--runs-dir` directories.
For any other id `dop compare` exits with code 2 and names the id and the directories it looked in, as it does for an argument that is no run id.
The `--after` and `--until` bounds of the [`evaluate-wave` collector](https://github.com/dop-hq/flow/blob/main/.claude/skills/evaluate-wave/SKILL.md) follow the same rule in its runs directory: `--after` excludes its run, `--until` includes it, and the runs are listed oldest first.
`--runs-dir` can be given more than once, and a run found in two directories counts once, from the first that holds it, so the saved runs of earlier waves sit beside the current ones without unpacking them into one folder.
`--policy` names the policy.yaml as for `dop run`; `--feedback` names the feedback file as for `dop report`.

Per experiment, `--json` prints `source` (`policy` or `workflow`), `min_samples_per_arm` from the policy (`null` for an experiment only a workflow picks), `ready_to_decide`, `left_out` and `arms`.
`ready_to_decide` is true when `min_samples_per_arm` is known and every arm has that many samples.
`left_out` names the runs left out of the task samples for this experiment: `total`, `by_reason` (`other_arm` for a run in a different arm, `no_arm` for a run of the same task that carried no arm for the experiment), and `runs` (each `{run_id, task, arm, chosen_arm, reason}`).
The plain-text output prints a `left out:` line under the experiment's arms when `total` is non-zero.
Each arm holds:

- `samples`, `tasks` and `outcomes`, the count of each outcome.
- `cost_usd`: `measured`, `estimated` and `unknown`, the count of nodes whose cost no source gave; an unknown cost adds to neither sum, and a sum no node had a value for is `null`, never `0`.
- `tokens` (`total`, `cached`, `cache_share`), `duration_ms` (`median` and `total` of the samples) and `review_rounds` (`mean` and `max` per sample).
- `per`, with `--per <recorded output>`: the arm's cost divided by the sum of the output's latest values over the tasks that recorded one, a list or mapping counting by its length; the tasks without a value are left out of both, and a cost with nothing to divide by is `null`.
- `findings`: `fixed` and `rejected`, the findings of the review nodes by the latest verdict the fixing node gave.
- `feedback`, with a feedback file: `judged`, `defect_tasks`, the `outcomes` and `causes` of the current verdicts, and `escaped_defect_rate` over the judged samples (`null` without one).

`overcounted_attempts`, on the comparison, on each arm and on each wave point, counts the resumed attempts `dop report` marks as counted too high ([dop report](#dop-report)); the token and cost figures that hold them are too high by the sessions' earlier attempts.
The plain-text output marks the head line and each such arm, and `--html` adds a note and a table row.
`hotspots` holds the nodes with the most attempts beyond the first (`retries`), the most failed attempts (`failures`) and the most quota waits (`quota_waits`), and the most frequent `causes` of the current verdicts other than `ok`.
The plain-text output prints one line per arm and the hotspots below.

### `dop compare --html <file>`

`--html <file>` writes the comparison and the trends over waves as one self-contained page instead of printing them: its style and charts are inline, it loads nothing and runs no script, so it reads offline.
The page shows each experiment with its arms side by side (samples, outcomes, measured and estimated cost apart, cost per `--per` record, time, review rounds, findings fixed and rejected and, with a feedback file, later defects), then one chart per measure with one point per wave run, ordered by start.
A series is `all` and, for an experiment with two or more arms, one line per arm (`<experiment>:<arm>`).

Every charted value is normalised: cost and time per task, cost per size (with `--per`), the share of attempts that failed a gate, review rounds per task, the share of judged tasks with a defect, and rework cost and human minutes per judged task (the last three with a feedback file).
Each chart has its own axis: it starts at 0 and ends at the first round value above the highest one drawn, for a share as well, so compare charts by their ticks and not by their height.
A value no source gave is a gap, never `0`: a dash in a table and a break in a line.
A wave whose judged tasks are all `ok` has no rework, `0`; a `defect` verdict with no recorded minutes or rework leaves that wave's point a gap.

Marks on the wave axis come from the expectation files of `--repo` (default the current directory; the directory is `paths.expectations` of the `--policy` file), as `dop expectations` reads them: at the first wave whose base commit holds the expectation's start commit, at the first one that holds the commit that last changed a status other than `open`, and at every wave named by a `Verdict <run-id>:` line.
An expectation no wave holds yet is listed under the charts.

## dop expectations

An expectation states what one change to a workflow, its prompts or the tools its gates run should improve and how to tell, so the evaluation after a wave judges the change against its own promise.
It is one markdown file per change in the directory `paths.expectations` sets ([policy.md](policy.md#paths); default `{checkout}/.dopflow/expectations/`), committed in the same commit as the change.
`{checkout}` is the root of the checkout `dop` runs in, so each worktree reads its own branch's files.
The file's start and last-change commits are read with git from the checkout the file lies in and never written by hand.

```markdown
---
id: shorter-review-prompt
touches:
  - prompts/review.md
  - dopflow-dev#build/review
expects:
  - metric: cost_total_usd
    direction: down
    baseline: 12.59
questions:
  - Did the review still find the defects the longer prompt found?
review_after: 3
status: open
---
The review prompt drops the restated task text, so a review costs fewer tokens.

Verdict 20261219-1004-3f2a: cost_total_usd 11.9 (m), the review found as much as before (c)
```

The frontmatter holds:

- `id`: the file's name without `.md`.
- `touches`: what the change moves, as path globs of the repository (`*` stays in one directory, `**` crosses them, a trailing `/` covers everything below) and `<workflow name>#<node id>` for a workflow node such as `dopflow-dev#build/review`.
- `expects`: one entry per measure, each with a `metric`, the `direction`, and optionally the `bound` and the `baseline` it starts from.
  `up` and `down` mark a target: the change should move the metric that way, to the `bound` if one is given.
  `hold` marks a guard rail: the change is not meant to move the metric, and the metric must stay at or below the `bound`, which `hold` requires.
  `per` names a second metric to divide by, and `arm: <experiment>=<arm>` counts only the tasks of one experiment arm (journal metrics only).
  A `metric` is a name, never a command line, from one of three sources:
  - **journal**, read from the wave run and its unit runs: `node.<node>.<figure>` sums `hours`, `attempts`, `failed`, `red` (rounds that delivered a finding), `findings`, `findings.<severity>` or `cost_usd` over the nodes whose id matches the glob `<node>` (`unit/review`, `unit/*-gate*`); `tasks.count` counts the unit tasks, a task the wave ran again once, and `tasks.hours` and `tasks.cost_usd` sum over all their runs; `record.<output>` sums an output declared with `record: true` (a list by its length), the last value of each task.
  - **collector**: a scalar of the evaluation collector's `summary` (`cost_total_usd`, `tokens_cache_share`, `findings_left_open_at_end`, `lane_bound_hits.push_commands` and the like).
  - **plugin**: a name a plugin registers under the `dopflow.metrics` entry-point group, a callable `(repo, wave)` that returns a number, or None or raises when the wave's records cannot give it. `wave` carries `run_id`, `run_dir`, `runs_dir`, `base_commit`, `previous_base_commit`, `started_at` and `ended_at`.
- `questions`: what only reading can answer, for the evaluation to answer with (m) and (c) tags (default none).
- `review_after`: the number of evaluated waves after which the change is judged.
- `status`: `open` (default), `kept`, `reverted`, `adjusted` or `rejected`.
  `rejected` records a proposal that was not built and needs a `reason`; no other status takes one.

The text below the frontmatter is the hypothesis in prose.
The evaluation appends one `Verdict <wave run id>: <text>` line per evaluated wave; `dop expectations` counts them against `review_after`.
When several changes of one wave move the same metric, the verdict says they cannot be told apart unless an A/B run separates them.

`dop validate` also checks the expectation files of `--repo` (default `.`): a file that does not start with a frontmatter block, has an unknown or missing field, or names a metric that does not exist exits with code 1 and names the file and the field (`exp-001.md: expects[0].metric: unknown metric 'vibes'`).

`dop expectations [<run-id>]` resolves a wave run, by default the latest, to what it has to answer for.
The range runs from the previous wave run's base commit to this run's base commit; the first wave has no previous run and no range to compare.
It prints:

- `added`: the expectations whose start commit lies in the range.
- `open`: every expectation with `status: open` that started by this wave's base commit, so one is listed in each wave until it is judged.
  A file git does not know yet is listed apart under `uncommitted`, and one added after the base commit belongs to a later wave.
- `changed_nodes`: the nodes whose fingerprint differs from the previous wave's, as `{node, change}` with `change` `changed`, `added` or `removed`; the fingerprints are those of the wave's own steps and of its unit runs.
- `changed_paths`: the files that differ between the two base commits, without the expectations directory.
- `unannounced`: the changed nodes and paths that no listed expectation touches.
  It never fails the command.
- `invalid`: the expectation files that do not validate, by file and field.

Each listed expectation carries `id`, `file`, `status`, `start_commit`, `touches`, `expects`, `questions`, `review_after`, `verdicts` (the wave runs with a verdict line), `due` (the verdicts reach `review_after`) and `reason`.
Each `expects` entry carries its measurement for the wave:

- `value`: the number, or `null` when no source can give it, never 0.
- `source`: `journal`, `collector` or `plugin` (`journal/plugin` when `per` reads another source).
- `reason`: why the value is `null`.
- `reached`: whether the value is on the right side of the `bound` (`up` at or above it, `down` and `hold` at or below it); `null` without a bound or a value.
- `trend`: `better`, `same` or `worse` against the `baseline` in the expected direction, `same` within 1 % of it; `null` for `hold`, without a baseline or without a value.

`--summary <file>` hands over the evaluation collector's JSON, the source of the collector's metric names; without it they read `null`.
`--json` prints the whole result for a skill to read; `--runs-dir` (else `paths.runs` of the policy in effect, `--policy`) and `--repo` are as for the other commands that read run journals.
Answering the questions and proposing keep, revert or adjust is the evaluation skill's work: dopflow measures and leaves the judgement to it.

## dop skill-audit

`dop skill-audit` sums the audit rows that skills keep, per skill and category, since the last check.
It is not `dop audit <rev>`, which reads the run that made a commit.

A skill run leaves one audit CSV in the audit directory (`paths.audit`) with the columns `date,skill,skill_version,model,category,task,ktokens,minutes,fixed_in`.
An empty cost cell reads as 0, a field holds no comma, and `skill_version` and `model` are carried along.
A check file in `paths.audit_checks` names every CSV it has read in its `Read:` line, and the next check skips those files.
Rows of earlier checks with an empty `fixed_in` stay as open clusters when their skill and category hold three or more such rows, counting the new rows.
`audit:` of the policy renames skills and exempts categories from the clusters ([policy.md](policy.md#audit)).

- `--record <label>` writes `<date>-<label>.md` in `paths.audit_checks` with the numbers and a `## Answers` heading for the skill's judgement; an existing file is an error.
- `--metric NAME=ARG` prints a figure a plugin registers under the `dopflow.metrics` entry-point group, called as `(repo, arg) -> number` with the text after `=`; an unregistered name is an error. `dop expectations` calls a figure with the wave instead ([dop expectations](#dop-expectations)).
- `--json` prints `{files, rows, ktokens, minutes, sums, clusters, metrics, check_file}`.
- `--policy` and `--repo` are as for the other commands.

Without `--record` the command writes nothing.
Judging the numbers is the skill's work.

## dop findings

`dop findings` collects residual review findings from run journals into one JSONL file and lets you list, view and triage them without touching running lanes.

The findings file is the explicit path (`-o`/`--output` on `collect`, `-f`/`--file` on `mark`, or the positional path argument on `list` and `view`), else `$DOP_FINDINGS`, else `paths.findings` of the policy ([policy.md](policy.md#paths); default `{repo}/.dopflow/findings.jsonl`).
Nothing creates the file until `dop findings collect` writes it.

### `dop findings collect`

`dop findings collect [run-ids...]` scans run journals under `--runs-dir` (default `paths.runs` of the policy) and merges residual findings into the triage JSONL file atomically (same-directory temp file, `fsync`, rename).
Passing no run IDs scans every run under `--runs-dir`, so interrupted runs whose `events.jsonl` lines are already flushed are picked up automatically.
A wave run ID expands to include the unit runs it started.

- `--since <run-id|timestamp>`: scan only runs started at or after that run ID or ISO-8601 timestamp (cannot be combined with explicit run IDs).
- `--severity <list>`: comma-separated severities to collect, or `all` (default `low`).
- `--node <name>`: filter to specific review node names (repeatable; matches either the full node ID or its last segment).
- `--dry-run`: print what would be added, merged or updated without writing.
- `--json`: print `{added, merged, updated, existing, total, runs_scanned, output, dry_run, warnings}`; `updated` counts the records already in the file whose `verdict` or `resolved` changed.

Residual detection follows the journal semantics:

- Review nodes with an `on_findings` loop supply their residual set through `loop_ended.open_findings`, cleared whenever the node starts again on resume.
- A `loop_ended` of an attempt older than the last finished attempt of its node changes no open findings, here, in `dop report` and in the run's residual findings note.
  The exception is one whose attempt's own `on_findings` edge was taken before it: a resume under an edited workflow ended the loop at that attempt, so it counts, and so do the ends of the node's later attempts journaled after it.
- Non-loop review nodes and aborted runs that never reached `loop_ended` fall back to the node's latest `*.findings` output across completed and failed attempts, excluding findings answered with `verdict: "fixed"` in a later `*.verdicts` output.
- Deduplication hashes the normalized `(file, line, body)` into `dedup_key` (`sha256:...`) and derives a stable short `id` (`f_...`).
  Re-occurrences record their `(run_id, found_at)` sighting and update `last_seen` (`run_id`, `found_at`, `count`) without altering existing `triage` fields.
- Each record preserves `actionable`, attaches any matching fixing-agent `verdict` (with its `node` and `log_path` from `node_started`), and starts with `triage.status` set to `new`.

A run you collect from may still be in progress, so every collect brings the records its runs saw up to date, from all runs that saw them:

- `verdict` is the one of the latest of those runs that answers the finding, also when it arrives after the first collect; the same answer given again keeps its first `node` and `log_path`.
- `resolved` is true when none of those runs leaves the finding open, such as after a fix and a clean review, and false again when one delivers it anew.
  A run whose journal cannot be read does not resolve a finding.
- `triage` is never changed.
  A `resolved` record that nobody triaged is not offered as new: its status shows as `resolved`, and only `--filter all` lists it.
  A record you triaged keeps its status and filters.

The file is written only when a record is added or changes, or does not exist yet.

`collect` can run while you triage with `mark` or `view`:

- Writers of one findings file take turns through a lock on its directory, so no lock file appears beside it.
- `collect` holds the lock only to read the file again and replace it, not while it scans journals.
- `triage` comes from the file as it is at that moment, so an update saved during the scan stays.
- When another `collect` changes the file during the scan, `collect` scans again, so an older scan does not replace a newer result.

### `dop findings list`, `mark` and `view`

- The tables of `dop findings list` and `view --dump` print the text of a finding as written: square brackets and emoji codes such as `:100:` stay.
- `dop findings list [path]` prints matching findings as a table or JSON (`--json`), with `--filter` (`open`, `all`, `new`, `skipped`, `task`, `rejected`; default `open`, which shows `new` and `skipped` without the `resolved` records nobody triaged), `--search`, `--severity`, `--node` and `--limit`.
- `dop findings mark <id> --status <new|skipped|task|rejected>` updates one finding's triage state atomically (reading the file again under the same lock `collect` writes under, so concurrent `collect` writes are kept); `--status task` requires `--task <id>`, and `--reason` records an optional note.
- `dop findings view [path]` opens an interactive curses table viewer with `--filter`, `--search`, `--dump` (static table) and `--limit`.
  When `--dump` is set, stdin or stdout is not a TTY, or curses is unavailable, it prints a static table and exits.
  Inside the viewer, `j`/`k` and arrows move, `h`/`l` scroll horizontally, `Enter` opens the detail view, `/` searches, `f` cycles filters, `s`/`t`/`r`/`n` save triage updates atomically (also in the detail view), `R` reloads from disk, `?` opens the keybinding help and `q` quits.

