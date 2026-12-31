# Tasks

The `tasks`, `intake` and `units` keys of `workflow.yaml` decide where tasks come from, which ones dopflow picks up, when they may start, and what a run writes back to the board.
Rules in `dopflow.rules` decide a task's canonical status, its intake and its unit behind an internal `Rules` interface that extends the public `StatusRule` protocol (`canonical_status` alone).

`dop plan <workflow.yaml>` shows all of it for the current board: the selected task, why each other task is skipped or waits, and what the provider can do.

## Board providers

`tasks.provider` names the task provider: `yaml` (the default, installed with `dopflow` via `dopflow-yaml`) or `backlog-md` (installed through `dopflow[backlog-md]` or `dopflow[all]`).
A workflow whose task provider is not installed stops `dop run` before its first node and names the extra to install.
`dop plan` and `dop run` take `--tasks <path>` to name the tasks file or board, over the settings below.
`yaml` reads the file `--tasks` names, else a `tasks.yaml` next to the workflow file, else in the repo root.
A `--tasks` path that does not exist stops the command, as it does with `backlog-md`.
A yaml task lists its acceptance criteria under `criteria:` and its definition-of-done items under `dod:`, each entry a string (numbered by position) or a mapping `{number, text, checked, verifier}`; a missing `number` or `verifier` is filled in as for a string.
A task without `dod:` reads `meta.definition_of_done` as its definition of done.
A write to a yaml board changes the fields it sets and keeps every other key and value, unknown ones and non-ASCII text included.
It writes the whole document anew, so comments, blank lines and the file's own quoting, indentation and anchor names are lost: keep what has to last in a key, not in a comment.
A symlinked `tasks.yaml` stays a link, and the write goes to its target, which keeps its permissions.
Each write reads, changes and replaces the file under a `flock` on the file's directory, through a temporary file of its own, so `dop` processes writing at once lose no change.
The lock holds between `dopflow` processes only: an editor that saves during a run can still overwrite a write, or be overwritten.
`backlog-md` reads the Backlog.md board at `tasks.options.board`, else the repo root; a relative `tasks.options.board` resolves against the workflow file that states it, and the value may name environment variables ([workflow.md](workflow.md#extending-a-workflow)).
Its task files and IDs carry the board's `task_prefix` (default `task`), so `FLOW-7`, `flow-7` and `7` name the same task on a board with the prefix `flow`.
The prefix comes from `backlog.config.yml` in the Backlog.md root, else from `config.yml` in the board folder; a config that cannot be read is an error.

## Provider options

`tasks.options` holds the options of the provider `tasks.provider` names, and the provider validates them with a model of its own.
`dop validate` fails on an unknown or invalid option and names its path, such as `tasks.options.status_map.finished`.
A provider option written directly under `tasks` fails naming `tasks.options.<key>`, and so does any other unknown key under `tasks`.
`yaml` takes no options.
`backlog-md` takes:

- `board`: the Backlog.md root;
- `status_map`: canonical status to board status ([Status map](#status-map));
- `check_criteria`: whether it checks met criteria on the board, default true ([Criteria](#criteria));
- `commit`: whether a run commits the task files it wrote: `false` (default), `true` or `wave` ([Committing the board](#committing-the-board)).

```yaml
tasks:
  provider: backlog-md
  options:
    board: .
    status_map: {blocked: Blocked}
  blocked_label: blocked
```

`tasks.provider`, `tasks.blocked_label`, `tasks.conflict_rule`, `tasks.comments` and `tasks.transitions` are the engine's own settings and hold for every provider.

A provider declares capabilities:

- `can_check_criteria`: it can check acceptance criteria and definition-of-done items on the board (backlog-md can).
- `can_comment`: it can post board comments (backlog-md can; yaml cannot).

backlog-md reads a task's tier from a `tier:<tier>` label, else from a `Tier: <tier>` line in the implementation plan.
It reads a task's `paths` from the implementation plan.
It posts a comment with the author `dopflow`, through `backlog task edit --author`, or `--comment-author` where the CLI refuses `--author` as an unknown option (Backlog.md before 2.1).
It passes a task's references (the front matter list `references`, written with `backlog task create --ref`) through as `Task.meta['references']`, an empty list without any.
dopflow reads no key of `meta`: `run_started` journals it whole, and `dop audit` shows it ([runs.md](runs.md#the-journal)).
Both `yaml` and `backlog-md` store `runs` (the run IDs that ran the task, oldest first) on the task file through `TaskProvider.record_run`, so a new run reads only the latest earlier run's journal.

## Committing the board

With `tasks.options.commit: true` or `tasks.options.commit: wave`, backlog-md commits the board when a run ends, however it ends: ok, failed, parked or stopped.
The commit holds the files of the tasks written since the last commit and nothing else that is changed or staged in the board's repository.
Its subject names the tasks with their status (`Update board: TASK-12 in_review`), its body the run.
With `commit: true`, each unit run of a wave commits when it ends, and the wave run commits its own writes after that; the file of a unit that still runs may enter the commit of one that ended.
With `commit: wave`, a unit run of a wave makes no board commit and leaves its writes to the wave run, which commits every task file the wave and its units wrote once when the wave run ends.
A run outside a wave commits when it ends under both `commit: true` and `commit: wave`.
The commit goes to the branch the board's checkout stands on, runs that repository's git hooks, and is never pushed.
A commit that fails logs a warning, leaves the run's outcome alone, and its tasks enter the next commit of that `dop` process.

Set `auto_commit: false` in the board's `config.yml`, else Backlog.md commits every single write itself.
A board in the repository the run lands in gets its commit on the base branch; a board in a repository of its own keeps the two histories apart.

## Status map

Each task has a canonical status: `todo`, `ready`, `in_progress`, `in_review`, `done` or `blocked`.
backlog-md's `tasks.options.status_map` maps canonical statuses to board statuses, over its defaults.
backlog-md's defaults are `todo: To Do`, `ready: Ready`, `in_progress: In Progress`, `in_review: In Review` and `done: Done`.
An entry takes one board status or a list.
backlog-md reads every listed status as that canonical status and writes the first one.
An entry the workflow sets wins over a default entry that names the same board status (case-insensitively).
Two entries the workflow sets that name the same board status fail `dop validate`, with both entries named.

```yaml
tasks:
  options:
    status_map:
      done: [Done, In Review]
```

With this entry `In Review` reads as `done`, so a task starts once its dependencies are `Done` or `In Review`.
Writing `in_review` still sets `In Review`, because the default `in_review` entry gives up the status it reads.

backlog-md reads To Do and any board status `status_map` does not name as `todo`.
A task reads `blocked` when its status maps to `blocked`, or when it carries `tasks.blocked_label` and is not `done`.
`blocked` has no default mapping.
Writing `blocked` sets the mapped status, else adds the label, else fails naming both settings.

Backlog.md refuses its final status on a task with an unchecked acceptance criterion, and as of 2.1 also with an unchecked definition-of-done item.
A transition to `done` is the workflow's decision, so backlog-md then repeats the edit with `--force`.
The task moves and the unmet items stay unchecked.
A refusal of the final status on a write of any other canonical status fails with the message of the CLI.

## Intake

`intake: {status: [ready], labels: [], exclude_labels: []}` (the default) decides which tasks dopflow picks up: a task whose canonical status is in `status`, which carries every label in `labels`, and which carries no label in `exclude_labels`.
`dop plan` selects the first admitted task and lists why each other one is skipped.
A fresh `dop run --only` of a task the intake refuses stops before acquiring a lane; a resumed run is not checked.

### Narrowing the intake with `--intake`

`dop plan` and `dop run` take `--intake <field>=<value>` and `--intake <field>!=<value>`, which narrow the workflow's `intake:` for that command.

```bash
dop plan --intake milestone=m-0 --intake label!=host
dop run --intake milestone=m-0,label!=host
```

A task is taken up only when the workflow's `intake:` admits it and it meets every clause, so a filter never admits more: `--intake status=todo` takes nothing where `intake.status` is `[ready]`.

```mermaid
flowchart LR
    B[board tasks] --> W{"intake: admits?"}
    W -->|no| S[skipped]
    W -->|yes| F{"meets every --intake clause?"}
    F -->|no| S
    F -->|yes| C[candidate]
    C --> U[units, start rules]
```

- `status`, `kind`, `tier`, `parent`: the task's canonical status, kind, tier and parent task ID.
- `label`, `labels`: the task's labels.
- any other key: the entry of that name in the task's metadata, as the provider fills it, such as `milestone` or `priority` of `backlog-md`.
- `=` on a single value is equality, on a list it is membership; `!=` is the negation of both.
- Matching is exact and case-sensitive; a number or boolean in the metadata reads as `1`, `true` or `false`.
- A task without the field, or with an empty one, never meets `=` and always meets `!=`.

`--intake` repeats, and a comma separates clauses, so a value cannot hold a comma in either form.
The first `=` or `!=` of a clause splits it, so a value may hold `=`.
Blanks around a key and a value are dropped.
A clause without an operator, with an empty key or with an empty value stops the command before any node runs.
`--intake` and `--only` exclude each other.
A key that is no task field and that no task on the board carries is no error, as provider fields differ from task to task; `dop plan` and `dop run` warn and name it.

The filter decides which tasks are candidates and nothing else: dependencies, paths and units work as without it.
It holds wherever the run asks the intake, so a wave's pools, also one over a declared output such as filed fix tasks, take only tasks that meet it, as do `dop wave add` and `dop wave refresh`.
`dop plan` names the first unmet clause of a skipped task.
An interrupted run that `dop run` continues goes on whatever the filter says.
The filters a run started with are journaled and kept when it is continued ([runs.md](runs.md#intake-filters)).

## Start rules

An admitted task starts only when its start rules pass:

- every task in its `dependencies` is `done`;
- with `tasks.conflict_rule: hard-paths` (the default), its `paths` overlap no running task's paths.

When a dependency ID is absent from the active board list, dopflow looks it up through `TaskProvider.get_task` (`backlog-md` falls back to `.backlog/completed/` and `.backlog/archive/tasks/` while keeping `list_tasks` on `.backlog/tasks/`):

- if found with status `done`, it counts as met and dopflow logs an `INFO` message (naming archived tasks);
- if found with any other status, it blocks the task as usual;
- if `get_task` raises any error but `KeyError`, such as for a task file of the board that does not parse, the task waits and the reason names the error;
- if `get_task` raises `KeyError`, such as for a draft, a mistyped or a deleted ID, the task waits with the reason `dependency <ID> not found on the board`, until the dependency is on the board and `done` or is removed from the task.

Two paths overlap when they are equal, one is a directory prefix of the other, or a glob matches the other.
A task without paths never waits for paths, and conflicts beyond declared paths go to the merge and rebase.
`conflict_rule: none` ignores paths.
Any other value fails `dop validate`, and so does `conflict_rule` on a step.

`dop plan` simulates the scheduler's start order with the effective lane count ([scheduler.md](scheduler.md)).
Its output says at its head that it is a preview and that the command runs nothing.
In the simulation:

- it treats the board's `in_progress` tasks as running;
- it picks admitted tasks as the scheduler does until the lanes are full, counting each picked task as running;
- it lists the tasks that would start first;
- it lists each other admitted task with what it would wait on: a dependency, a path overlapping a named task's path, or a slot (`waits: no free slot`);
- a path clash names a task that would start first as `task <ID>, which would start first`, and any other holder as `in-progress task <ID>`;
- it selects the first task that would start.

## Units

A unit is the set of tasks one lane works on.
`units: {by: task}` (the default) makes each task its own unit.
`by: parent` groups tasks by parent task.
`by: label` with `label_prefix: unit:` groups them by the first label starting with that prefix; `by: label` without `label_prefix` fails validation.
A task without a parent or such a label is its own unit.
The scheduler runs only `by: task` ([scheduler.md](scheduler.md)); `dop run` and `dop validate` name the setting it refuses.
A wave runs every `by`.

### Units in a wave

A wave ([scheduler.md](scheduler.md#waves)) runs a unit of several tasks as one unit run on one unit lane.
The unit run walks the pool's flow once per pass, in dependency order, and lands the unit on the wave lane once after its last pass, or after each pass with the pool's `land_per: task` ([workflow.md](workflow.md#units-of-several-tasks)).
A pass runs one package: one task, or the tasks the pool's `split` module joined ([workflow.md](workflow.md#packages)).

```mermaid
flowchart LR
    CUT["cut the unit lane from the wave lane"] --> SPLIT{{"split (optional): tasks into packages"}}
    SPLIT --> P1["pool flow for package 1: T1 + T2"]
    P1 --> P2["pool flow for package 2: T3"]
    P2 -->|"land once"| WL[("wave lane")]
    P1 -.->|"fails or parks"| STOP["unit stops: package 2 does not start, nothing lands, the lane stays"]
```

- `wave.units` lists the units' IDs: the parent or label for a unit of several tasks, the task's own ID otherwise.
  The wave journal's `run_started` and the pool's `pool_started` record the tasks of each such unit (`wave_unit_tasks`, `unit_tasks`), and the unit run's `run_started` records its `unit_tasks`.
  A unit run that split its tasks journals the packages as `unit_planned`, and `dop report`, `dop status` and `dop plan` show them ([runs.md](runs.md#the-journal)).
- The tasks of a unit are those the intake admits when the wave starts, ordered so that a task follows the tasks of its unit it depends on.
  `dop run --only <task-id>` runs the unit that holds that task, with its other admitted tasks.
- A pass that fails, exhausts a loop or parks stops its unit.
  Every task of its package gets the `failure`, `exhausted` or `parked` transition, the unit's later packages keep their board status and do not start, the unit does not land, and the lane stays.
  A task the split leaves out gets `parked` before the first pass, and the other packages run without it ([Parking a task](#parking-a-task)).
- The tasks of earlier passes keep `success`, and with `land_per: task` the ones that landed on the wave lane get `landed` when the wave lands.
- A later wave admits the unit's remaining tasks again and runs them in a unit run on the same lane (`lane-<unit id>`), which holds the change of the passes that ended before and no commits of other work ([scheduler.md](scheduler.md#kept-unit-lanes)).
  The unit run splits those tasks anew, on the lane tip.
  A dependency of such a task on a task the kept lane holds counts as met: the lane carries its change, though the board shows that task as `in_review`, or as `blocked` after a wave that failed.
  When that unit run lands, the tasks the kept lane holds from earlier unit runs land with it, and the wave applies `landed` to them as well.
- The kept lane holds a task until its latest pass has reached the base ([runs.md](runs.md#the-journal)), so a task that is reopened and passes again is on it anew.
- A lane whose branch you removed holds no task: its tasks keep their board status, and a warning names them ([scheduler.md](scheduler.md#a-removed-lane)).

```mermaid
stateDiagram-v2
    state "on the kept lane" as held
    state "on the base" as base
    state "no longer on a unit lane" as released
    [*] --> held: a unit run's pass ends ok
    held --> held: the wave run fails, is closed or skips its land flow
    held --> base: the lane lands and its wave run completes
    held --> released: the engine releases the lane
    held --> released: somebody removes the lane's branch
    base --> held: the reopened task passes again
```

## Transitions

`tasks.transitions` declares the board writes per run event:

- `start`: a fresh run the intake admitted, before the first node.
  Default `to: in_progress` with the lane as owner.
  `backlog-md` takes over an assignment the task already has and names the previous holder in the task's notes.
  When Backlog.md 2.0 guards the assignment and the task's assignees or status changed on the board since dopflow read it, the task stays with its new holder and the start fails.
- `success`: the run ends ok without landing.
  Default `to: in_review`, after checking met criteria.
- `landed`: the run ends ok and its `scheduler.land` flow merged the lane, after checking met criteria, provided every acceptance criterion and definition-of-done item is satisfied ([Criteria](#criteria)).
  When any criterion remains open, the run falls back to `success` with a board note naming the open criteria.
  When `landed` is not configured, such a run applies `success`.
- `failure`: the run fails and no loop ran out, a failed landing included.
- `exhausted`: an `on_fail` loop, or an `on_findings` loop with `exhausted: fail`, ran out.
- `parked`: a node delivered `task.park` ([Parking a task](#parking-a-task)).

`failure`, `exhausted` and `parked` write nothing unless configured; an event set to null writes nothing.
An unknown event name fails validation.
Each event takes:

- `to`: a canonical status;
- `labels: {add, remove}`;
- `comment`: rendered with the prompt context plus `{{transition.event}}`, `{{transition.reason}}`, `{{transition.kind}}` (a park's kind, empty otherwise) and `{{transition.findings}}`.

A comment reads the task's latest attempt in the run as `{{attempt.ref}}` (`<run>/<node>#<attempt>`), `{{attempt.runner}}` and `{{attempt.label}}` (`20261209-1429-9fda/implement#2 · claude:sonnet`).
A resumed run applies no `start` for a task whose pass had begun; a unit run that resumes before a task's pass applies that task's `start` when its pass begins.

### Transitions in a wave

In a wave ([scheduler.md](scheduler.md#waves)), each unit run applies its task's events, and the wave run applies `landed` and the wave's `failure`:

| When | The task gets |
|---|---|
| its pass in a unit run starts | `start`, for every task of the pass's package |
| its pass ends ok | `success` for every task of the package, each after checking its own met criteria, even though the unit run landed on the wave lane; in a unit of several tasks, before the next pass starts |
| its pass fails, runs out of attempts or parks | `failure`, `exhausted`, `parked`, as in any run, for every task of the package |
| the unit's split leaves it out | `parked`, before the first pass, with the reason and kind the split gave |
| the wave lands on its base | `landed`, for every task that landed on the wave lane whose criteria are all satisfied (reconciled against the board and its unit pass's met verdicts): the tasks of the units that landed, and with `land_per: task` the tasks that landed before their unit stopped; a task with any open criterion skips `landed`, stays in its unit-pass `success` status, and gets a note naming the open criteria |
| the wave fails (a step after a pool, or the wave's landing) | `failure`, for every task that landed on the wave lane, with a note that names the wave run |

`landed` waits for the wave's landing, so no task reads done while its change has not reached the base.
A wave run with `--no-land` applies neither, and its tasks stay at `success`.
The wave run journals these transitions in its own journal.

Each applied transition journals `board_transition` with the task, the task event, the target status, the labels added and removed, and whether the board write succeeded (with the error when it failed).
An event set to null journals nothing.
`dop report` shows each task's last transition.

### Failed and missing board writes

A board write that fails changes no run's outcome: a landed task stays landed, its unit's dependants start, and a later write is still attempted.
A failed `success` or `landed` write is reported apart from the run's error, as `board error:`.
A failed `failure`, `exhausted` or `parked` write of a run is added to that run's `error:`.
The scheduler treats a task whose write failed as having the status the write would have set.

The `run_completed` event lists the transitions that end of the run owes (`board_owed`), before the first of them is written.
`dop run` and `dop resume` write the ones no journal records as written, for every ended run of the workflow in the runs directory, before they start or continue anything.

```mermaid
flowchart TD
    E["run_completed journals board_owed"] --> W{"board write succeeds?"}
    W -->|yes| D["board_transition ok"]
    W -->|"fails, or dop dies"| M["missing"]
    M -->|"next dop run or dop resume"| O{"a later run or transition of the task?"}
    O -->|yes| S["nothing written"]
    O -->|no| B{"status on the board?"}
    B -->|"as dopflow left it"| D
    B -->|"already the target"| P["only labels are written"]
    B -->|"another"| X["board_transition superseded"]
```

Nothing is written twice:

- the parts of a failed write that succeeded (`applied`: `status`, `labels`, `comment`) are not repeated;
- a status the board already shows is not written again, nor are its note and comment;
- a task the board moved since dopflow last wrote it is left alone, and the journal records `superseded`;
- a later run of the task, or a later transition, leaves the older one unwritten;
- a run another process owns is left to it.

A write that fails again is tried at the next start.
A journal without `board_owed` owes nothing.

## Parking a task

A session that meets a question only a person can answer parks its task instead of failing.
Its module declares the output `task.park`, which is always optional, and the session delivers `{reason, kind}`: `reason` says what the person is asked, `kind` names the sort of park (such as `question`).
A delivered park ends the run at that node, whether the node succeeded or failed, a module an edge runs (`call`, `then`) included, and no edge retries it.
The module's other required outputs may then be missing.
An invalid park (not an object, or an empty `reason` or `kind`) fails the node like any invalid output.

The run journals `run_completed` with the park and ends `parked`, neither ok nor failed, and applies the `parked` transition with the park's `reason` and `kind`:

```yaml
tasks:
  transitions:
    parked:
      to: todo
      labels: {add: [parked]}
      comment: "Ask: {{transition.reason}}"
```

The lane stays, with its work, and neither `dop resume` nor the scheduler continues a parked run.
In a package of several tasks the park stops the pass and parks every task of the package, each with the park's `reason` and `kind`, so a `reason` names the task that asks.
The unit run ends parked: earlier passes keep their transition and, with `land_per: task`, their landing, and later packages do not start ([workflow.md](workflow.md#packages)).
A unit's split parks a task it leaves out (`left_out`) the same way before the first pass, with the reason and kind it gave, and the other packages run without it.
`dop run --only` prints the park and exits 0, unless the board write failed.
`dop status` and `dop report` show a parked run and its park apart from failed runs, and the scheduler goes on with the other units.

## Creating tasks

dopflow creates board tasks through a `file-tasks` step a workflow declares ([workflow.md](workflow.md#filing-tasks)) or live during an agent session through `dop board create` ([Agent board channel](#agent-board-channel)).
Both paths hand a `TaskSpec` to the provider's `create_task`:

- `title`: the task's title, required and not blank.
- `description`: its description (default empty).
- `criteria`: its acceptance criteria, a list of strings (default none).
- `status`: the canonical status it starts in, `ready` or `todo` (default `todo`).
- `labels`: its labels (default none); the step adds its own `labels:` to them.
- `parent_id`: the ID of its parent task (default none).
- `dependencies`: IDs of existing tasks, and in a list of drafts the 0-based index of an earlier draft (default none).
- `kind`: its type (default `task`).
- `tier`: its tier (default none).

A draft with any other key fails validation.
The provider picks the new task's ID and returns it with the labels its board could not take, which the journal records under `labels_dropped`.
`yaml` names a created task `TASK-<n>`, one above the highest such number in its file, and keeps every label.
`backlog-md` runs `backlog task create` with the status `tasks.options.status_map` maps `status` to, adds `tier:<tier>` as a label, passes `kind` as the Backlog.md type, and keeps every label.
The kind `task` is passed only where the `types` of the board's config list `task`, compared without case; without the key, or with a list that does not name it, the task is created without a type.
A provider without the `can_create` capability creates nothing, and the step fails.

A created task passes the [intake](#intake) like any other before a run takes it up: a draft in `todo` waits for a person, and the step's `labels:` must carry every label `intake.labels` requires, or the intake admits no created task.

## Agent board channel

During an agent session, the engine runs a local board broker on a private Unix domain socket and passes its path in `$DOP_SOCKET`.
The agent reads and writes the board through `"$DOP_BIN" board …`, so sessions stay independent of any board CLI or provider environment variable ([ADR-0001](../adr/0001-architecture.md) P5).

```mermaid
sequenceDiagram
    participant Agent as agent session
    participant CLI as dop board
    participant Broker as engine broker ($DOP_SOCKET)
    participant Board as TaskProvider
    participant Journal as events.jsonl
    Agent->>CLI: "$DOP_BIN" board create --title "Follow-up"
    CLI->>Broker: JSON request over Unix socket
    Broker->>Broker: validate & acquire board lock
    Broker->>Board: create_task(TaskSpec)
    Board-->>Broker: CreatedTask(id="TASK-42")
    Broker->>Journal: append board_write
    Broker-->>CLI: {"ok": true, "result": {"id": "TASK-42"}}
    CLI-->>Agent: TASK-42
```

Available subcommands (each accepts `--json` to print the full JSON response):

- `dop board create`: creates a task from `--title`, `--description`, `--status` (`todo` or `ready`, default `todo`), repeatable `--label`, `--ac`, `--depends-on`, `--parent`, `--kind` and `--tier`, or from `--spec <json|->`, and prints the provider's real task ID on stdout (dropped labels warn on stderr).
  Requires a provider declaring `can_create` and string task IDs in `dependencies`.
- `dop board comment <text|-> [--task <id>]`: posts a comment through `TaskProvider.add_comment` on the session's task or `--task`.
- `dop board note <text|-> [--task <id>]`: appends a note through `TaskProvider.append_note` without changing the task's status or labels; fails on a provider without `append_note`.
  The note names its author ([Who wrote a note](#who-wrote-a-note)).
- `dop board label [--add <label>] [--remove <label>] [--task <id>]`: edits labels through `TaskProvider.edit_labels`; at least one `--add` or `--remove` is required.

Two subcommands read the board, from any access level:

- `dop board search <words…>`: prints ID, status, labels and title of the tasks whose ID, title and description together hold every word, case aside; the words are plain text, not a pattern.
  The labels stand before the title, as `(labels: …)`.
  Open tasks come first, at most 50 are printed, and a last line says how many matches were left out.
  No match prints no task and exits 0.
- `dop board show <id>`: prints the task with its labels, description, acceptance criteria and [rulings](workflow.md#what-each-side-of-a-wave-reads), and the note paragraphs that carry the [mark of a session or run](#who-wrote-a-note); of the notes it prints nothing else.
  The board's text is indented under the headings `Description:`, `Criteria:`, `Rulings:` and `Notes of agent sessions (not rulings):`, so it cannot pass for a section of its own.
  An unknown ID exits 1 with one line.
  An ID holding `/`, `\`, a space or a control character is looked up among the tasks search covers and is never passed to `get_task`.

Both answer from `TaskProvider`, print without control characters, journal nothing, take no board lock and do not sync the board.
Search covers the tasks of `list_tasks` and, through the optional `TaskProvider.list_done_tasks`, the done tasks a board keeps elsewhere, which never join the tasks of a run.
`backlog-md` answers it with `completed/` and the done tasks of `archive/tasks/`; `yaml` holds every task in `list_tasks`.
A line says how many done tasks could not be read, such as a file that does not parse.
Search says that done tasks were not searched when a folder of them cannot be entered; the other folders are searched all the same.
Through the optional `TaskProvider.count_unread_tasks`, a line says how many active tasks could not be read, so a search that finds nothing does not mean that no such task exists.
For `backlog-md` these are the files in `tasks/` that have not parsed since the run read the board; a file that stops parsing later is searched as last read.
When `tasks/` cannot be entered, search says that active tasks could not be read, `active_unread` is `null`, and the tasks read before are searched as last read.
With a provider without `list_done_tasks`, search says that done tasks were not searched.
`show` reads through `get_task`.

### Who wrote a note

An agent session, read-only ones included, can write a note on any task, and later nodes read the notes.
dopflow therefore writes the run and node into the text of a session's note, as `[run <run-id>, node <node-id>]`, in front of each of its paragraphs, whatever a paragraph starts with.
A paragraph ends at each line that holds no letter A to Z a reader sees, one that looks blank included.
A marked paragraph is no ruling, and every prompt that renders the notes shows who wrote it.
The note's line breaks become `\n`, so that no board reads a paragraph break where dopflow saw none.
A status note dopflow writes itself can quote gate output or a session's reason: each paragraph of it but the first carries `[run <run-id>]`.
A note that stands on the board without a mark is a ruling when it starts with `Ruling`, `Operator` or `Author ruling`.
The mark guards the board channel: a session that can write the board's files is not held by it.

A wave step has no task of its own, so `comment`, `note` and `label` require `--task` there while `create` works as usual.
The engine serialises all board writes across parallel lanes through one engine-wide lock so concurrent lanes produce no lost or interleaved writes.
Every write journals a `board_write` event ([runs.md](runs.md#the-journal)), and a resumed execution returns the recorded result of each previously journaled successful write without calling the provider again.
Without `$DOP_SOCKET` or a running engine listening on it, every `dop board` command fails with exit code 1 and a clear message.

## Criteria

A review node may declare the output `review.criteria`: a list of `{kind: ac|dod, index, met, evidence, task}`, with `index` as the task provider numbers the item and `task` the ID of the task the item belongs to.
The prompt gets the items from `{{task.criteria}}` and `{{task.dod}}`, and in a package of several tasks from `{{package.details}}` ([workflow.md](workflow.md#packages)).
`index` is unique only within one task, so `task` is optional in a pass over one task, where it names that task when given, and decides in a package of several tasks: an item counts only for the task it names, and an item without `task` counts for none.
That task's criterion then stays open, as below, and no task is checked on the verdict of another.
When the run ends ok and the task provider declares `can_check_criteria`, the engine passes the met items to it before it applies the transition; a failed run checks nothing.
backlog-md checks the items on the board by default (`backlog task edit --check-ac/--check-dod`).
`tasks: {provider: backlog-md, options: {check_criteria: false}}` turns that off.
`dop plan` shows whether the provider can check criteria.

A criterion (acceptance criterion or definition-of-done item) is satisfied when it is already checked on the board or its verifier is `agent` and `review.criteria` reported `met: true` for it.
Every other criterion is open, regardless of whether the task provider declares `can_check_criteria` or sets `check_criteria: false`.
The `landed` transition applies only when every criterion of the task is satisfied.
When any criterion remains open after a single run lands, the engine falls back from `landed` to `success` and names the open criteria in the board note.
When a wave lands, the engine reconciles each landed task's criteria against the board (`get_task`) and its unit pass's `review.criteria` verdicts, so items a person checked in the meantime count as satisfied; if any criterion is still open, the wave skips `landed`, keeps the task in its unit-pass `success` status, appends a note naming the open criteria, and journals `landed_held`.

### Human criteria

A criterion (acceptance criterion or definition-of-done item) whose text starts with `(human)` is verified by a person.
The task provider reports each item with a verifier: `human` for the marker and `agent` otherwise.
backlog-md reads the marker from the checklist text, so it works on any board with checklists.
`{{task.criteria}}` and `{{task.dod}}` show `[verifier: agent|human]` per item.
The review judges only agent items and raises no findings for human ones.
The engine never checks off a human item.
A run whose agent criteria are met ends ok and journals the human items that are not yet checked on the board (`open_human_criteria`) for the person who takes over.

## Comments

`tasks.comments` posts a board comment per node attempt.
It posts only through a task provider that declares `can_comment`, and never without the setting.
Each entry names a `node` (a step id or module) and a `template`.
After each attempt of that node, the engine renders the template and posts the text as a step comment, headed by run id, node, attempt and the harness, model, effort and account the attempt ran with (`dopflow run 20261211-1355-ed2d · implement attempt 2 · claude/sonnet-medium via claude-sub · step comment:`).
The route reads `<harness>/<model>`, then `-<effort>` when the attempt ran with one and ` via <account>` when the policy routed it to an account; a model the runner chose itself shows as `default`.
The template sees the prompt context, `{{attempt.number}}`, and the attempt's own declared outputs as `{{output.<key>}}` (e.g. `{{output.implement.summary}}`, empty when the attempt left it out).
`{{attempt.result}}` is one line stating the attempt's result: `findings: 1 high, 2 medium` for an attempt with a findings output (`findings: none` when it holds none), empty otherwise; `{{attempt.audit}}` is the `dop audit` call that prints the attempt's full outputs.
Every comment ends with that call (``Full output: `dop audit <run>/<task>/<node>#<attempt>` ``), so a template needs to carry only the result, not the step's whole output.
`dop audit <attempt reference>` prints the attempt's declared outputs in full from the run's journal, also for a parked or failed run without a commit.
The call reads the run journal under `--runs-dir` (default `paths.runs` of the policy, `{repo}/.dopflow/runs`) and nothing in the worktree, so it answers after the worktree the run started from is removed as long as the runs directory is still there.
An empty rendering posts nothing.
Each post journals `attempt_comment`, with the error when the write failed, which leaves the node's outcome alone.
A resumed run does not post a journaled comment again, and posts the one a stop skipped.

With at least one entry, the end of a run (ok or failed, not parked) also posts one note summarizing it from the data `dop report` reads.
The note holds the run id, outcome, duration, measured cost and the nodes of unknown cost, the agent nodes, review rounds with their findings per severity, checked criteria and the commit the run made or landed.
Under `agents:` it lists each agent node once per range of consecutive attempts with the same route and the run id (`- build/implement attempts 1-2 (run 20261211-1355-ed2d): claude/sonnet-medium via claude-sub`); a node whose route changed between attempts gets one line per range.
It journals `run_summary_note` and is posted once per run.
`dop plan` shows whether the provider can comment, the configured nodes, and whether comments are posted.
