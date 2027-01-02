# Workflow

`workflow.yaml` is checked into your repo.
It describes what runs: modules, the flows that use them, and the edges that loop between them.
It names no provider, account or cost; those come from the policy ([policy.md](policy.md)).

Commands to see a workflow:

- `dop init` writes a starter workflow, prompts and yard-tui manifest, and the `paths` of the policy ([policy.md](policy.md#dop-init)).
- `dop schema workflow` prints the JSON Schema of `workflow.yaml`, generated from the models.
  In a file with `extends` it requires no key of a mapping that merges with the base's.
  The docs site publishes it at `https://dop-hq.github.io/flow/schemas/v1/workflow.schema.json`, where `v1` is the `version` key of the format.
  An editor with the YAML language server completes and checks a file that starts with `# yaml-language-server: $schema=<that URL>`.
- `dop validate <workflow.yaml> [--policy <policy.yaml>]` checks it statically.
- `dop plan <workflow.yaml>` shows what a run would do, node by node.
- `dop diagram <workflow.yaml> --format mermaid` draws the graph.

## Top-level keys

A key the format does not declare fails validation, and the error names it with its path, such as `flows.build.0.on_finding`.

- `name`: the workflow's name (required).
- `extends`: a base workflow this file is merged over ([Extending a workflow](#extending-a-workflow)).
- `description`: what the workflow does, for the people who read it ([Descriptions](#descriptions)).
- `entry`: the flow a run starts with (default `build`).
- `modules`: reusable node definitions, by name.
- `flows`: named lists of steps.
- `tasks`, `intake`, `units`: the board and which tasks run ([tasks.md](tasks.md)).
- `diff`: `test_paths`, glob patterns (`**` crosses directories) of the paths that count as tests.
  Every node's context holds `diff.files`, `diff.lines` (added plus deleted) and `diff.touches_tests` for the lane against its base, computed by the engine from the workspace provider's `diff_stats`.
  With `git-worktree`, a [file a filter converts](runs.md#files-a-filter-converts), such as one of Git LFS, counts no lines while git cannot compare it, and is left out when git cannot tell that it changed.
  A provider without it leaves them to a node's outputs.
- `scheduler`: lanes, concurrency and landing ([scheduler.md](scheduler.md)).
- `journal`: what the run journals beyond itself.
  `journal.actor` (default `false`) turns the actor on: the events of an operator action then carry `actor`, the `user.name` and `user.email` of git config in the repo the run works on ([runs.md](runs.md#actor)).
  A run with it on whose git config lacks `user.name` or `user.email` stops before its first node and names the missing key.
  Whether evidence names a person is the project's decision, so the setting is versioned with the workflow and personal data enters the journal only when it is on.
- `resume`: how a resumed run reacts when its configuration items differ from the interrupted run's ([runs.md](runs.md#configuration-changes-on-resume)).
  `resume.on_change`: `warn` (default) or `stop`; `dop validate` rejects any other value.
  `warn` journals one `resume_config_changed` event naming every change with its old and new value, shows the changes in the resume plan and goes on.
  `stop` ends the resume before its first node, names every change and names the `--accept-changes` command that accepts them; an accepted resume journals `resume_changes_accepted` (with `actor` when `journal.actor` is on) and goes on.
- `rounds`: whether edge round counts carry across runs of the same task.
  `rounds.across_runs`: `keep` (default) or `reset`; `dop validate` rejects any other value.
  `keep` starts each edge's round count at the count the task's latest earlier run reached, so `max` holds across runs; `reset` starts every new run from 1.

## Extending a workflow

A workflow file with `extends` states only what differs from a base workflow, so several repositories share one development workflow:

```yaml
extends: $SHARED_WORKFLOWS/dev.dopflow.yaml
tasks:
  options:
    board: .              # relative to this file
intake:
  labels: ["repo:api"]  # a list replaces the base's
modules:
  gate:
    cmd: sh $SHARED_WORKFLOWS/scripts/gate.sh api  # the gate keeps the base's other keys
```

`extends` names one file, relative to the file that states it or absolute.
A base may extend another base, and the nearer file wins; a chain that reaches a file twice is a cycle and an error.

```mermaid
flowchart LR
    RUN["file being run<br/>api/dopflow.yaml"] -->|extends| BASE["base<br/>dev.dopflow.yaml"]
    BASE -->|extends| ROOT["base of the base"]
    ROOT --> MERGED["merged workflow<br/>validated, run, journaled"]
    BASE --> MERGED
    RUN --> MERGED
```

The merge follows two rules:

- Mappings merge key by key, at every depth.
- Every other value, lists included, replaces the base's; so a file that changes one step of a flow states the whole list.

The merged workflow passes the same validation as a single file, so a file in the chain need not be a valid workflow alone.
An error of `dop validate` or of a run's setup names the files that state the key it is about: one file for a value, every file that adds to a mapping.
`dop validate` also reports a base that does not exist, a cycle and an unset variable, each naming the file that states it.

Paths in the merged workflow resolve so:

- A relative `tasks.options.board` is relative to the file that states it.
- A relative prompt path is looked up next to the file being run first, then next to each base in turn ([Prompts](#prompts)).
  A prompt file next to the run file therefore replaces the base's file of the same name.
- A command in `cmd` runs in the lane, not next to the file that states it, so a base calls its own scripts by a path such as `$SHARED_WORKFLOWS/scripts/gate.sh`.

A run journals the merged workflow, and a resume of the run runs that copy, so changes to any of the files apply to new runs only ([runs.md](runs.md#resuming-a-workflow-with-extends)).

### Environment variables

Three places expand `$NAME` and `${NAME}` from the environment of the `dop` process, with or without `extends`:

- `extends`;
- `tasks.options.board`;
- a `prompt` or `resume_prompt` value that is a path: one without whitespace outside its `{{...}}` placeholders.

An unset variable is an error that names the file and the key, and so is another shell form such as `${NAME:-default}`.
A variable anywhere else stays as written: prompt text keeps its `$`, and the shell expands the variables of a `cmd`.
Expansion happens once, as the file is read, so no `$` in a task, label or output value is ever expanded.

## Modules

A module is a node definition that flow steps reference by name.
Its `type` is `exec` (a shell command in `cmd`) or `agent` (an agent session with the prompt file in `prompt`).
An `exec` module requires `cmd`; an `agent` module requires `prompt`.
A review is a role, not a module type: an `agent` or `exec` module that declares `outputs: [review.findings]`.

An `exec` module's exit status is its result: 0 is ok, anything else fails the node.
The node ends when its command exits, and processes the command left running are ended then ([runs.md](runs.md#node-processes)).
The command carries its own logic: it maps exit codes itself and prints its outputs as one JSON object on stdout (the whole output, or the last fenced `json` block), and the flow branches on those outputs with `when:` and edge conditions.
An `exec` node has no `$DOP_OUTPUT_DIR`, so `dop output` is for agent sessions only ([Outputs](#outputs)).
The workflow has no inline script, so `dop validate` and `dop diagram` see every branch.
A pytest step that counts failing tests as a result, not as a broken run:

```yaml
modules:
  test:
    type: exec
    cmd: |
      pytest -q >&2; rc=$?
      [ $rc -eq 1 ] && failed=true || failed=false
      echo "{\"tests.failed\": $failed}"
      [ $rc -le 1 ]
    outputs: [tests.failed]
```

pytest's report goes to stderr so stdout holds only the JSON.
Exit code 1 (tests failed) delivers `tests.failed: true` and leaves the node ok; any other non-zero code (pytest: interrupted, usage error, no tests collected) fails it.

dopflow adds no commit trailer on its own; a commit module writes its own.
The commit module in `examples/build.yaml` adds one trailer line:

```yaml
modules:
  task-commit:
    type: exec
    access: worktree-write
    cmd: |
      # one trailer line, Dopflow: <task id> | <run id> | <joke>: dop audit reads the first two
      # fields, the joke is picked by the task id's checksum. Drop " | $joke" to leave it out.
      task={{task.id}} run={{run.id}}
      joke=$(printf '%s\n' \
        '🤖 Reviewed-by: an agent who read the diff, unlike some humans' \
        '🧪 Tested-by: the gate, which has no feelings to hurt' \
        '✅ Approved-by: exit code 0' \
        '🕵️ Alibi: dop audit <sha>' \
        '🦾 Signed-off-by: a state machine' \
        '☕ Coffee-consumed: 0 l' \
        | awk -v n="$(printf %s "$task" | cksum | cut -d' ' -f1)" '{l[NR]=$0} END {print l[n % NR + 1]}')
      git add -A && git commit -m {{task.id}} \
        --trailer "Dopflow: $task | $run | $joke"
```

```text
Dopflow: TASK-0092 | 20261211-1138-6260 | 🤖 Reviewed-by: an agent who read the diff, unlike some humans
```

- The first field names the task the commit belongs to.
- The second field names the run, so `dop audit <sha>` finds its journal.
- The third field is a dry joke from the list, picked by the task id's checksum, so a task always gets the same one.

The joke is optional: drop ` | $joke` to leave it out.

`git add -A` stages every change the lane holds, new files included; `git commit -a` alone stages only files git already tracks, so a new file stays behind in the lane.
Files the repository ignores are not staged.
A lane that lands while it holds uncommitted changes warns ([scheduler.md](scheduler.md#lane-release)).

Module keys:

- `description`: what the module does, for the people who read the workflow ([Descriptions](#descriptions)).
- `access`: the node's access level, one of `read-only`, `worktree-write` (default), `base-write` and `lane-push`.
  `base-write` declares that a node writes the base checkout and needs no credentials.
  `dop plan` shows the level per node; [policy.md](policy.md) describes how it is enforced.
- `requires`: what the node asks the router for, such as `llm(task:{{task.tier}})` or `llm(review:{{task.tier}})` ([policy.md](policy.md)).
- `outputs`: the outputs the node declares (see [Outputs](#outputs)).
- `lock: <name>`: the node holds a named lock while it runs, bounding how many nodes with that lock run at once: across all lanes of one `dop` process, and for a lock `policy.yaml` lists under `locks`, across every run on the machine ([policy.md](policy.md#limits-across-runs)).
  The count comes from `locks:` in `policy.yaml` ([policy.md](policy.md#locks)) and defaults to 1.
  A step's `lock` wins over its module's, and `dop plan` shows each node's lock and its count.
  A node that has to wait journals the wait, and `dop status` shows the lock and who holds it ([runs.md](runs.md#dop-status)).
- `interactive: true` (`exec` only): when `dop run` is attached to a terminal, the command gets its stdin, stdout and stderr, interactive nodes take turns on it, and `--log` lines wait until the command ends; without a terminal (`--detach`, a pipe), `on_detached` decides what happens.
  Its streams then reach neither the log nor the flow, so an interactive module declares no `outputs`.
  Every other `exec` command runs with stdin closed.
- `on_detached`: what an `interactive: true` module does without an attached terminal, one of `run` (default), `skip` and `fail`.
  `run` starts the command with stdin closed so it decides its own default.
  `skip` skips the node without running its command and journals a `node_skipped` warning naming the node and reason; the node counts as completed, so a resumed run does not run it again, and the warning stays in `dop report` and `dop status` across later starts.
  `fail` refuses `dop run --detach` and `dop resume --detach` before starting, naming the blocking interactive steps, and fails the node when a run reaches it without a terminal.
  For a workflow file with `extends`, `dop resume --detach` checks the journaled workflow of the wave run it continues and of every run outside a wave that it continues or that waits for that wave run.
  `dop run --detach` and `dop resume --detach` also warn before starting when a workflow has reachable `interactive: true` steps with `run` or `skip`, naming each step and its mode.
  Setting `on_detached` other than `run` on a module without `interactive: true` fails validation.
- `park_on_exit: <code 1..255>` (`exec` only): when the command exits with this code, the node journals `node_waiting` with its stderr or stdout as `reason` and parks the run interrupted instead of failing it.
  The run keeps its lane, applies no task transition, posts the reason as a board comment when the task provider declares `can_comment`, and frees its scheduler slot so other units can start.
  `dop resume` or the next `dop run` continues the run at that node without repeating finished nodes.
  In a wave, the pool sets a parked unit run aside and goes on with its other units, and the wave run parks once nothing else can run ([scheduler.md](scheduler.md#waves)).
- `retry_on_exit: {codes: [<code 1..255>, …], max: 3, wait_seconds: 60}` (`exec` only): when the command exits with one of the `codes`, it runs again after `wait_seconds`, in the same attempt, at most `max` times (1..20).
  Each rerun adds a `# exit N: retry i/max` line to the node's log, and the attempt's end event records the last run's exit code.
  The command runs again also when that line cannot be written, such as on a full disk.
  When the command still ends with a listed code after `max` reruns, the node parks the run exactly as `park_on_exit` does, so a code that says the machine and not the work was at fault never reaches an `on_fail` edge.
  A code is not listed in both `retry_on_exit` and `park_on_exit`.
- `resume_prompt` (`agent` only): a second prompt, a file name or inline text like `prompt`, sent in place of `prompt` when the node runs again and continues its session ([Prompts](#prompts)).
- `prompt_source`: where the prompt file is read from (default `workflow`, see [Prompts](#prompts)).
- `session`: `fresh` (default) starts a new session per attempt; `resume` continues the node's previous session whenever the node runs again in the run.
  A `session` on the `goto` edge that sends the flow back to the node wins over the module's for that attempt ([Edges and loops](#edges-and-loops)).
  A first attempt has no previous session and starts a new one.
  An attempt that starts a new session ends the use of the earlier one, also when it fails before the runner names its session: a later attempt continues only a session named since then, and else starts a new one with the full `prompt`.
  An attempt that fails before any session starts, such as when its disposable checkout cannot be made, keeps the earlier one.
  A session belongs to its harness and account, so a node that moves to another one (`--harness`, a takeover or restart after an account limit) starts a new session.
- `on_blocked` (`agent` only): what the node does when no account of its route is free of a quota block, one of `wait` (default) and `fail`.
  `wait` waits for the reset, and parks the run when it lies beyond `policy.wait_for_reset_up_to_min` ([scheduler.md](scheduler.md)).
  `fail` fails the node at once, naming the account and the reason, so that the step's `on_fail` edge decides, such as `on_fail: { call: note-missing, then: next, max: 1 }` for a step the flow can go on without.
  It also fails a node whose session ends on the account limit, instead of continuing it after the reset or on another account.
  An account at `max_concurrent` is waited for either way.
- `residual_findings`: what happens to the findings an `on_findings` loop of this review leaves open (below `min_severity`, with `actionable: false`, or still open when it ends with `exhausted: pass`).
  `note` (default) posts them as one board note at the end of the run; `ignore` leaves them in the journal only.

## Flows and steps

A flow is a list of steps, run in order.
A flow with a description is a mapping instead, its steps under `steps` ([Descriptions](#descriptions)).
A run starts with the `entry` flow, a unit run with the flow its pool runs; a flow's steps use modules, run further flows or file board tasks, and the `scheduler.land` flow runs when a lane lands.

```mermaid
flowchart LR
    ENTRY["entry: build"] --> S1
    subgraph BUILD["flows.build"]
        S1["step<br/>use: prepare"] --> S2["step<br/>type: pool<br/>run: unit"]
        S2 --> S3["step<br/>type: subflow<br/>run: checks"]
    end
    S2 -->|"once per unit"| UNIT["flows.unit<br/>step use: implement"]
    S3 --> CHECKS["flows.checks<br/>step use: lint"]
    S1 -->|use| PREPARE["modules.prepare<br/>type: exec"]
    UNIT -->|use| IMPLEMENT["modules.implement<br/>type: agent"]
    CHECKS -->|use| LINT["modules.lint<br/>type: exec"]
```

A module is defined once under `modules`, and any number of steps in any flow use it.
A flow is defined once under `flows`, and it runs when `entry`, `scheduler.land`, a control step, an edge's `call` or an experiment arm names it.

A step either uses a module (`use: <module>`) or is a control step:

- `type: subflow` with `run: <flow>` runs another flow.
- `type: switch` with `id`, `by`, `cases` and optionally `default` runs the flow matching the value of an enum output ([Switching on an enum output](#switching-on-an-enum-output)).
- `type: parallel` with `id`, `modules` and `into` runs several read-only agent modules at the same time ([Running modules in parallel](#running-modules-in-parallel)).
- `type: pool` with `id`, `items` and `run: <flow>` starts a unit run of that flow per unit, at most `concurrency` (default 1) at once ([Pools and waves](#pools-and-waves)).
  An experiment arm's `flow` replaces the flow a pool runs ([policy.md](policy.md#experiments)).
- `type: file-tasks` with `id`, `from` and `into` creates board tasks from a node's task drafts ([Filing tasks](#filing-tasks)).

Step keys:

- `id`: the step's name, unique in its flow (default: the module name, else the flow it runs).
- `description`: what the step does in its flow, for the people who read the workflow ([Descriptions](#descriptions)).
- `when`: an expression; the step runs only when it holds, and a step whose latest attempt failed or was interrupted runs whatever it says ([When a condition is decided](#when-a-condition-is-decided)).
  A bare name holds when its value is true, a non-empty string or a non-empty list, such as `when: "fix.created"`.
  The grammar is in [Conditions](#conditions).
- `lock`: as on a module.
- `on_fail` and `on_findings`: edges (see [Edges and loops](#edges-and-loops)).

`conflict_rule` is a task setting; on a step it fails validation ([tasks.md](tasks.md)).
A `subflow` or `pool` step takes no `on_fail` or `on_findings`; an edge belongs on a step of the flow it runs.

### Conditions

A step's `when` and an edge's `when` share one grammar, and `dop validate` and the engine read it with the same parser.

```
condition := clauses ("or" clauses)*
clauses   := clause ("and" clause)*
clause    := "not"* value [("==" | "!=" | "in") value]
value     := quoted string | integer | true | false | none | name
```

- A name is a dotted lookup such as `diagnosis.verdict`.
- A string is quoted with `'` or `"` and has no escapes; what it holds is its value, `and`, `or` and parentheses included.
- `true`, `false` and `none` are read in any case; `and`, `or`, `not` and `in` are lower case.
- A clause without an operator holds when its value is true, a non-empty string or list, or a number other than 0.
- `a in b` holds when `b` is a list that holds `a`; it does not search inside a string.
- `not` negates the whole clause: `not 'docs' in task.labels` holds for a task without the label.
- There are no parentheses: `and` binds tighter than `or`, so `a and (b or c)` is written `a and b or a and c`.

Anything else fails validation: `not in`, `<`, `<=`, `>`, `>=`, `=`, `&&`, `||`, `!`, decimals and list literals are no part of the grammar.
A comparison of a number against a bound is made by an `exec` node that declares its answer as an output.

### When a condition is decided

A step's `when` is decided each time the flow comes to the step, and an edge's `when` each time the step ends in a way the edge applies to.
The engine journals every decision (`when_evaluated`), and a resumed run reads it back instead of evaluating the condition again, so a resume takes the branches the run took even when the diff, the task or `run.fresh` has changed since.

A module step runs without its `when` being evaluated while its latest attempt failed or was interrupted, so no gate or review is skipped before it delivered a verdict.
Once an attempt ends ok, its `when` decides the next pass, also when its findings went back over `on_findings`:

```mermaid
stateDiagram-v2
    [*] --> decided: the flow comes to the step
    decided --> skipped: when does not hold
    decided --> attempt: when holds
    attempt --> verdict: ok, with or without findings
    attempt --> no_verdict: failed or interrupted
    no_verdict --> attempt: the flow comes back, when is not evaluated
    verdict --> decided: the flow comes back
    skipped --> decided: the flow comes back
```

For example, a review that declares the output `plan.findings` and has `when: not history.plan.findings` runs one round: it sends its findings back and does not run again after the fix.
A review with `when: diff.touches_tests` is skipped after a fix that removed the test.
`history.<key>` holds once any attempt delivered that key, also with no findings, so `when: diff.touches_tests or history.tests.findings` runs a review that declares `tests.findings` again.
A pass the journal holds no decision of runs as well when the journal holds its attempt unfinished, failed or with findings, its `switch_taken`, or a further taking of the edge.

### Descriptions

A `description:` says in prose what a part of the workflow does, for the people who review the workflow without reading its YAML.
The workflow, a flow, a module and a step each take one; every one is optional, and a workflow without descriptions runs the same.
A module's description says what the module does wherever it runs; a step's says what that step does in its flow.

A flow that takes a description is written as a mapping with `description` and `steps`; a flow without one stays a list:

```yaml
name: build
description: Builds each task in a lane of its own.
modules:
  implement:
    type: agent
    description: Changes the code until the task's criteria hold.
    prompt: prompts/implement.md
flows:
  build:
    description: One task from its plan to a reviewed commit.
    steps:
      - use: implement
        description: Builds what the task asks for.
  again:
    - use: implement
```

A description reaches no session: no prompt, `exec` command, condition or board comment reads it, and no `{{placeholder}}` in it is rendered.
A description that is empty or only spaces fails validation, and a flow mapping takes no key but `description` and `steps`.
A changed description changes no node's fingerprint, so `dop resume` does not report it as a changed node ([runs.md](runs.md#configuration-changes-on-resume)); the workflow file's digest still changes.

### Filing tasks

A `file-tasks` step turns the task drafts an earlier node delivered into board tasks, through the task provider, and delivers the created task IDs.
It is the only workflow step that creates board tasks, so every declarative task creation stands in `workflow.yaml` and in its diagram (P4 in [ADR-0001](../adr/0001-architecture.md)); for live mid-session board writes, see [Agent board channel](tasks.md#agent-board-channel).
It works in any flow.

```yaml
modules:
  triage:
    type: agent
    prompt: prompts/fix-triage.md
    outputs: [fix.tasks]
  fix-lanes:
    type: exec
    cmd: echo {{fix.created}}
flows:
  build:
    - use: triage
    - id: file-fixes
      type: file-tasks
      from: fix.tasks
      into: fix.created
      labels: ["fix", "from:{{task.id}}"]
    - use: fix-lanes
```

- `from`: a required output that a module of an earlier step declares; it holds the task drafts.
  Validation refuses a `from` that no step before it (or edge looping back to it) runs a module for, one that a module declares optional, and one with an `enum` or a shape of its own.
- `into`: the output that receives the created task IDs, in draft order.
  It is readable like any declared output (`{{fix.created}}`, `fix.created` in a condition), and no module may declare it.
- `labels`: templates, rendered with the run's context and added to every created task (default none); a label that renders empty is left out.

The step takes no `use`, `run`, `items`, `concurrency`, `lock`, `on_fail` or `on_findings`; it takes `when`.

Each draft is a `TaskSpec` ([tasks.md](tasks.md#creating-tasks)).
The validator gives the `from` output the schema of a list of `TaskSpec`, so `declared.json` carries that schema with `"shape": "task-drafts"`, and `dop output` refuses an invalid draft inside the producing session.
A draft's `dependencies` may name an earlier draft of the same list by its 0-based index; the step replaces the index with the ID it created for that draft.

The step creates the drafts in order and journals a `task_created` event per task ([runs.md](runs.md#the-journal)).
A resumed run creates only the drafts no `task_created` names yet.
An empty list creates nothing and delivers `[]` in `into`.
The step fails the flow when `from` has not been produced, when the task provider has no `can_create` capability, or when the provider refuses a draft; the error names the draft.

A wave chains the step between a triage and a pool over the created tasks ([ADR-0005](../adr/0005-wave-model.md)):

```mermaid
flowchart TB
    R["integration-review"] -->|"review.findings"| T["fix-triage"]
    T -->|"fix.tasks"| F{{"file-fixes"}}
    F -->|"create_task"| TP[("TaskProvider")]
    F -->|"fix.created"| P{{"fix-lanes"}}
    P -->|"intake admits"| U["unit runs"]
```

The triage decides how findings group into tasks, each task's status and its labels; the core creates no task on its own.
A created task runs only when the intake admits it, so `labels` must carry every label `intake.labels` requires ([tasks.md](tasks.md#intake)).
`task.park` is no model for this step: a park is the node's outcome, like an exit code, and its board write is the `parked` transition ([tasks.md](tasks.md#parking-a-task)).

`dop plan` lists the step with type `file-tasks`, its `into` as output and `from: <from> -> into: <into>` with its labels; `dop diagram` draws it as a hexagon naming `from`, `into` and `labels`.

### Switching on an enum output

A `switch` step runs one flow chosen by the value of a declared enum output, then continues with the next step of its own flow ([ADR-0010](../adr/0010-switch-step.md)).
The chosen flow runs like a `subflow` in the same run, outputs, workspace and lane, with node IDs `<flow>/<step>`, so what it writes is readable by the steps after the switch.

```yaml
flows:
  unit:
    - use: pick-arm
    - id: build
      type: switch
      by: build.path
      cases:
        one-agent: build-one
      default: build-planned
    - use: commit
```

Keys of a `switch` step:

- `id`: the step's name, unique in its flow (required).
- `by`: a declared required enum output produced before the switch (required).
- `cases`: mapping from enum values to flow names; several values may name the same flow (required, non-empty).
- `default`: fallback flow for every enum value `cases` does not name (optional).
- `when` and `description`: optional, as on any step; a `when:` that does not hold skips the whole switch.

A `switch` step takes no other key.
Reading `by` before any node produced it fails the flow.
The engine journals `switch_taken` (`node_id`, `flow`, `step_id`, `by`, `value`, `target`) before the chosen flow's first node; a resumed run continues in the journaled target flow.
A `switch` reached again by the next attempt of a [parked step](#parking-on-a-failed-step), or of a node that failed a resumed wave, chooses its flow from the output of that pass.
`dop plan` lists the switch step and walks each case flow; `dop diagram` draws it as a diamond with edges labelled by the values that lead to each flow.

### Running modules in parallel

A `parallel` step runs several read-only agent modules at the same time and continues with the next step once all of them have ended ([ADR-0013](../adr/0013-parallel-step.md)).
Each member runs as the node `<flow>/<module>`, with its own route, session and attempts.

```yaml
flows:
  build:
    - use: implement
    - id: reviews
      type: parallel
      modules: [review-opus, review-sonnet, review-neon]
      into: reviews.failed
      min: 1
    - use: review-merge
```

```mermaid
flowchart LR
  implement --> reviews
  subgraph reviews["reviews (parallel)"]
    review-opus
    review-sonnet
    review-neon
  end
  reviews -- "at least min delivered" --> review-merge
  reviews -. "too few, a quota among the failures: wait, run the failed members again" .-> reviews
  reviews -. "too few, no quota among the failures" .-> failed["the flow fails"]
```

Keys of a `parallel` step:

- `id`: the step's name (required).
- `modules`: the members, each an `agent` module with `access: read-only` (required).
- `into`: the output the step delivers its failed members as (required).
- `min`: how many members must deliver (default `1`).
- `when` and `description`: optional, as on any step; a `when:` that does not hold skips the whole step.

A `parallel` step takes no other key: a member has no edges, and neither has the step.

Every member reads the outputs, and routes on the accounts used before it, as they were when the step started, also when a resume runs it later than its neighbours.
The outputs of the members are readable by the steps after the step, whichever member ended first.
An output that a failed member did not deliver is removed, so a value of an earlier round never stands in for it.

`into` holds a list with `{module, node, end_kind, error}` per failed member, and an empty list when none failed.
A failure stops no other member.
With fewer than `min` members delivered:

- when no failure is an account limit (`end_kind` `limit`), the flow fails;
- else the step waits for the first of the limited accounts to reset, and runs every failed member again as its next attempt, continuing its session; beyond `policy.wait_for_reset_up_to_min` the run parks until then.
  After `policy.limit_retries` resets waited out in one pass, the flow fails.

Set `on_blocked: fail` on the members so that a blocked account fails one member; with the default `wait`, that member waits or parks the run itself, after the others have ended.
With `min: 0` the step neither fails nor waits, and the steps after it read `into`.

How many members run at once follows from `max_concurrent` of their accounts: a member without a free slot queues ([scheduler.md](scheduler.md#accounts-quotas-and-limits)).

The step journals `parallel_ended` once all members have ended.
A resumed run never runs a finished member again; it continues an interrupted one in its session.
`dop plan` lists the step and then each member; `dop diagram` draws it as one box that names the members.

## Pools and waves

A workflow whose entry flow reaches a `pool` step, directly or through a subflow, is a wave workflow.
`dop run` runs it as one wave run on a wave lane, and each pool starts one unit run per unit, which lands on the wave lane ([scheduler.md](scheduler.md#waves) draws it).
A workflow without a pool runs one run per unit, as the scheduler does.

```yaml
scheduler:
  land: land
modules:
  prepare: { type: exec, cmd: "make prepare", outputs: [prep.note] }
  implement: { type: agent, prompt: prompts/implement.md }
  finish: { type: exec, cmd: "make finish WAVE={{wave.id}} LANDED={{build-lanes.landed}}" }
  merge: { type: exec, access: base-write, lock: base, cmd: "git -C {{base.dir}} merge --ff-only {{lane.branch}}" }
flows:
  build:
    - use: prepare
    - { id: build-lanes, type: pool, items: wave.units, concurrency: 3, run: unit }
    - use: finish
  unit:
    - use: implement
  land:
    - use: merge
```

A pool step's keys:

- `id`: the pool's name, required; its outputs are named after it.
- `items`: the units the pool runs, required: `wave.units` runs the wave's own units, and the name of a declared output, such as `fix.created`, runs the tasks it lists ([Pool items](#pool-items)).
- `concurrency`: how many unit runs it runs at once (default 1), capped by the accounts' combined `max_concurrent`.
- `run`: the flow each unit run walks before the land flow.
- `land_per`: `unit` (default) lands a unit of several tasks once after its last pass, `task` lands it after each pass, a package ([Units of several tasks](#units-of-several-tasks)).
- `split`: the module that splits a unit of several tasks into packages before its first pass ([Packages](#packages)); without it every task is a package.
- `order`: `critical-path` (default) or `board`, the order the pool starts the units that may start now ([Scheduler](scheduler.md#waves)); `dop validate` refuses any other value, and a step that is no pool takes none.
- `intake`: `fixed` (default) or `live`, whether the pool also takes in what the intake admits while it runs ([Live intake](#live-intake)).
- `when`: as on any step.

### Units of several tasks

`units.by: parent` and `units.by: label` ([tasks.md](tasks.md#units)) group several tasks into one unit, and a wave runs such a unit.
The unit run walks the pool's flow once per pass, in dependency order, on one unit lane; a pass runs one **package**, which is one task unless the pool's `split` joined several ([Packages](#packages)).
The land flow then lands the unit on the wave lane.

```mermaid
flowchart LR
    CUT["cut the unit lane from the wave lane"] --> T1["pool flow for T1"]
    T1 --> T2["pool flow for T2"]
    T2 --> T3["pool flow for T3"]
    T3 -->|"land once"| WL[("wave lane")]
    T2 -.->|"fails or parks"| STOP["unit stops: T3 does not start, nothing lands, the lane stays"]
```

- In a pass, `{{task.*}}` and `$DOP_TASK_ID` are the pass's task (its lead, in a package of several tasks), and `{{unit.id}}` and `{{unit.tasks}}` the unit's ID and the IDs of all its tasks in pass order.
  A unit of one task has `{{unit.id}}` equal to its task's ID and `{{unit.tasks}}` holding that one ID.
  `{{unit.details}}` lists every task of the unit as `{id, title, description, notes, kind, tier, labels, paths, dependencies, criteria, dod, flow}`. `notes` is the task's `meta["notes"]` as the provider gives it (a string or a list), and an empty string for a provider without notes.
- A task depends on another task of its unit through the pass order: `dependencies` among the unit's tasks order the passes, and a cycle among them is refused: the wave does not start, or the pool fails, before any task of the unit runs.
  A dependency on a task outside the unit follows the start rule ([tasks.md](tasks.md#start-rules)), as it does for a unit of one task.
- Every pass starts its tasks (`start`) and, once it ended ok, writes `success` for each; the wave's own landing applies `landed` to every task that reached the wave lane.
- `land_per: unit` runs the land flow once, after the last pass; its `{{task.*}}` is the last pass's task.
  The `landed` outputs name the unit when it landed.
- `land_per: task` runs the land flow after each pass, so each package lands on the wave lane before the next one starts, and a stop costs at most one package.
  A unit that stops after some passes landed does not land as a unit: `<pool id>.not_landed` names it, and the wave's landing still moves the tasks that landed to `done`.
- A pass that fails, exhausts a loop or parks stops the unit: every task of its package gets its `failure`, `exhausted` or `parked` transition, the unit's later packages do not start and stay as they were on the board, the unit does not land, and its lane stays.
  The tasks of earlier passes, which ended ok, keep `success`.
- A later wave, or a later run of the unit, takes the unit's tasks the intake admits again, in a unit run of its own on the same lane, so it continues on the kept lane, without commits of other work ([scheduler.md](scheduler.md#kept-unit-lanes)), and splits those tasks anew.
  A task of the unit that an earlier unit run passed counts as met for a dependency on it, while its board status has not reached `done` yet.
- An experiment picks its arm per task ([policy.md](policy.md#experiments)): each pass walks the flow of its own tasks' arm, and a package holds tasks of one arm.
- Scheduler mode, `dop run` on a workflow without a pool, refuses `units.by` other than `task`, attached or with `--detach`.

### Packages

A pool's `split: <module>` runs a module that splits the tasks of a unit into packages.
A package is the tasks that run as one pass: one plan, one test and implementation round, one gate, one review, one commit.
Which tasks to join is the module's prompt, the workflow's choice; the engine checks the answer.

```yaml
modules:
  unit-split:
    type: agent
    requires: "llm(review:standard)"
    access: read-only
    session: fresh
    prompt: prompts/unit-split.md
    outputs: [unit.packages]
flows:
  build:
    - { id: lanes, type: pool, items: wave.units, split: unit-split, run: unit }
```

- The module declares the required output `unit.packages` and no `task.park`; `dop validate` refuses any other module.
- A unit run of two or more tasks runs it once, as the node `<pool's flow>/split` on the unit lane as it stands, before its first pass and before any task starts.
  A unit of one task, and a pool without `split`, run no split: every task is a package.
- It reads the unit as `{{unit.details}}` and `{{unit.tasks}}` ([Units of several tasks](#units-of-several-tasks)).
- It delivers `unit.packages`:

  ```json
  {
    "packages": [
      {"tasks": ["T-1", "T-2"], "reason": "both change src/x.py"},
      {"tasks": ["T-3"], "reason": "wide change"}
    ],
    "left_out": [{"task": "T-4", "reason": "which API is meant?", "kind": "question"}]
  }
  ```

  `packages` run in the order given, each with its tasks in the order the pass works them; the first task of a package is its lead.
  `left_out` (default empty) names the tasks that need a person first, each with a `reason` and a park `kind` (default `question`).
- No flow of a workflow with a `split` has a step `split`, because the split runs as the node `<pool's flow>/split`.
- The engine refuses a split that names a task outside the unit, names a task twice, leaves a task of the unit unnamed (a task is left out only by naming it in `left_out`), holds no package, puts a task before a task of the unit it depends on, leaves out a task that a remaining task depends on, or mixes tiers or experiment arms in one package (tasks agree on their arms when each has the same flow and the same arm in every enabled experiment).
  The unit run fails before any task starts, with the reason as its error, and the board keeps the tasks as they were.
- The unit run journals the plan as `unit_planned`, and a resumed unit run keeps it ([runs.md](runs.md#the-journal)); the split does not run again.
- A task in `left_out` gets the `parked` transition ([tasks.md](tasks.md#parking-a-task)) with the reason and kind before the first pass, and the other packages run without it.

In a pass over several tasks:

- `{{task.*}}`, `{{task.tier}}`, `$DOP_TASK_ID` and the experiment arm are the lead's, and hold for the whole package because the engine refuses a package that mixes tiers or arms.
- `{{package.id}}` is the lead's ID, `{{package.tasks}}` the IDs in order, `{{package.ids}}` the same comma-separated, `{{package.details}}` the entries of `{{unit.details}}` for the package, and `$DOP_TASK_IDS` the IDs comma-separated.
  A pass over one task has the same keys with that one task, and a wave step has none.
- The commit module names every task of the package in its trailer, such as `task={{package.ids}}` in `Dopflow: $task | $run`; `dop audit` reads the list.
- A review reports `review.criteria` items with the task they belong to (`{"task": "T-1", "kind": "ac", "index": 1, "met": true}`), because `index` is unique within one task.
  In a package of several tasks an item counts only for the task it names ([tasks.md](tasks.md#criteria)).
- Sessions, edge rounds, `history` and snapshots are held per package under the lead's ID.
  `dop reset` of any task of the package starts its rounds again.
- A `task.park` stops the pass and parks every task of the package, and the unit stops ([tasks.md](tasks.md#parking-a-task)).

### Live intake

A pool over `wave.units` with `intake: live` goes on loading from the board while it runs: set a task ready with the labels the intake requires, and the running wave takes it.

```yaml
- { id: build-lanes, type: pool, items: wave.units, intake: live, concurrency: 3, run: unit }
```

```mermaid
flowchart LR
    B["board"] -->|"intake admits"| W["waiting units"]
    W -->|"free lane"| R["unit run"]
    R -->|"landed"| L["wave lane"]
    R -->|"parked, failed"| E["ended units"]
    E -->|"you answer and set the task ready"| B
```

The pool reads the board after each unit run that ends, once a minute while a lane is free, and before it ends.
It takes in:

- a unit it does not hold;
- the new tasks of a unit that landed, in a further unit run of that unit;
- a unit that ended without landing, once the intake admits the task it stopped at again, and then the units that depend on it.

What stays out:

- The later tasks of a stopped unit wait for the task it stopped at, also when the board still shows them ready.
- A failed task that its `failure` transition leaves ready does not run again by itself; `dop wave refresh` takes it.
- New tasks of a unit that waits or runs wait until that unit has ended.
- A unit you removed with `dop wave drop` comes back only through `dop wave add`.
- A task that becomes ready after the pool ended waits for the next wave.

The pool stays open as long as new work arrives, and the wave lands only after it ends: `dop stop` ends the loading ([runs.md](runs.md#dop-stop)).

`dop run --intake-mode live|fixed` and `dop resume --intake-mode live|fixed` replace `intake` for that run.
A resume keeps the mode the pool started with unless the option is given again.
A wave started with `--only` is always `fixed`.
A pool whose `items` is a declared output takes no `intake: live`, which fails validation.

### Pool items

A pool's `items` names where its units come from:

- `wave.units`: the units the intake admitted when the wave started.
- `<step>.<output>`: a declared output that a wave step before the pool delivers and that holds a list of task IDs: a module's output, a `file-tasks` step's `into`, or an earlier pool's `<pool id>.landed` or `<pool id>.not_landed`.
  `dop validate` refuses any other `items`, such as an expression, an output that only a later step delivers, or an undeclared name.

When the pool starts, it reads each task again through the task provider and checks it with the intake ([tasks.md](tasks.md#intake)), `wave.units` included.
The board's state decides, never the output that named the task: a task in `todo`, one lacking a label `intake.labels` requires, or one an earlier unit run moved out of `ready`, stays out of the pool, and so does an ID the board does not hold.
A board that cannot be read, such as a failing board command, fails the pool instead of keeping its task out.
The admitted tasks form units by `units.by`, in the order the output lists them; an ID listed twice runs once.
The wave journal's `pool_started` records the pool's `items`, its units and every task it keeps out, with the reason ([runs.md](runs.md#the-journal)).

An empty list starts no unit run, and the pool ends ok with empty `<pool id>.landed` and `<pool id>.not_landed`.
A value that is no list of task IDs fails the pool, and with it the wave run.
So does an output no step delivered, such as one whose step a `when:` skipped; give the pool the same `when:` as that step.
`examples/build.yaml` runs `file-fixes` in every wave and skips `fix-lanes` when it created no task:

```yaml
    - id: file-fixes
      type: file-tasks
      from: fix.tasks
      into: fix.created
      labels: ["fix", "wave:{{wave.id}}"]
    - id: fix-lanes
      type: pool
      when: "fix.created"
      concurrency: 3
      items: "fix.created"
      run: task-steps
```

### What each side of a wave reads

- A wave step, one of the entry flow outside a pool's flow or of the land flow in the wave run, reads `{{wave.id}}` (the wave run's id), `{{wave.units}}` (the wave's unit IDs), `{{wave.land_branch}}` (the rendered `scheduler.land_branch`, empty when unset), `run.*`, the outputs of the wave steps before it and each finished pool's outputs; its `{{task.*}}` is empty and `$DOP_TASK_ID` holds the wave id.
- `{{wave.landed_tasks}}` in a wave step: the tasks that landed on the wave lane so far, a JSON list of `{"id", "title", "description", "criteria", "rulings"}` read from the task provider when a template names it (`rulings` holds the paragraphs of the task's notes, `meta["notes"]` as a string or a list of notes, that start with `Ruling`, `Operator` or `Author ruling`, case-sensitive, and nothing else of the notes, `[]` for a provider without notes; `[]` before the first landing, the `id` alone for a task the provider cannot read); empty in a unit run.
- The land flow runs on both sides, once for each landing unit run and once for the wave: a prompt file that only the land flow runs reads `{{task.*}}`, `{{unit.*}}` and the outputs of the unit's nodes such as `{{plan.brief}}`, and all of them are empty when the wave itself lands.
- A unit run reads its pass's task as `{{task.*}}`, its package as `{{package.*}}`, its unit as `{{unit.id}}`, `{{unit.tasks}}` and `{{unit.details}}`, `{{wave.id}}`, `{{wave.units}}` and `{{wave.land_branch}}`, and the outputs of the wave steps that ended before its pool, under their keys.
- After a pool ends, `<pool id>.landed` and `<pool id>.not_landed` hold the unit IDs that landed on the wave lane and those that did not, such as `when: "build-lanes.not_landed"` or `{{build-lanes.landed}}`.

`dop validate` refuses, in a wave workflow:

- `task.*`, `unit.*`, `leaf.*` and `package.*` read outside a pool's flow: in a wave step's `when:`, edge condition, `items`, or a `file-tasks` step's `from` or `labels`, in the `cmd`, `requires` or `prompt` value of a module a wave step or the land flow runs, or in the prompt file of a module a wave step outside the land flow runs;
- `task.park` declared by such a module;
- a pool's flow that reads an output only a wave step after the pool delivers (a module's output or a `file-tasks` step's `into`), in the same places, naming that step; a module output that a module of the pool's flow or of the land flow declares too is read from the unit run and passes;
- a pool inside a pool's flow;
- a pool's `items` other than `wave.units` or one output an earlier wave step delivers;
- a pool's `split` that names no module, or a module that does not declare `unit.packages` as a required output or declares `task.park`;
- `scheduler.concurrency`, and a missing `scheduler.land`.

`dop validate` reads the prompt files next to the workflow for these checks, as `dop run` does before a wave's first node: a prompt file that reads what its side of the wave lacks stops `dop run` with the first such read.

## Prompts

A `prompt` or `resume_prompt` value that names an existing file is read from that file.
Any other value is the prompt text itself, of any length.
A relative path starts at the workflow directory, and with `prompt_source: lane` at the lane worktree first.
The workflow directory is that of the file being run.
With `extends`, a path that names no file there is looked up in the directory of each base in turn, whichever file states the prompt ([Extending a workflow](#extending-a-workflow)).
A lane that a node removed or left unreadable is skipped, so the path starts at the workflow directory.
A prompt file in the lane that cannot be examined or read as UTF-8 gives way to a readable UTF-8 file of that path in the workflow directory or the directory of a base.
A prompt file that cannot be read and has no such replacement fails the node with an error that names the path and the cause.
A path may name environment variables ([Environment variables](#environment-variables)).
A value without a placeholder is the author's, so it names a file anywhere, also by an absolute path or one with `..`.
A value with a placeholder may hold task text, so it names only a file that lies, with `..` and links resolved, in one of these places:

- the workflow directory, the directory of a base, or the lane worktree with `prompt_source: lane`;
- the folder that the literal text before the first placeholder names, such as `../shared` in `../shared/split-{{unit.id}}.md`.

Every other rendered value is the prompt text, also one that names a path dopflow cannot examine, such as one below a directory without access.
With `prompt_source: lane`, two cases count as a prompt file that cannot be read instead: the folder that the literal text before the first placeholder names lies in the lane and cannot be entered, or the value names a path inside the lane that cannot be examined and its placeholders put no whitespace into it.
A link that loops is such a path, with or without a placeholder.
A file of the workflow directory that the lane does not hold has no replacement from a base: it fails the node when it cannot be read.
The rendered prompt may be of any size the runner accepts.
Linux caps one argument of a process at 128 KiB, so the `claude` and `agy` adapters pass a prompt of 131072 bytes or more on stdin: `claude -p` reads it as is, and `agy` reads it as one `--input-format stream-json` user message.
A runner adapter that cannot pass such a prompt fails the node with an error that names the prompt's size.
A module's prompt file is read from the workflow directory, which no node's agent writes, so an agent cannot change the instructions of a later node.
`prompt_source: lane` on a module reads the lane worktree first, for a task that changes the prompts themselves.
`dop plan` shows the source per module.
A wave reads the files of the workflow directory as they were at its start until [`dop wave update --prompts`](runs.md#taking-a-changed-policy-or-prompt) takes their new state.

A module may name a second template, `resume_prompt`, for a session that continues:

```yaml
modules:
  implement:
    type: agent
    prompt: prompts/implement.md
    resume_prompt: prompts/implement-again.md   # "Judge {{review.findings}}, then fix them. Task text: {{attempt.full_prompt}}"
```

The engine sends `resume_prompt` in place of `prompt` only when all of these hold:

- the module has a `resume_prompt`;
- the node runs again with `session: resume`, from the `goto` edge that sent the flow back or else from the module;
- the node's session id is resumed on the account it started on.

Every other start sends the full `prompt`: a first attempt, a takeover or restart on another account (including one after an account limit), and the fresh session after the runner no longer knows the session id (`resume_failed`).
The prompt file of each start holds what that start sent, and `node_started` journals `prompt_kind: resume` for a follow-up.
`dop resume` of a run interrupted in the middle of a node sends again what the interrupted attempt had been sent: the follow-up after a follow-up, the full prompt after a full one.
A module without a `resume_prompt` sends `prompt` every time.

`resume_prompt` reads the same context as `prompt` ([Placeholders](#placeholders)).
`{{<key>}}` already holds the newest round of an output alone, such as `{{review.findings}}` for the findings of the last review round, so a follow-up that omits `history` carries no earlier round.
`{{attempt.full_prompt}}` is the absolute path of the prompt file the node last sent in full for this task in this run, empty before its first start.
A session that a runner compacted reads its task text again from that file.
`dop validate` checks `resume_prompt` as it checks `prompt`, and a changed `resume_prompt` or its file shows as a configuration change when the run resumes ([runs.md](runs.md)).

## Placeholders

Prompts and `exec` commands are templates.
In `exec` commands every `{{placeholder}}` is shell-quoted automatically.
Don't wrap placeholders in quotes yourself (`echo {{task.title}}`, not `echo '{{task.title}}'`).

Templates reach the task as `{{task.*}}` (`id`, `title`, `tier`, `description`, `criteria`, `dod`, …), its unit as `{{unit.id}}` and `{{unit.tasks}}` (the task IDs of the unit; one for a unit of one task), and its package as `{{package.*}}` ([Packages](#packages)).
Agent sessions and exec nodes get the run id as `$DOP_RUN_ID` (a `dop` started with it counts its limits within its own process, [policy.md](policy.md#limits-across-runs)), the task id as `$DOP_TASK_ID`, and the IDs of the tasks of their package, comma-separated, as `$DOP_TASK_IDS`, and agent sessions also get `$DOP_SOCKET` for `dop board` ([tasks.md](tasks.md#agent-board-channel)).
Exec nodes also get `$DOP_EXEC_META_FILE`, a path inside `$TMPDIR` where an external runner may report what the command cost on remote compute ([Runner cost](#runner-cost)).
They also get `$TMPDIR`, a private directory for each node attempt under the OS temp directory (`<tempdir>/dopflow/<run-id>/<flow>_<node>-<attempt>`), outside the repository and workspace tree, created before the node starts and removed when it ends.
Parallel lanes never share scratch files in `/tmp`, and tools run inside `$TMPDIR` do not walk up into the repository.
It changes only the environment of the processes dopflow starts; the operator's shell is untouched.
In a wave workflow, `{{wave.id}}`, `{{wave.units}}` and `{{wave.land_branch}}` name the wave, a wave step also reads `{{wave.landed_tasks}}`, and it has no task ([Pools and waves](#pools-and-waves)).

A prompt or command can also read:

- `{{<key>}}`: the latest value of any declared output an earlier node in the run delivered, such as `{{review.findings}}` or `{{security.findings}}`.
- `{{history.<key>}}`: every attempt's value of that output, such as `{{history.review.findings}}` for the findings of every earlier review attempt.
- `{{failure.node}}` and `{{failure.error}}`: the failed node and its error, for the node an `on_fail` edge leads to; empty otherwise.
- `{{failure.quoted}}`: `{{failure.error}}` as a Markdown code block between `~` fences, longer than any run of `~` in the error, so the error cannot end the block; an empty block without a failure.
  A prompt takes this one: `{{failure.error}}` between fences of its own ends them at a line of `~`.
- `{{diff.files}}`, `{{diff.lines}}` and `{{diff.touches_tests}}`: the lane's diff against its base ([Top-level keys](#top-level-keys)).
- `{{attempt.previous_findings}}`: the findings output its own node's previous attempt in this run delivered, `[]` on the first attempt.
  A failed attempt that a [wave resume](runs.md#wave-resume) runs again is passed over.
- `{{attempt.full_prompt}}`: the absolute path of the prompt file its own node last sent in full for this task in this run, empty before the first start ([Prompts](#prompts)).
- `{{attempt.ref}}`, `{{attempt.node}}` and `{{attempt.number}}`: its own attempt ([runs.md](runs.md)).
- `{{attempt.start_head}}`: the lane's HEAD when its own node first started since it last completed in this run, empty when the workspace provider resolves none.
  An attempt that a resume repeats, or that follows a failed one, reads the HEAD from before the earlier try, so a command can tell what moved although dopflow died before journaling the end of the command that moved it.
  A node that had not ended when its unit lane was removed reads it from the new lane ([scheduler.md](scheduler.md#a-removed-lane)).
- `{{base.ref}}`: the base the lane was cut from, to diff against (`--base-ref`; `HEAD` reads as the branch the base checkout is on when the run starts, and a resumed run keeps it).
- `{{base.dir}}`: the base checkout; for a `base-write` node and a land flow command that names it, the checkout that has the run's target branch checked out ([scheduler.md](scheduler.md#the-base-of-a-run)).
- `{{lane.branch}}`: the lane's branch.
- `{{snapshots.<module>}}`: a git ref per earlier attempt of that module, holding the workspace at the end of that attempt.

Only modules a placeholder asks for are snapshotted, under `refs/dop/snapshots/`.
The start of a writing agent node is snapshotted there too, for `--on-harness-switch restart` ([scheduler.md](scheduler.md#restarting-a-node)).
A workspace provider without snapshots leaves the list empty.
After a node that moved the lane onto a new base (a rebase), git-worktree carries each module's last snapshot onto that base (`git merge-tree`) and appends the carried ref.
So a diff against the last snapshot shows the lane's own change and not the base's.

### Runner cost

A runner writes one JSON object to `$DOP_EXEC_META_FILE`, and any runner may: dopflow knows the name of no backend.
The node's event journals it, so [`dop report`](runs.md#dop-report) counts it as runner cost, apart from the agents'.

```json
{"cost_usd": 0.42, "runs": [{"target": "gcp-spot", "backend": "gcp", "run_id": "b-1", "cost_usd": 0.42, "duration_ms": 180000, "command_ms": 150000, "cpus": 8, "memory_gib": 32, "cost_source": "measured"}]}
```

- `cost_usd`: what the node's remote runs cost in total (default: the sum of the costs of `runs`).
- `runs`: one entry per remote run (default: none).
  It only splits `cost_usd` and adds nothing to it: where the costs of `runs` add up to more, the totals keep `cost_usd` and the target lines show the runs as reported.

The keys of an entry:

- `target`: where it ran, which `dop report` groups by; required.
- `backend` and `run_id`: names the runner knows the target and the run by.
- `cost_usd`: what the run cost (default: unknown).
- `duration_ms`: how long the run took, which `dop report` shows as minutes (default: unknown).
- `command_ms`, `cpus` and `memory_gib`: journaled for readers of the journal.
- `cost_source`: `measured` or `estimated` (default `measured`); any other value counts as `estimated`.

The command writes the file, so dopflow trusts no more of it than this, and nothing in it fails the node:

- A file over 1000000 bytes, one that is no JSON object, or a symbolic link in its place reports nothing.
- An entry is left out when it is no object, has no `target`, holds a name that is no string of 1 to 200 characters, or a number that is negative, above 10<sup>12</sup> or not finite; a `cost_usd` of the file that is such a number counts as absent.
- The first 500 entries that remain are kept.
  Without `cost_usd`, the total is the sum over all of them, those past the 500th included.
- Leaving an entry out drops its target and minutes, and what it marks as `estimated` stays estimated, as far as the total holds it.
- An unprintable character in a name, such as a terminal escape, is journaled as its escape sequence.

The file is read when the command ends and when the node is cancelled, so what a command had written by then is journaled either way.
Each call of a command that `retry_on_exit` runs again gets a file of its own, and their reports add up: a runner reports what that call ran, without the calls before it.
A run whose `run_id` an earlier call of the same attempt already reported counts once (its cost is taken off the later call's `cost_usd`), and each call's estimated part is settled against and capped at that call's own `cost_usd` before the calls are summed.
A runner that writes the file as its remote runs finish keeps their cost through a cancel.
What a runner writes on `SIGTERM` is journaled only while the shell of `cmd` still waits for it, as with `exec <runner> …`: once that shell has exited, dopflow kills what is left ([Node processes](runs.md#node-processes)).

### Deprecated names

The older names `{{leaf.*}}` and `{{unit.<task key>}}` (`{{unit.title}}`; only `{{unit.id}}` and `{{unit.tasks}}` are the unit's own), `llm(unit:…)`, the route key and `applies_to` `unit:<tier>`, `assign_by: hash(unit.id)`, the output `review.has_fix_leaves` (now `review.has_fix_tasks`) and `$DOP_UNIT_ID` still work.
A run journals a `deprecated_term` event once per old name it meets, and `dop run` prints it as a warning.
dopflow never rewrites policy.yaml.

## Outputs

A node that declares `outputs` must deliver every required key.
A missing or invalid one fails the node; for `review.findings`, invalid means not a list of `{file, line, severity, body}` (each finding also accepts an optional `actionable` boolean, default `true`, and an optional `id`, see [Finding ids and verdicts](#finding-ids-and-verdicts)).
An explicit `[]` is a clean review.

The session delivers each key as `<key>.json` in `$DOP_OUTPUT_DIR`.
The simplest way is `"$DOP_BIN" output <key> <json>` (or `-` to read the JSON from stdin), which rejects an undeclared key or an invalid value at once.
`--text` takes the value as plain text and delivers it as a JSON string, so a prompt can ask for a multi-line text as a here-document without JSON quoting: `"$DOP_BIN" output <key> --text - <<'EOF'`.
Trailing newlines of a text read from stdin are dropped.
When no such file exists, the last fenced JSON block of the node's text counts instead; when any exists, only files count.
The journal names the channel (`output_channel`).

The outputs belong to the session that delivers them.
A session continued under its own session id keeps what it delivered, after an account limit or a resumed run.
A session that replaces another one starts with nothing delivered: a takeover, a restart, or the fresh session after the runner no longer knows the session id (`resume_failed`), and also a node that starts again without a recorded session id.
It must deliver every required output itself.

An output entry `{name: implement.summary, optional: true}` declares an optional output ([ADR-0003](../adr/0003-optional-outputs.md)); a plain name stays required.
A missing optional output leaves the node ok.
The journal lists it under `absent`, and the history records it as `{attempt, node, absent: true}` without a value, so it stays apart from an explicit empty value.
A present but invalid optional output fails the node like a required one.
An optional output never steers: a workflow whose `when:`, pool `items:`, edge condition or `on_findings` loop (its stop and stagnation check) reads one fails validation, naming the output.
`dop plan` lists each node's outputs with optional ones marked `(optional)`, and `dop diagram` names them under the node.

An output entry may also carry `enum`, the closed set of strings the output takes:

```yaml
modules:
  diagnose:
    type: agent
    prompt: prompts/diagnose.md
    outputs:
      - {name: diagnosis.verdict, enum: [fix, escalate, abort]}
```

- `enum`: a non-empty list of strings (default none: any JSON value).
  An output with a shape of its own (`<module>.findings`, `<module>.verdicts`, `review.criteria`, `commit.message`, `task.park`, `unit.packages`) takes no enum.
- `declared.json` gives the output the schema `{"type": "string", "enum": [...]}`.
- A delivered value outside the enum fails the node, whether it comes from `dop output`, a file or the fenced JSON block; `dop output` rejects it at once.
- A `when:` or edge condition that compares the output with `==` or `!=` to a quoted literal outside the enum fails validation, naming the flow, step, output, literal and allowed values: `diagnosis.verdict == 'escalte'` is an error.

### Recorded outputs and experiment arms

A workflow knows measurements dopflow does not, such as how many files a plan names.
An output entry with `record: true` marks such a measurement, and `dop report --json` lists the task's latest value of it under `records` ([runs.md](runs.md#dop-report)):

```yaml
modules:
  plan:
    type: agent
    prompt: prompts/plan.md
    outputs:
      - {name: plan.files, record: true}
```

- `record`: a boolean (default `false`); it combines with `optional` and `enum`.
- The engine moves the value into the journal and gives it no other meaning: a recorded output steers nothing it would not steer without `record`.
- `run_started` journals the workflow's recorded outputs as `recorded_outputs`.
- A task that never delivered a recorded output lists it as `null`, never as `0`.

A declared output named `experiment.<name>` is the task's arm in experiment `<name>`.
A workflow picks the arm itself with it, so it can compare two ways of running a flow, not only two accounts:

```yaml
modules:
  pick-arm:
    type: exec
    cmd: printf '{"experiment.plan": "reviewed"}'
    outputs:
      - {name: experiment.plan, enum: [as-written, reviewed]}
```

- `dop report --json` lists each task's arms under `experiments`, `{<name>: <arm>}`: the arms the policy assigns ([policy.md](policy.md#experiments)) and the latest value of each `experiment.<name>` output, so a task can be in several experiments.
- A policy experiment and an `experiment.<name>` output of the same name fail `dop validate --policy`: a task has one arm per experiment.
- A recorded output and an `experiment.<name>` output count as read: `dop validate` does not warn that nothing reads them.

### Reading outputs

Every declared output is readable by its key once a node has delivered it: `{{<key>}}` in prompts, `exec` commands and board comments, and `<key>` in `when:` and edge conditions.
When a node runs more than once, the latest attempt's value wins, and `{{history.<key>}}` keeps every attempt.
An optional output the latest attempt left out reads as not delivered, even when an earlier attempt delivered it; a resumed run replays the same values.

A declared output that no node has delivered yet behaves differently in templates and in conditions:

- In a template it renders as the empty string.
- In a `when:` or edge condition it fails the flow, with an error naming the step or edge and the output, because a branch never acts on a value no node produced (P3 in [ADR-0001](../adr/0001-architecture.md)).
  For an `on_fail` condition the error also holds the failed node's own error.
  `and` and `or` evaluate left to right and stop once the result is decided, so a guard keeps a conditional producer's output from being read: `when: "'hard' in task.labels and diagnosis.verdict == 'escalate'"`.

A name that is no declared output, such as a missing task field under `task.meta`, renders as the empty string in a template and reads as `none` in a condition.

An output name is dot-separated identifiers (letters, digits, `_`, `-`), such as `diagnosis.verdict`.
Its first part must not be one of the engine's own context names: `task`, `unit`, `leaf`, `run`, `runs`, `base`, `lane`, `attempt`, `diff`, `failure`, `history`, `snapshots`, `milestone`, `output`, `outputs`, `transition` and `wave`.
The exceptions are the outputs the engine defines: `task.park`, and `diff.files`, `diff.lines` and `diff.touches_tests`, which a node delivers for a workspace provider without `diff_stats`.
No declared output may sit inside another: `foo` beside `foo.bar` fails validation, whichever modules declare them.
The engine's own values win over a delivered output, so `{{task.id}}` stays the task's id after a node delivers `task.park`.

A review node may also declare `review.criteria`, which checks criteria on the board ([tasks.md](tasks.md)).
Any node may declare `task.park`, which parks the task and ends the run ([tasks.md](tasks.md#parking-a-task)).

## Edges and loops

`on_fail` and `on_findings` on a step are bounded edges.
A module step takes both; `on_findings` needs the module to declare a findings output (`<module>.findings`), since no other module delivers findings.
Each sets exactly one of `goto: <step>` (a step in the same flow) and `call: <module or flow>`, and `max` (at least 1), how often the edge may be taken.
An attempt number is the index of a node's execution within one run, used by replay, per-attempt files and snapshot refs.
A round count belongs to `(task, node, edge kind)` across runs: with `rounds.across_runs: keep` (the default), a new run starts each edge's round count at the cumulative count the task's latest earlier run reached, so `max` holds over a new `dop run`.
When the earlier run's commits are no longer in the lane, the run warns, journals `work_discarded` and counts from 1 again; `dop reset <task>` starts a task's rounds from 1 on purpose ([runs.md](runs.md#dop-reset)).
Further keys:

- `then: <step>`: where the flow continues once the edge's target ends ok.
  With `call`, the target is the called module or flow; without `then`, the step that took the edge runs again.
  A `then` that names a module and no step of the flow runs that module, and the flow goes on after the step that took the edge.
  With `goto`, the target is the step named by `goto`, which has to be a module step for `then` to apply; without `then`, the flow goes on with the step after it.
  A `then` that names a module runs it, and the flow goes on after the `goto` step.
  `dop diagram` draws each `call` edge with a called node of its own and an arrow from it, labelled `then` when `then` is set.
  For a `goto` edge it draws the `then` arrow from the `goto` step, labelled with the edge it belongs to.
- `session`: with `goto`, `resume` makes the target step continue its previous session, and a module with a `resume_prompt` sends that in place of its `prompt` ([Prompts](#prompts)); `fresh` starts a new session.
  It wins over the target module's `session`, which decides for an edge without one.
- `when`: an expression; the edge is taken only when it holds, and a resume keeps the decision ([When a condition is decided](#when-a-condition-is-decided)).
- `park: true`: on an `on_fail` edge with `call`, the run parks on the failing step instead of failing when the called module or flow fails, or when the edge was already taken `max` times ([Parking on a failed step](#parking-on-a-failed-step)).

A review loop is an `on_findings` edge from a review step back to the step that fixes, as in this workflow:

```yaml
name: reviewed
modules:
  implement:
    type: agent
    prompt: "Do {{task.title}}. Open findings: {{review.findings}}"
  review:
    type: agent
    access: read-only
    prompt: "Review the diff against {{base.ref}}."
    outputs: [review.findings]
  commit:
    type: exec
    cmd: git add -A && git commit -m {{task.id}}
flows:
  build:
    - use: implement
    - use: review
      when: diff.files
      on_findings: { goto: implement, max: 3, min_severity: medium, stop_on_stagnation: true }
    - use: commit
```

`dop diagram <workflow.yaml> --format mermaid` draws it with the step's condition on the arrow into `review` and the edge's bound on the dotted arrow:

```mermaid
flowchart LR
    subgraph build["Flow: build"]
        direction LR
        build__implement["implement (agent, worktree-write)"]
        build__review["review (agent, read-only)"]
        build__commit["commit (exec)"]
        build__implement -- "when: diff.files" --> build__review
        build__review --> build__commit
        build__review -. "findings (max 3)" .-> build__implement
    end
```

`review` runs when the lane's diff names a file.
Its blocking findings send the flow back to `implement`, which reads them as `{{review.findings}}`, and the flow then comes to `review` again.
The edge is taken at most 3 times.
It stops earlier when a review has no finding of severity `medium` or higher to act on, or when a review that answers the findings the edge sent back has no fewer of them than the review before.
The flow goes on to `commit` once a review delivers no blocking finding; a loop that ends on stagnation or `max` fails the flow, because `exhausted` is `fail` by default.

After each review attempt that delivers findings, the engine decides the `on_findings` edge in this order:

```mermaid
flowchart TB
    R["review delivers findings"] --> W{"edge when holds<br/>or is unset?"}
    W -->|no| ON["flow goes on"]
    W -->|yes| B{"blocking findings?"}
    B -->|"none: no_blocking"| ON
    B -->|some| S{"stop_on_stagnation, edge sent<br/>the attempt before back and<br/>no fewer than then?"}
    S -->|no| M{"edge taken<br/>max times?"}
    S -->|"yes: stagnation"| X{"loop ends:<br/>exhausted, fail_severity"}
    M -->|"yes: max"| X
    M -->|no| T["take the edge:<br/>goto or call"]
    X -->|"pass, nothing open at fail_severity"| ON
    X -->|"fail, or open at fail_severity"| F["flow fails"]
```

`on_fail` is taken when the step fails.
`on_findings` is taken when the step's review delivers findings, and goes back only for blocking findings: actionable findings (`actionable` is not `false`) with severity at or above `min_severity` (`high > medium > low`, default `low`).
Findings with `actionable: false` do not trigger retries or count toward stagnation, while remaining in `loop_ended` (`open_findings`) and residual board notes.
It ends when the edge was taken `max` times or, with `stop_on_stagnation: true`, on stagnation: an attempt has at least as many blocking findings as the one before.
Stagnation is judged only between two attempts of which the later one answers the findings of the earlier one, that is, when this step's own `on_findings` edge was taken on the attempt before.
An attempt that the edge of another step led to, such as a gate or a second review, takes the edge as long as `max` allows when the edge was not taken on the attempt before it.
The journal's `edge_taken` events decide this, so a resume decides the same.
Stagnation is checked before `max`, so `loop_ended` names `stagnation` when both apply.
A failed attempt that a [wave resume](runs.md#wave-resume) runs again is not the one before: the rerun compares with the attempt ahead of it.
An ended loop fails the flow (`exhausted: fail`, the default) or lets it go on (`exhausted: pass`).
With `fail_severity` (`high`, `medium` or `low`, default unset), a loop that ends on `stagnation` or `max` with `exhausted: pass` still fails the flow as exhausted when at least one actionable finding at or above `fail_severity` remains open.
The journal records the reason (`loop_ended`) and the findings left open, and `dop run` names their count.
A resume that comes to an ended loop again journals a `loop_ended` for the attempt only when the journal lacks one, as after a stop before it, or when the last word on that attempt differs: the reason, the outcome or the residual setting, which an edit of the workflow can change.
`dop run --only --run-id` of a completed run counts attempts from 1 again, and each pass journals its own `loop_ended`.
The later event counts.
An edit can also change which attempt the walk ends the loop on, and so can taking it back.
The resume then journals the end of the attempt it decided last again, once, as soon as it has passed every journaled attempt, so that the journal's standing end is that decision.
This holds for an attempt whose own `on_findings` edge was taken; when another node's edge led to the later attempt, that later attempt's findings stand.
A last attempt without findings then ends with `no_blocking` and nothing open.
`min_severity`, `stop_on_stagnation`, `exhausted` and `fail_severity` belong to `on_findings` only; on `on_fail` they fail validation.

### Parking on a failed step

Use `park` where a failure can have a cause outside the lane, which no repair in the lane reaches, such as uncommitted or host-only state in the base checkout:

```yaml
flows:
  land:
    - use: base-gate
      on_fail: { call: repair-base, then: base-clean, max: 2, park: true }
```

With `park: true`, the run waits on the failed step in two cases, the called module or flow fails or the edge was already taken `max` times, and other failures of the edge fail the flow:

```mermaid
stateDiagram-v2
    [*] --> step: the step runs
    step --> goes_on: ok
    step --> repair: fails
    repair --> step: ok, no then
    repair --> goes_on: ok, continues at then
    repair --> parked: fails
    step --> parked: fails, edge already taken max times
    step --> failed: fails, edge when does not hold
    repair --> failed: ok, then module fails
    parked --> step: dop resume
```

An edge whose `when` does not hold is not taken, so the step's failure fails the flow.
A module that `then` names and that fails after an ok call fails the flow too.
A parked run journals `node_waiting` on the failing step, with `parks_step: true` and the step's and the repair's failure as `reason`.
It ends interrupted: no `run_completed`, no `failure` or `exhausted` transition, and its lane stays.

`dop resume` runs the failed step again, not the repair.
When the step passes, the flow goes on from it.
The step's next attempt follows its [`session`](#modules) as a rerun without a park does: with `resume` it continues the latest attempt's session on that attempt's account.
The same holds for an agent node of the called flow.
As the resume passes the failed step, it takes up every attempt the park left behind, the called flow's included, in the order they started: their accounts count for later [`after` routes](policy.md#conditional-branches-after-and-fallback-accounts-fallback), also when the step passes and the called flow does not run again.
A `session` on a `goto` edge taken after the resume wins over the module's also for the target's first attempt since the resume.
When it fails again, the edge is taken as before and the called flow starts from its first step; rounds taken before the park stay counted, so an edge at its `max` parks the run again at once.

`park` on a `goto` edge or an `on_findings` edge fails validation.

### Finding ids and verdicts

Every finding carries an `id`.
A finding delivered without one gets `F<n>` when the engine journals it, `n` one above the highest `F<n>` the run's journal and the delivered output hold.
The id is unique in the run, and a resumed run, which reads its journal again, keeps the ids it gave.
Prompts render findings as JSON, ids included, so a review that finds the same thing again delivers the finding under its earlier `id`, and `dop report` counts it as the same finding ([runs.md](runs.md#dop-report)).

The node an `on_findings` edge goes back to may answer each finding with an output named `<module>.verdicts`:

```yaml
modules:
  implement:
    type: agent
    prompt: prompts/implement.md
    outputs:
      - implement.verdicts
```

- The value is a list of `{id, verdict, reason}`: `verdict` is `fixed` or `rejected`, and a `rejected` verdict needs a non-empty `reason`.
- A `<module>.verdicts` output is always optional, so a missing one leaves the node ok, and like every optional output it never steers ([ADR-0003](../adr/0003-optional-outputs.md)).
- A verdict whose `id` names no finding of the run fails the node.
- A verdict is what the fixing agent claims: the report shows it next to whether the finding came back in a later round.

## Validation

`dop validate` loads the workflow and checks, among others:

- every base that `extends` names exists, the chain has no cycle, and every variable of an expanded place is set ([Extending a workflow](#extending-a-workflow));
- the entry flow and the `scheduler.land` flow exist, and the land flow is not the entry flow;
- every key is one the format declares;
- every flow has at least one step, step ids are unique per flow (a step without `id` takes its module's name, else its flow's), and every `use`, `run`, `goto`, `call` and `then` names something that exists;
- every `tasks.comments` node is a step or module of the workflow;
- `rounds.across_runs` is `keep` or `reset`, and `resume.on_change` is `warn` or `stop`;
- no optional output steers;
- no `when:` or edge condition compares an enum output to a literal outside its enum;
- every `when:` and edge condition is within the grammar of [Conditions](#conditions);
- a step with `on_findings` runs a module that declares a findings output, and no `subflow` or `pool` step has `on_fail` or `on_findings`;
- with `--policy`, no policy experiment shares its name with an `experiment.<name>` output ([Recorded outputs and experiment arms](#recorded-outputs-and-experiment-arms));
- every output name is well formed, stays out of the engine's reserved context names, and does not sit inside another declared output ([Reading outputs](#reading-outputs)); a `file-tasks` step's `into` counts as an output;
- every `file-tasks` step reads, as `from`, a required output that an earlier step's module declares ([Filing tasks](#filing-tasks));
- every `switch` step names a required enum output in `by` that an earlier step's module declares (with an `enum` in every module that declares it), names only values of that enum in `cases`, covers every enum value through `cases` or `default`, and names only existing flows ([Switching on an enum output](#switching-on-an-enum-output));
- every member of a `parallel` step is an `agent` module with `access: read-only`, listed once, that declares no output of another member, reads none in its `requires` or prompt, and is no other step of the flow; `min` is at most the number of members, and `into` is no output a module declares ([Running modules in parallel](#running-modules-in-parallel));
- a wave workflow reads no task outside a pool's flow, nests no pool, has `scheduler.land` and no `scheduler.concurrency`, its pools read no output of a later wave step, and each pool's `items` is `wave.units` or an output an earlier wave step delivers ([Pools and waves](#pools-and-waves));
- an `on_findings` loop that goes back to an agent module whose prompt does not reference the review's findings output (`{{review.findings}}` or `{{history.review.findings}}`) is an error;
- every name a `when:` or edge condition reads is a context name (`task`, `unit`, `leaf`, `run`, `runs`, `base`, `lane`, `attempt`, `diff`, `failure`, `history`, `snapshots`, `milestone`, `wave`), a declared output, a pool's `<pool id>.landed` or `<pool id>.not_landed`, or `history.<key>` of one; an unknown name such as a typo is an error naming the flow, step and name.
  A pool step's `items:` is checked as [Pool items](#pool-items) says.
- the `cmd` of an `exec` module with `access: read-only` or `worktree-write` (the default) stays inside its worktree ([Commands that leave the worktree](#commands-that-leave-the-worktree)).

It warns about:

- a declared output that no prompt, exec command, `tasks.comments` template, `tasks.transitions` comment, `when`, edge, `switch` or `file-tasks` step reads, unless it is optional, recorded or an `experiment.<name>` output;
- a deprecated output name;
- an unknown `{{...}}` placeholder in a prompt, an exec command, a `file-tasks` label, a `tasks.comments` template (which may also read `output.<key>` of a declared output) or a `tasks.transitions` comment (which may also read `transition.*`); a warning, not an error, because prose may quote template syntax;
- a `when:` or edge condition that reads a declared output directly when no step before it, and no edge looping back to it or before it, runs a module that declares the output.
  A flow run as a subflow, pool or `call:` sees the modules that may run before its caller; the `scheduler.land` flow sees the entry flow's; an edge condition sees its own step's module.
- a `description:` that holds a `{{...}}` placeholder, since a description is never rendered ([Descriptions](#descriptions)).
- a `switch` step's `default` that no enum value can reach because `cases` already covers every value of `by`;
- a flow that is never run: no step of the entry flow or of `scheduler.land` leads to it through a `subflow`, `pool`, `switch` or `call`, and no arm of an enabled experiment in the `--policy` file names it.
With `--policy` it also loads the policy file.

### Commands that leave the worktree

A `read-only` or `worktree-write` node runs in its lane's worktree, and each lane has its own.
`dop validate` reports an error for the `cmd` of such an `exec` module that contains one of these:

- a parent-directory path, `../` or `/..`;
- `..` as a word of its own, such as `cd ..`, `ls ..`, `make -C ..` or `--root=..`;
- a relative path to a runtime directory, `.dopflow/runs` or `.dopflow/worktrees` unless `paths.runs` or `paths.worktrees` of the policy in effect set others inside the repository ([policy.md](policy.md#paths)).

Git revision ranges such as `{{base.ref}}..HEAD`, `"$A".."$B"`, `a..b` and `a...b` are no paths.
A path that starts with `/`, `~`, `$` or a `{{placeholder}}` is not relative.
`base-write` and `lane-push` modules are not checked, so a command that works on `{{base.dir}}` declares `access: base-write`.
The check reads the `cmd` as written, without full-line shell comments; it does not follow scripts the command calls and does not replace the sandbox ([policy.md](policy.md)).

