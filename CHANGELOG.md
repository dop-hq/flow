# Changelog

Release notes for `dopflow` are generated from commit messages (see [CONTRIBUTING.md](CONTRIBUTING.md#commit-form) for the commit format and [AGENTS.md](AGENTS.md) for the present-tense rule).

During `0.x`, minor versions may break the workflow, policy or journal format and the provisional plugin API; every such change is noted here alongside migration guidance.

## [Unreleased]

### Added

- `LaneDiff` gains `not_compared`, the files that a filter converts and the provider cannot compare without it, which `dop diff` names as `filtered, not compared`.
  With `git-worktree` and a filter such as Git LFS or git-crypt, `dop diff` and the `diff.*` figures never add such a file: an untouched one is no change, a new or differing one counts in `diff.files` and `diff.touches_tests` without lines, and one that git cannot tell about, such as after an mtime change, is left out of the figures.
  The `diff.*` figures write no object into the repository, and in a disposable checkout they are those of the lane.
  A node taken back to its start (`--on-harness-switch restart`) leaves the index without stat data, so `dop diff` can name a filtered file there as not compared, and the figures leave out an uncommitted edit of it.
  `CONTRACT_VERSION` is `4.17` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.16` keep loading.
  Migration: none. A workflow that branches on `diff.lines` sees none from a filtered file that is new or not committed or staged.
- `dopflow.plugin` exports `read_only_git`, a git call for reading that starts no program the git configuration names, which `git-worktree` uses for `dop diff` and the `diff.*` figures.
  `CONTRACT_VERSION` is `4.16` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.15` keep loading.
  Migration: none.
- `{{failure.quoted}}` gives the error of a failed node as a code block the error cannot end, and the shipped prompts use it.
  Migration: replace `{{failure.error}}` between fences of a prompt of your own with `{{failure.quoted}}`.
- `WorkspaceProvider` gains the optional `has_lane(lane)`, which says whether a lane exists, and `git-worktree` implements it: the lane is its branch.
  A wave counts a task as held by a kept unit lane only while that lane exists: for a removed one it journals `kept_lane_gone`, warns with the tasks the board does not show as done and leaves their board status as it is.
  `CONTRACT_VERSION` is `4.15` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.14` keep loading.
  A unit run continued on a removed lane starts a node it had not ended over, with a new session and the new lane's state for a restart and `attempt.start_head`, and journals `start_dropped`.
  Migration: none. A run that journaled `kept_lane_gone` or `start_dropped` cannot be read by an older dopflow.
- `dop report` and `dop compare` mark resumed agy attempts of older journals as counted too high: each booked the conversation's tokens and estimated cost again.
  `dop report --json` gains `overcounted_attempts` and, per task, `overcounted`; `dop compare --json` gains `overcounted_attempts`.
  `node_started` gains the optional `adapter_contract`, and a `RunnerAdapter` may declare `resumed_usage_since`.
  `CONTRACT_VERSION` is `4.14` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.13` keep loading.
  Migration: none; journaled figures stay as they are.
- An `exec` command may list its remote runs as `runs` in `$DOP_EXEC_META_FILE`, and `dop report` shows runner cost apart from the agent cost, with runs, minutes and cost per target.
  A cancelled `exec` node journals what its command had reported.
  `dop report` shows a cost that is estimated as a whole as `~$… est.` alone, without `$0.0000 +` before it.
  Node events gain the optional `runs` and `unlisted_estimated_usd`, the journal gains `node_cancelled`, and `dopflow.plugin` exports `NodeCancelledEvent` and `RemoteRun`; `CONTRACT_VERSION` is `4.13` (backwards-compatible minor bump), the bundled adapters declare it, and adapters built against `4.0` to `4.12` keep loading.
  Migration: none, except that a wrapper that symlinks `$DOP_EXEC_META_FILE` must write or copy the file instead (symlinks are no longer followed). A run that journaled `node_cancelled` cannot be read by an older dopflow.
- `dop board search` says how many active tasks it could not read, and `--json` holds them as `active_unread` (`null` when it cannot tell how many).
  `TaskProvider` gains the optional `count_unread_tasks()`, which `backlog-md` implements, and `DoneTasks` gains the optional `searched`.
  `CONTRACT_VERSION` is `4.12` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.11` keep loading.
  Migration: none.
- A step `type: parallel` runs several read-only agent modules at the same time and goes on once all have ended ([ADR-0013](docs/adr/0013-parallel-step.md)).
  `min` says how many must deliver, `into` lists the failed ones, and too few because of a quota wait for the reset and run the failed ones again.
  The journal gains `parallel_ended` and the optional `parallel` of `node_started`; a unit of `dop status --json` gains the optional `members`.
  `StepRead` gains `modules` and `min`, and `CONTRACT_VERSION` is `4.11` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.10` keep loading.
  Migration: none; a workflow without the step runs as before. A run that journaled the step cannot be read by an older dopflow.
- An `agent` module takes `on_blocked: fail`: when a quota blocks every account of its route, or its session ends on the account limit, the node fails at once and the step's `on_fail` edge decides, instead of the wait that may park the run.
  Migration: none; the default `wait` is what every module does today.
- `dop board search <words>` and `dop board show <id>` let a running node, read-only ones included, read the board through the task provider.
  `TaskProvider` gains the optional `list_done_tasks()`, which returns the new `DoneTasks` and which `backlog-md` and `yaml` implement, and `CONTRACT_VERSION` is `4.9` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.8` keep loading.
  Migration: none.
- A note paragraph that starts with `Author ruling` is a ruling, like one that starts with `Ruling` or `Operator`.
  Migration: none.
- `dop status` shows the node of a unit that waits for the quota of an account, the reason and when the wait ends, and `dop status --json` gains the optional `quota_wait` of such a unit.
  Migration: none; the key is added to the rows.
- The unit rows of `dop status --json` hold the `account`, `harness`, `model` and `effort` of the current attempt.
  Migration: none; the keys are added to the rows.
- `dop plan` and `dop run` take `--intake <field>=<value>` and `<field>!=<value>`, repeatable and comma-separated, which narrow the workflow's `intake:` by task fields and task metadata, with shell completion.
  `run_started` journals them as `intake_filters`, and a continued run keeps them.
  `RunStartedEvent` gains `intake_filters` and `CONTRACT_VERSION` is `4.8` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.7` keep loading.
  Migration: none.
- `dop session outline <run_id>` prints every attempt of a run, agent and exec steps alike, as one JSON outline of Input, Session and Output.
  The `dop init` manifest and `examples/yard-tui.toml` open it on the key `L` of the Scheduler and Runs views.
  Migration: add the action to an existing manifest.
- Shell completion suggests task ids, waiting pool units, run ids, harnesses, `--prefer` values and `--route` parts, and `dop --install-completion` detects bash, zsh, fish and PowerShell.
  `dopflow` requires `typer>=0.26`.
  Migration: run `dop --install-completion` again to replace an installed bash or zsh script; until then an installed zsh script completes file names only.
- `dop diff <run_id>` shows what a run has changed: its lane against the base of the run, or its landed commit.
  The `dop init` manifest and `examples/yard-tui.toml` open it on the key `D` of the Scheduler view.
  Migration: add the action to an existing manifest.
- `WorkspaceProvider` gains the optional methods `lane_diff(lane, base_commit, base_name)` and `commit_diff(commit)`, and `dopflow.plugin` exports `LaneDiff` and `FileChange`.
  `CONTRACT_VERSION` is `4.7` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `4.0` to `4.6` keep loading.
- A workflow file may name a base with `extends` and state only what differs: mappings merge key by key, every other value replaces the base's.
  A run journals the merged workflow (`workflow_file.extends` names the bases) and resumes on it.
  `dop resume` finds such a run by the workflow file it started from, takes its name and pool from the journaled workflow, continues a wave run and then the runs outside a wave, and names each run of the file it left unfinished.
  No command continues a run whose task another run of the file completed after it started, and `dop resume` holds a run outside a wave while an unfinished wave run of the file has a unit run that holds its task.
  Migration: none; a workflow without `extends` loads as before, apart from the variable expansion below.
- `max_concurrent` of an account and the counts under `locks` hold across every `dop` process of a machine, through one locked file per slot under `$XDG_STATE_HOME/dopflow/slots`, and `dop status` lists the slots in use by all runs.
  `lock_waiting` and `lock_acquired` take the `kind` `account`, `dop status --json` gains `slots` and `accounts[].shared`, and the steps of a run get `DOP_RUN_ID`.
  Migration: none; runs started side by side wait for each other where their counts were kept apart.

### Breaking

- A route waits for a busy preferred account: `on_busy` (`wait` or `fallback`) in `policy:`, on a route and on an `after` branch says what a route does while a preferred account with quota left is at `max_concurrent`, and defaults to `wait`.
  A route used to go on to the next account and to `fallback`; now a less preferred account takes over only when the preferred ones are blocked by their quota or a cooldown.
  `--on-busy` on `dop run`, `dop resume` and `dop plan` replaces it for one run, and `run_started` journals it in `route_override`.
  Migration: set `policy.on_busy: fallback` to keep spilling over to free accounts. An older dopflow refuses a policy with `on_busy`, and cannot read the `run_started` of a run started with `--on-busy`.
- `tasks.options.board` and prompt paths expand `$NAME` and `${NAME}` from the environment, and an unset variable is an error.
  A prompt value with whitespace outside its placeholders is text and is not expanded.
  Migration: rename a board or prompt file whose path holds a literal `$` followed by a letter, `_` or `{`.

- `dop reset` reads the workflow's task board to resolve the id, so it needs the workflow file.
  A workflow that names `tasks.provider` and whose board is not found is refused.
  Migration: run it where `workflow.yaml` is, or pass `--workflow`; outside the repository root, pass `--repo` or set `tasks.options.board`.

- The journal gains the event `step_silent`, written while an agent or `exec` step has logged nothing for longer than `policy.silent_step_after_min` (default 20 minutes, 0 turns it off); an older dopflow cannot read a journal that holds it.
  Migration: none for workflows and policies; a reader of `events.jsonl` that refuses unknown events must accept it.

- The journal gains the events `lock_waiting` and `lock_acquired`, written around a wait for a `lock:`, for the turn to land on a target branch and for an account at `max_concurrent`, and `dop status --json` gains the optional `lock_wait` of a unit whose run waits; an older dopflow cannot read a journal that holds either event.
  Migration: none for workflows and policies; a reader of `events.jsonl` that refuses unknown events must accept them.

- The processes a runner or an `exec` command starts end with its node, also those that redirect their output.
  Migration: a command that leaves a service running for a later node starts it in a session of its own with its output redirected, such as `setsid my-server >server.log 2>&1 &`.

- `workflow.yaml` and `policy.yaml` refuse keys the format does not declare; `burst:` and `pm:` of the policy stay free sections.
  Migration: fix or remove each key the error names, such as `on_finding:`, `opt-in:` or an account's `model:`, and put YAML anchors under a declared key.
- A `when:` or edge condition outside the documented grammar fails validation, such as `'x' not in task.labels`, `diff.lines > 400` or `a && b`.
  Migration: write `not 'x' in task.labels`, and let an `exec` node declare the answer to a comparison the grammar lacks.
- Two steps of a flow with one step ID fail validation, also when neither sets `id:`.
  Migration: give one of them an `id:`.
- `on_findings` on a module that declares no findings output, and `on_fail` or `on_findings` on a `subflow` or `pool` step, fail validation.
  Migration: declare `outputs: [review.findings]` on the review module, and move an edge of a `subflow` or `pool` step to a step of the flow it runs.

- `dop init` writes a manifest for yard-tui, the new name of the pult console: `yard-tui.toml` with a `[yard-tui]` table. The flags `--pult` and `--no-pult` are `--yard-tui` and `--no-yard-tui`.
  Migration: rename the `[pult]` table of an existing manifest to `[yard-tui]`.

- `CONTRACT_VERSION` is `4.0`, so the registries refuse adapters built against `3.x`, and every bundled adapter in `packages/` declares `4.0`.
  `StatusRule.canonical_status` widens its `status_map` parameter from `Mapping[str, str]` to `Mapping[str, str | Sequence[str]]`, and `Task.meta` requires JSON-serialisable values because `run_started` journals it whole.
  Migration: update any custom `StatusRule` implementation to accept `Mapping[str, str | Sequence[str]]`, ensure `Task.meta` values are JSON-serialisable, and declare `contract_version = "4.0"` on every adapter.

### Fixed

- A resume compares a templated prompt path, such as `impl-{{task.id}}.md` or `split-{{unit.id}}.md`, with the node's own task, package and pass outputs and the run's unit, where it reported an unchanged node of a unit run as changed.
  Migration: none for workflows and journals.

- A resume whose pool names a deleted `split` module reports the split node as removed, where it ended with a `KeyError`.
  Migration: none for workflows and journals.

- A cancel, such as `dop stop --now` or SIGTERM, ends a running `interactive` `exec` command and every process running below it with SIGTERM, then SIGKILL 10 s later, before the run ends; a process whose parent has exited runs on.
  After a Ctrl-C, which the command gets as well, it has 10 s to end by itself before that SIGTERM.
  Migration: none for workflows and journals.

- A scheduler and `dop run --only` leave an interrupted unit run of a wave to its wave run, where they took it up outside the wave.
  Migration: none for workflows and journals.

- `dop resume` of a run parked by `on_fail` `park: true` takes up every attempt the park left behind as it passes the failed step, so later `after` routes see the accounts of the called flow's agents, and a `goto` edge's `session` wins also for its target's first attempt since the resume.
  Migration: none for workflows and journals.

- After `dop resume` of a parked step or of a failed wave, a `switch` step that runs again chooses its flow from the new output, and its `when:` is evaluated, where the earlier attempt's `switch_taken` decided both.
  Migration: none for workflows and journals.

- An attempt that starts a new session, such as under `session: fresh` or after `resume_failed`, ends the use of the node's earlier session, so no later attempt or `dop resume` asks for it when the new session fails before the runner names it.
  `node_started` of the fresh session after `resume_failed` has no `switch_mode`.
  Migration: none for workflows and journals.

- The agents of the example workflows and of the `dop init` starter read the failed step and its output (`{{failure.node}}`, `{{failure.error}}`).
  In the pull request recipe a `pr view` that cannot be started, fails or answers without readable JSON, or a failed `git fetch`, parks the unit instead of starting an agent, and a merge conflict names its files.
  Migration: a project made with `dop init` adds the "Failure to fix" section of the starter's `prompts/implement.md` to its own prompt.

- The `pr_land.py` recipe's `collect` queues one pull request per board task and reports any further one as `not queued`.
  It matches a task ID only in the pull request title or in a trailer line of the body, such as `Task: TASK-1` or `Dopflow: TASK-1 | <run id> | …`, and a mention never sets a task that is done or in review to `ready`.
  Of several named tasks an unfinished one without a `pr:` label comes first, then `Task:` trailers, then the title in text order; a pull request is `not queued` when no task it names can take it.
  Migration: name the task in the title or in a trailer; remove the old `pr:<nr>` label from a task to queue a replacement pull request.

- `dop run --detach` and `dop resume --detach` start a wave workflow with `units.by: parent` or `label`, as they do without `--detach`.
  A workflow without a pool is still refused for those, and the message names scheduler mode.
  Migration: none for workflows and journals.

- A `prompt` or `resume_prompt` value with a placeholder reads a file only inside the module's prompt directories or the folder its literal text before the first placeholder names; any other rendered value is sent as text, so task text cannot name a file elsewhere or stop a run with a path without access.
  Migration: a workflow whose placeholder chooses a file elsewhere, such as `prompt: "{{task.prompt_path}}"` with an absolute path, moves the file into the workflow directory or writes the folder before the placeholder.

- `pr-live` skips an event while the land branch has no pull request, where each such event was journaled as `notifier_failed`; every other forge failure is journaled as before.
  Migration: a custom `DOP_FORGE_CMD` reports a branch without a pull request with exit code 1 and `no pull requests found for branch "<branch>"` on stderr, as `gh` does.

- `dop run --only` and `dop reset` take any spelling of a task id the board knows, such as `task-7` for `TASK-7`, and name the task as the board spells it, so `dop resume`, `dop run --only` and a pending reset find the run.
  `dop reset` refuses an id the board does not know.
  Migration: close an interrupted run journaled under another spelling with `dop close <run-id>`, and run `dop reset` again for a reset recorded under one.

- `session: resume` on a module continues the node's previous session when the node runs again, such as after a `goto` edge without `session`; a `session` on the edge wins over the module.
  A node that moves to another harness or account no longer resumes a session of the one it left.
  Migration: a module that sets `session: resume` now resumes on every later attempt and stays on its account; set `session: fresh` on the module or the edge for a new session.

- `dop findings list` and `dop findings view --dump` print every cell and the `[filter=...]` footer literally, where a finding holding `[/login]` stopped the command with `MarkupError` and other bracketed text was dropped.
  `dop` prints emoji codes as written, so `tests/test_a.py:100:` keeps its line number in `dop run`, `dop status` and every other command.
  Migration: none for workflows and journals.

- A prompt of 128 KiB or more starts its session: the `claude` and `agy` adapters pass it on stdin.
  A session or `exec` command that fails on an operating system error, such as `Argument list too long`, ends its node with `node_failed`, so `on_fail` and the failure transition apply, where it stopped the run and left the task in progress.
  Migration: none for workflows and journals; a resume of a run stopped this way runs the node again.
- `CONTRACT_VERSION` is `4.6`: `ProcessSpawner` and `default_process_spawner` take an optional `stdin`, and `dopflow.plugin` exports `MAX_ARGUMENT_BYTES` and `fits_one_argument`.
  Every bundled adapter in `packages/` declares `4.6`.
  Migration: a custom `ProcessSpawner` handed to the `claude` or `agy` adapter accepts `stdin`; adapters built against `4.x` load unchanged.
- An inline `prompt` or `resume_prompt` that renders too long for a file name, such as one holding a long task description, is sent as text under Python 3.12 and 3.13 too, where it stopped the run with `File name too long`.
  Migration: none for workflows and journals.

- A resumed or closed run is reported by its latest segment: the time between an interruption and `dop close` counts neither as duration nor as wall clock, a resumed run has no end or park of an earlier segment while it runs or after it was interrupted again, and `dop tail` follows it past the earlier `run_completed`.
  Migration: none; existing journals report the corrected figures.

- `dop findings collect` updates the records it already holds: a verdict given after the first collect is stored, and a finding no run leaves open any more is `resolved` and no longer offered as new.
  `triage` stays as you set it.
  Migration: none; the next collect updates the records of the runs it scans.

- Only a continued session keeps the outputs it delivered.
  After a takeover, a restart or a fresh session in place of an unknown session id, the node counts the new session's outputs alone and fails when a required one is missing.
  Migration: none for workflows and journals.

- An error while a session's output is read, such as a full disk, ends the runner and its processes instead of leaving them editing the lane.
  An unexpected or malformed event line of the `claude` runner is skipped.
  An `exec` node ends with its command, also when a background process holds its output open.
  Migration: none for workflows and journals.
- A node cancelled while its runner or command starts ends the whole process group, not the first process alone.
  Migration: none for workflows and journals.
- In a wave, a unit run that parks through `park_on_exit` or a spent `retry_on_exit` is set aside: the pool's other units start and land, a resume continues it after them, and the wave run parks once nothing else can run. An account limit beyond the wait still holds the pool.
  A kept unit lane brings the unit's own commits only: commits an earlier wave lane brought onto it are left out before the unit run starts (journaled `lane_commits_left_out`, the lane as it stood kept on `refs/dop/kept`), and a unit whose own work cannot be replayed without them fails, naming them.
  A wave run in which no unit landed skips its land flow (journaled `land_skipped`) and ends ok.
  Nothing needs migrating. A wave run that failed while landing with no landed unit ends ok on `dop resume`.
  An older dopflow cannot read a journal that holds `land_skipped` or `lane_commits_left_out`.
- A node whose session ends on an account limit decides by the reset of the window that blocks the account, so a spent weekly limit hands over (or parks until the weekly reset) instead of waiting for the five-hour window.
  A resume with `--harness <other> --on-harness-switch park` waits for the node's account and reserves a slot, so `max_concurrent` holds.
  With `policy.wait_for_reset_up_to_min: 0` the pool of a wave holds a parked unit run instead of waiting for any reset.
  Migration: none for workflows and journals; a policy that relies on `0` to wait for any reset in a wave sets the longest wait it accepts in minutes.
- A failed or cancelled `claude` or `agy` session counts as an account limit only on the runner's own signals, not on words in its answer. Claude Code's session, weekly, model, spend and credit messages count, and a rejected window of another type such as `seven_day_opus` keeps its reset time. A failed `agy usage` read is cached for 60 seconds and logs a warning.
  Nothing needs migrating.
- A resumed session on a `billing: subscription` account books only the cost it added, where each attempt booked the session's whole cumulative cost again; `dop report` counts both the measured and the estimated part of a session.
  Existing journals keep the figures they recorded.
- A run resolves its base once, at its first start, and journals it (`run_started.run_base`: `name`, `commit`, `branch`, `ref`); a resume and the landing read it from there, and `{{base.ref}}` of `scheduler.land_branch` renders the same on resume.
  Switching the branch in the main checkout during a run or before `dop resume` no longer changes where the run lands: a run without `scheduler.land_branch` writes the checkout that has its target branch, and parks when none does.
  A wave with `scheduler.land_branch` whose base branch is gone when it lands lands on the existing integration branch, or parks when that branch is still to be created.
- `dopflow-pm` reads the journals, reports and notifier events dopflow writes: a wave briefing names landed, failed and parked units as such, and an escalation names the node, exit code, findings and park reason.
  A proposed `dop resume` or `dop close` is offered only where it can work, and a command that exits non-zero is answered as failed.
  Runs parked through `park_on_exit` or an account limit raise a message and the stall alarm.
  Events spooled while the daemon was down reach Slack, an error in one message is answered, a mention is handled once, the daemon answers messages off its event loop, and it ends with an error when its heartbeat or Slack task ends or a Slack token is missing.
  The secret filter also replaces fine-grained GitHub tokens (`github_pat_`).
  Nothing needs migrating; proposals recorded before an update name commands that fail when approved, and `dop pm brief <run-id>` records them anew.
- `--on-harness-switch restart` takes a writing node back to the state it started on, journaled as `node_started.start_state`, instead of resetting the lane to the base; a restarted `read-only` node resets nothing.
  Migration: none for journals and workflows; an interrupted node without a journaled start restarts only when it started on a clean workspace, and otherwise parks until `dop resume --on-harness-switch takeover`.

### Added

- `dop status --json` gains `rows`, one per unit with its step, round, times, cost, note and detail lines, and `summary`; `detail` lists every step the run started with its cost, model and result, and a unit that waits for another one to land says so; `--watch` keeps it open and prints the object again as one line after each change. For a running wave `units` carry their titles, `waiting` lists the units its pools have not started, and `wave.status` is `running`.
- `dop session said <run-id or session>` prints only what the agents wrote to be read, without tool calls and output, for every session of a run or for one, under its duration, cost, model, result and summary; `--newest-first` begins with what was said last.
  `run_started` journals `worktree`, the name of the run's folder, and `pool_started` and `pool_unit_added` journal the tasks' `titles`. Journals without them stay readable: `worktree` is `null` there and a waiting unit has no title.
  `RunStartedEvent` gains `worktree` and `CONTRACT_VERSION` is `4.10` (backwards-compatible minor bump); the bundled adapters declare it, and adapters built against `4.0` to `4.9` keep loading.
  The first view of the `yard-tui.toml` that `dop init` writes reads the stream. Migration: none; copy the view from `examples/yard-tui.toml` into an existing manifest to get it.

- `RunRead` and `AttemptRead` gain an optional `last_event_at`: the time of the last event in the run's journal, and of the last event that belongs to the attempt. It tells a companion when a run whose process is gone stopped.
  `CONTRACT_VERSION` is `4.5` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `4.0` to `4.4` keep loading.
  Nothing needs migrating.

- `run_completed` lists the board transitions the run owes (`board_owed`), and `dop run` and `dop resume` write the ones a crash or a failing board left out. A failed `success` or `landed` write leaves the run's outcome alone and prints as `board error:`. `board_transition` gains `applied`, `owed_from` and `superseded`. Runs journaled without `board_owed` owe nothing.

- `dopflow.plugin` exports `read_events` with the event classes a companion reads (`RunStartedEvent`, `NodeStartedEvent`, `NodeWaitingEvent`, `NodeCompletedEvent`, `NodeFailedEvent`, `UnitRunParkedEvent`, `UnitRunEndedEvent`, `RunCompletedEvent`, `RunClosedEvent`), `read_report` with the data of `dop report`, and `run_is_live`.
  `CONTRACT_VERSION` is `4.4` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `4.0` to `4.3` keep loading.
  Nothing needs migrating.

- A run whose landed lane holds uncommitted changes journals `landed_dirty`, and `dop run`, `dop status` and `dop report` warn about it.
  An older dopflow cannot read a journal that holds `landed_dirty`.
  Nothing needs migrating.

- `dop validate` warns about a flow that nothing runs, and accepts a pool's flow that reads an output it delivers itself although a later wave step delivers it too.

- `examples/build.yaml` commits new files (`git add -A`), and its pools run the flow `task-steps` with its reviews.
  Migration: a copy of the example takes `git add -A && git commit -m …` in its commit modules; a `policy.yaml` experiment arm with `flow: unit-controller-flow` names `task-steps` instead.

- Every decision of a step's or an edge's `when:` is journaled as `when_evaluated`, and a resumed run reads it back. A module step whose latest attempt failed or was interrupted runs when the flow comes back to it, whatever its `when:` says; after a verdict, with or without findings, its `when:` decides.
  An older dopflow cannot read a journal that holds `when_evaluated`.
  Nothing needs migrating.

- `{{attempt.start_head}}` names the lane's HEAD from when the node first started since it last completed. `dopflow.yaml`'s `rebase` compares against it, so a rebase repeated after a crash still triggers the land gate.
  Migration: a copy of that `rebase` command takes `before={{attempt.start_head}}`, falling back to `git rev-parse HEAD`.

- `WorkspaceProvider` gains the optional methods `commits_beyond_base(ws, ref)` and `drop_commits(ws, commits, label)`, and the contract kit checks that they come together.
  `CONTRACT_VERSION` is `4.4` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `4.0` to `4.3` keep loading.
  Nothing needs migrating: a provider without them takes a kept lane over as it is.

- `WorkspaceProvider` gains the optional methods `restore(ws, ref, label)`, `landing_branch(base_name)` and `landing_checkout(branch)`, and the contract kit checks them.
  `CONTRACT_VERSION` is `4.3` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `4.0` to `4.2` keep loading.
  Nothing needs migrating: a provider without them keeps its landing as it is.

- A route in `policy.yaml` takes `fallback:` (last-resort accounts), and so does each of its `after:` branches; a task label `impl-model:<account or model>` selects the `after:` branch when no earlier agent node ran in the pass.
  `TierRouteRead` gains `fallback` and `after`, and `dopflow.plugin` exports `AfterRouteRead`.
  `CONTRACT_VERSION` is `4.2` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `4.0` or `4.1` keep loading.
  Nothing needs migrating.

- `SessionStats` gains an optional `usage: TokenUsage | None`, filled by the Claude and agy harnesses. `CONTRACT_VERSION` is `4.1` (backwards-compatible minor bump); adapters built against `4.0` keep loading, and nothing needs migrating.

- `backlog-md` accepts `tasks.options.commit: wave` alongside `true` and `false`: in a wave, unit runs leave their board writes uncommitted and the wave run commits every task file the wave and its units wrote once when it ends, however it ends; a run outside a wave commits when it ends as with `true`.
  The optional `TaskProvider.commit_writes` takes an optional keyword `scope: CommitScope = "run"` (`"run"`, `"unit"` or `"wave"`), passed by the engine when the method accepts it.
  `CONTRACT_VERSION` is `4.1` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `4.0` keep loading.
  Nothing needs migrating.

- The prompts `implement.md`, `review.md` and `security-review.md` and the example `implementer.md` and `reviewer.md` render a task's notes under their own heading, where rulings bind like the description. Each entry of `{{unit.details}}` and `{{package.details}}` has a `notes` key.
- A pool step takes `split: <module>`: before its first pass, a unit run of several tasks runs that module once on the unit lane, and the module's declared output `unit.packages` splits the unit's tasks into packages, each of which runs as one pass (one plan, one test and implementation round, one gate, one review, one commit; ADR-0005).
  The engine refuses a plan that names an unknown task, names a task twice, leaves a task unnamed (a task is left out only through `left_out`, which parks it), puts a task before one it depends on, or mixes tiers or experiment arms in a package; the unit run then fails before any task starts.
  A pool without `split`, and a unit of one task, run one package per task as before.
  The unit run journals `unit_planned`, a resumed unit run keeps its packages, and `dop report`, `dop status`, `dop plan` and `dop audit` show them.
  In a pass over several tasks `{{task.*}}`, `$DOP_TASK_ID` and `{{task.tier}}` are the lead's, and `{{package.id}}`, `{{package.tasks}}`, `{{package.ids}}`, `{{package.details}}`, `{{unit.details}}` and `$DOP_TASK_IDS` list the tasks.
  A review's `review.criteria` items take an optional `task`, and in a package of several tasks an item counts only for the task it names.
  A `task.park`, a failure or an exhausted loop in a package applies its transition to every task of the package and stops the unit.
  `RunRead`, `UnitRead` and `StepRead` gain `packages`, `left_out` and `split`, and `Criterion` gains `task`.
  `CONTRACT_VERSION` is `3.12` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `3.11` keep loading.
  Nothing needs migrating: a workflow without `split` runs as before, and an older dopflow reading a newer journal does not know `unit_planned`.

- Control step `type: switch` (`id`, `by`, `cases`, optional `default`, `when`, `description`, ADR-0010): runs the case flow matching the value of the declared enum output `by` in the same run, outputs, workspace and lane, then continues with the next step.
  `dop validate` rejects a switch whose `by` is not a required enum output declared before it, a case value outside the enum, an uncovered enum value without `default`, or an unknown flow, and warns when `default` is never reached.
  The engine journals `switch_taken` (`node_id`, `flow`, `step_id`, `by`, `value`, `target`) before the chosen flow's first node, and resume continues in the journaled target flow.
  `StepRead` gains `by`, `cases` and `default` and drops the unreleased `runs_for`; case flows count as reached in `flow_order`.
  `CONTRACT_VERSION` is `3.11` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `3.10` keep loading.

- The `dopflow-pr-live` package ships the opt-in notifier `pr-live`: it keeps one section between `<!-- dopflow:live:begin -->` and `<!-- dopflow:live:end -->` in the wave pull request's body (run id, run folder, units landed or parked with reasons, review rounds, last verify) and updates it at round start, unit end, verify result and round end.
  A round that ends not ok (failed or aborted) puts the PR back to draft, adds the `wave:red` label and posts one comment. Without a PR or on a forge failure it posts nothing and the engine journals `notifier_failed`. Nothing needs migrating.

- `description:` on the workflow, a flow, a module and a step: prose for the people who review a workflow, which no prompt, command or condition reads.
  A flow that takes one is written as a mapping, `flows.<name>: {description, steps}`; the list form stays valid.
  `dop validate` refuses an empty description and warns about a `{{placeholder}}` in one; a description changes no node fingerprint, so a resume does not report it.
  An older dopflow refuses a module's `description` (modules take no unknown key) and the mapping form of a flow; a step's and the workflow's `description` it ignores.

- `dopflow.plugin` exports `read_workflow(path, policy_path)` and `read_journaled_workflow(runs_dir, run_id, policy_path)`, which read a workflow for review as a `WorkflowFileRead`: its descriptions, the flows in the order a run reaches them, its modules (`ModuleRead`) with their prompt templates read from the files next to the workflow, every output (`OutputRead`) with the places that read it (`OutputReaderRead`), what `dop validate` reports at the flow and step or module it concerns (`IssueRead`), what it reads of the task board and writes to it (`BoardRead`: provider, intake, units and the board write of each run event as a `TransitionRead`), and with a policy how it routes each agent module per tier (`ModuleRouteRead`, `TierRouteRead`, `AccountRouteRead`) before any quota is read.
  A task provider, notifier or sandbox provider not installed beside the reader leaves the workflow and the policy readable.
  `StepRead` gains `description`, a pool's `items`, `concurrency`, `land_per`, `order` and `intake`, and a `file-tasks` step's `from_output`, `into` and `labels`; `WorkflowRead` gains `description` and `flow_descriptions`.
  `CONTRACT_VERSION` is `3.10` (backwards-compatible minor bump), and the bundled adapters declare it; adapters built against `3.9` keep loading.

- An `exec` module takes `retry_on_exit: {codes, max, wait_seconds}`: a command that exits with a listed code runs again after the wait, in the same attempt, and past `max` reruns the node parks the run like `park_on_exit`. A workflow that sends such a code through an `on_fail` edge today can list it here; nothing else changes.
  `ModuleRead` reports it as `retry_on_exit` (`RetryOnExitRead`: `codes`, `max`, `wait_seconds`), next to `park_on_exit`.

- `dopflow.plugin` exports read access to run directories for companions that show runs: `read_wave` (a wave run, its units and unit runs, live or latest when no run is named), `read_run`, `read_attempt_prompt` and `read_attempt_log` (an attempt's session log as its harness's `LogReader` reads it, raw lines without one), with the read models `WaveRead`, `UnitRead`, `RunRead`, `AttemptRead`, `EdgeTaken`, `WorkflowRead`, `StepRead`, `EdgeRead` and `AttemptLog`. An attempt carries the policy experiment and arm that routed it, a run each task's arms as `dop report` lists them, and `read_experiments` returns the policy's experiments (`ExperimentRead`, `ArmRead`).
  They read files under the runs directory and write nothing.
  `CONTRACT_VERSION` is `3.9` (backwards-compatible minor bump); adapters built against `3.8` keep loading.

- `dop skill-audit` sums the skill audit rows no check has read yet per skill and category, carries open clusters of older rows along, and records the check file with `--record`.
  The audit CSVs and the check files sit under the new `paths.audit` and `paths.audit_checks`, and the new `audit:` section of the policy holds skill renames and exempt categories.
  A plugin's `dopflow.metrics` entry point may be a callable `(repo, arg) -> number`, printed with `--metric NAME=ARG`.

### Changed

- A task whose dependency is not found on the board, such as a draft, a mistyped or a deleted ID, waits with that reason.
  It used to start with a warning in the log.
  Migration: remove dependencies on deleted tasks from the tasks that still name them; `dop plan` lists each waiting task with its reason.

- A `when:` or edge condition with a parenthesis outside a quoted literal fails `dop validate` and the start of `dop run`, naming the flow, step and condition.
  Such a condition was never grouped: `a and (b or c)` read the names `(b` and `c)`, which are `None`, so it was false for every run.
  Write it without parentheses, `and` binding tighter than `or`: `a and b or a and c`.

- The default runs directory is `paths.runs`, `{repo}/.dopflow/runs`, with `{repo}` the repository's main checkout, in place of `.dopflow/runs` of the directory `dop` runs from; the default lane directory moves the same way.
  A run started in a linked worktree now writes its journal under the main checkout, so removing the worktree no longer removes the journal and `dop audit` keeps answering.
  Journals under an earlier directory stay readable with `--runs-dir <old>`; an unfinished run that started in a linked worktree keeps its lane under that worktree, so set `paths.worktrees` to it until the run ends.
  `dop validate` and `dopflow-pm` read the same setting (`pm.runs_dir` still wins for `dopflow-pm`).
  Adapters built against `3.7` keep loading.

### Removed

- `dop pdca`, `pdca.py` and the `--ledger` options. The decision ledger was never written in this repository; a project that has a ledger file keeps it as a record and moves what still matters into expectation files, a rejected proposal being a file with `status: rejected` and a `reason`. The evaluate-wave collector no longer prints `pdca` nor takes `--ledger`.

### Added

- `dop compare --html <file>` writes the experiment arms side by side and the trends per wave as one self-contained page, with the expectation files' start, status and verdict marks on the wave axis (`--repo`).
  `--runs-dir` can be given more than once and a run found in two directories counts once.
  `dop compare --json` adds `findings` (`fixed`, `rejected`) and, with a feedback file, `feedback.defect_tasks` to each arm; nothing needs migrating.
- `dop init` sets dopflow up in a repository: a starter workflow, its prompts and a pult manifest under `.dopflow/` (`--dir`, `--workflow`, `--prompts-dir`, `--pult`, `--no-pult`), the narrow `.gitignore` entries `.dopflow/runs/` and `.dopflow/worktrees/`, and `paths.runs` and `paths.worktrees` in the policy, asked for with their defaults (`--runs-dir`, `--worktrees-dir`, `--yes`).
  It refuses to overwrite existing files without `--force` and prints its plan with `--dry-run`; the policy edit keeps the rest of the file, comments included.
- `paths.runs` and `paths.worktrees` in `policy.yaml` set the runs directory and the directory of the lanes (default `{repo}/.dopflow/runs` and `{repo}/.dopflow/worktrees`).
  `{repo}` is the main checkout the workspace provider names; `--runs-dir` on a command still wins.
  `CONTRACT_VERSION` is `3.8` (backwards-compatible minor bump): `WorkspaceProvider` gains optional `main_checkout()`, and a provider whose `from_repo` takes `worktrees_root` is given the `paths.worktrees` directory.
  `dopflow.plugin` exports `resolve_runs_dir(repo, policy_path)` for companions that read run journals, as `dopflow-pm` does.
  A policy that declares no accounts, routes or experiments is valid and routes as no policy does.
- Expectation files under `{repo}/.dopflow/expectations/` state what a change to a workflow, its prompts or its gate tools should improve (`touches`, `expects` with a metric name, `questions`, `review_after`, `status`).
  `dop validate` checks them (`--repo`), naming the file and the field of an error, and `dop expectations [<run-id>] [--json]` lists, for a wave run, the expectations added since the previous wave and every one still open with their start commit from git, the nodes whose fingerprint changed, and the changed nodes and paths no expectation touches.
  A metric is a name from the collector or a plugin's `dopflow.metrics` entry point. Repositories without the directory need no migration.
- dopflow's own `.gitignore` ignores `.dopflow/runs/`, `.dopflow/worktrees/` and `.dopflow/skill-evals/` instead of `.dopflow/`, so expectation files can be committed; a repository that ignores `.dopflow/` whole narrows the line the same way.
- `dop validate` reports an error for an `exec` module with `access: read-only` or `worktree-write` (the default) whose `cmd` contains `../`, `/..` or `..` as a word of its own (`cd ..`), or names `.dopflow/runs` or `.dopflow/worktrees` by a relative path.
  A workflow with such a command keeps the path inside the worktree, or declares `access: base-write` when it works on the base checkout.
- An account's model entry in `policy.yaml` may be `{model, effort}` instead of a name: sessions of that kind and tier run at that effort, and `dop plan` shows the effort of each node.
  `model` and `effort` are no tier names. Existing policies need no migration.
- `run_started` journals the task's `meta` as the task provider returned it, and `dop audit` shows it; a provider's `meta` values must therefore be JSON-serialisable.
  The backlog-md provider adds a task's references as `meta['references']`. Existing journals need no migration.
- The engine gives each finding delivered without an `id` one, `F<n>`, unique in its run and kept on resume; a later round delivers a finding under its earlier id.
  The node an `on_findings` edge goes back to may deliver `<module>.verdicts`, a list of `{id, verdict: fixed|rejected, reason}`: always optional, it never steers, and an unknown id fails the node.
  `dop report` lists per review node its distinct findings by severity with `fixed` (and how many `came_back`), `rejected`, `unanswered` and `left_open`, beside the node's measured and estimated cost, under `reviews`.
  Journals without ids or verdicts read as before; each of their findings counts on its own.
- An output entry takes `record: true`, and `dop report --json` lists each task's latest value of every recorded output under `records` (`null` when undelivered); `run_started` journals them as `recorded_outputs`.
  A declared output `experiment.<name>` is the task's arm in experiment `<name>`, and the report lists the arms of each task, from the policy and from those outputs, under `experiments`; the same name in both fails `dop validate --policy`.
  `CONTRACT_VERSION` is `3.7` (backwards-compatible minor bump): `WorkspaceProvider` gains optional `commit_stats(ws, since, head)`, and a `node_completed` that added commits journals their `commit_size` (`files`, `added`, `deleted`), which the report shows as the task commit's `size`.
  Existing journals, workflows and module fingerprints need no migration.
- `dop feedback <run-id|task-id> --outcome ok|defect|rework|reverted` appends a human verdict to a feedback file (`--feedback`, else `$DOP_FEEDBACK`, else `docs/evaluations/feedback.jsonl`), created on its first write: cause, defect id, who found it, the findings that had named it, the node that should have, human minutes, measured and estimated rework cost, rework tokens, fix commits and a follow-up task.
  A later line for the same task and defect is the current one. `dop report` and `dop audit` show each task's current verdicts and aggregate Escaped Defect Rate, Human Rework Effort and True Cost per Clean Task when the file exists.
  `--from-session <log>` reads a rework session's duration, tokens and cost once through the new optional `SessionStatsReader` of a `RunnerAdapter` (part of `CONTRACT_VERSION` `3.7`); `claude` implements it for stream-json logs and Claude Code transcripts.
- `dop compare [<experiment>]` sets experiment arms side by side across runs, from policy.yaml or a workflow's `experiment.<name>` output: one sample per task, a wave and its unit runs counted once, outcomes, measured and estimated cost with the unknown nodes apart, tokens, time, review rounds, cost per recorded size (`--per`), human verdicts, `ready_to_decide` against `min_samples_per_arm`, and the hotspots (retries, failures, quota waits, verdict causes); `--after`, `--last`, `--json`.
- In a wave workflow, a prompt file that only the land flow runs may read `{{task.*}}` and `{{unit.*}}`: a conflict or repair node of a landing unit run sees its task, and the placeholders are empty when the wave itself lands.
  `cmd`, `requires`, conditions and the prompt files of the other wave steps still refuse them.
- A wave step reads `{{wave.landed_tasks}}`, the ID, title and criteria of every task that landed on the wave lane so far.
- An agent module may name a second template, `resume_prompt`, that the engine sends in place of `prompt` when the node's session continues after a `goto` with `session: resume`; every other start, including the fresh retry after `resume_failed`, sends the full `prompt`.
  Templates read the newest round of an output through `{{<key>}}` and the path of the node's last full prompt file through `{{attempt.full_prompt}}`; `node_started` journals `prompt_kind: resume` for a follow-up, and `dop validate` and the resume configuration check cover the new key.
  A module without `resume_prompt` behaves as before, and existing journals and fingerprints need no migration.
- `backlog-md` takes the option `commit` (default false): a run commits the task files it wrote, once when it ends.
  `CONTRACT_VERSION` is `3.6` (backwards-compatible minor bump): `TaskProvider` gains optional `commit_writes(reason)`, which the engine calls when a run or a wave run ends.
- `CONTRACT_VERSION` is `3.5` (backwards-compatible minor bump): a `RunnerAdapter` may offer `LogReader`, whose `read_log(lines)` returns a session log as `LogStep`s, and `dop session log` shows the log through it.
- `TaskProvider.sync()` is documented as reading the board again, and a running pool calls it on a provider with `can_sync` before it looks for new units: an adapter whose `sync` writes its board instead drops what others changed on it.
- `CONTRACT_VERSION` is `3.4` (backwards-compatible minor bump): `WorkspaceProvider` gains optional `dirty(ws)` returning whether the worktree holds uncommitted changes.
  Every `node_started` journals the workspace `head` and `dirty` flag, every `exec` end event (`node_completed`, `node_failed`, `node_waiting`) journals the rendered `cmd` and `exit_code`, and `dop report` and `dop audit` show them per attempt.
- `CONTRACT_VERSION` is `3.3` (backwards-compatible minor bump): `Task` gains optional `runs: list[str]`, `TaskProvider` gains optional `record_run(task_id, run_id)` and `WorkspaceProvider` gains optional `contains(ws, commit)`.
- Edge round counts carry across runs of a task by default (`rounds.across_runs: keep`), `dop reset <task>` starts a task's rounds from 1 again, and missing earlier commits are journaled as `work_discarded` with a warning.

### Breaking

- The `yaml`, `backlog-md`, `git-worktree` and `dir` task and workspace providers are distributions of their own (`dopflow-yaml`, `dopflow-backlog-md`, `dopflow-git-worktree`, `dopflow-dir`), and `dopflow` offers one extra per package (`claude`, `agy`, `yaml`, `backlog-md`, `git-worktree`, `dir`) plus `all`.
  `dopflow` holds no `providers` or `workspaces` package itself; `dopflow-yaml` and `dopflow-dir` are dependencies of `dopflow`, so a plain install can still run a `yaml` workflow outside a git repository.
  `dop run` for a workflow whose provider is not installed — including inside a git repository without `git-worktree`, which never falls back to `dir` — stops before its first node and names the extra to install.
  Migration: install `uv tool install "dopflow[all]"` (or the extras your workflows need, such as `dopflow[claude,backlog-md,git-worktree]`) in place of `dopflow[claude,agy]`; `dopflow.providers.*` and `dopflow.workspaces.*` become `dopflow_yaml.provider`, `dopflow_backlog_md.provider`, `dopflow_git_worktree.workspace` and `dopflow_dir.workspace`.
- `dopflow.protocols` declares `StatusRule` (a protocol with `canonical_status` alone), `dopflow.rules.Rules` extends it, and `dopflow.plugin` exports `StatusRule` and no longer exports `Rules`, `BuiltinRules` or `Unit`.
  `CONTRACT_VERSION` is `3.0`, so the registries refuse adapters built against `2.x`.
  The core always passes its `StatusRule` to a task provider through `wf.rules()`; a task provider imports nothing from `dopflow.rules` and builds no status rule of its own.
  Migration: import `StatusRule` from `dopflow.plugin` instead of `Rules` or `BuiltinRules`, require `rules: StatusRule` from the caller instead of constructing a default rule, and declare `contract_version = "3.0"` on every adapter.

- An account's `models` is keyed by route kind, then tier, as a node requests them (`llm(task:standard)`, `llm(review:{{task.tier}})`), and the router reads `models[kind][tier]` with no fallback between keys: the flat keys (`mechanical`, `standard`, `review`, `session`, …) and the cascade of fallbacks are gone, and so are the unused `seats` and `agent_models` of an account.
  A kind may name one model instead of a tier map, which runs for every tier and for a node without tier; an account with no model for a kind and tier runs the harness's default model.
  A tier is an opaque string: the tiers of a policy are its route keys' and `models` maps' tiers, and neither routing nor model lookup falls back to `standard` any more.
  A task whose tier no route covers (a policy that routes the kind but has no `<kind>:<tier>` nor `<kind>` route for it), or a task without tier when the policy declares no `<kind>` route, is named by `dop plan` under `Unroutable` and fails its node.
  `dop validate --policy` fails when an account in a route lacks a model for a kind and tier the workflow can request there, or when no route covers one.
  Migration: write `models: {task: {mechanical: …, standard: …, reasoning: …}, review: {…}}` per account, give every review node `requires: "llm(review:{{task.tier}})"` (a wave step names a tier, `llm(review:reasoning)`), and add a `<kind>` route for tasks without a tier.
- The `claude` and `agy` runner adapters are distributions of their own, `dopflow-claude` and `dopflow-agy`, and `dopflow` offers them as the extras `claude` and `agy`; `dopflow` alone installs no harness.
  The modules `dopflow.harnesses.claude`, `dopflow.harnesses.claude_usage`, `dopflow.harnesses.agy` and `dopflow.harnesses.agy_usage` are `dopflow_claude.harness`, `dopflow_claude.usage`, `dopflow_agy.harness` and `dopflow_agy.usage`; the entry points `claude` and `agy` in `dopflow.harnesses` are unchanged.
  Migration: install `uv tool install "dopflow[claude,agy]"` (or only the extras you use) in place of `dopflow`.
- `TaskProvider.create_task` takes a `TaskSpec` (title, description, criteria, status `ready` or `todo`, labels, parent, dependencies, kind, tier) instead of an untyped dict and returns a `CreatedTask` (the task and the labels its board dropped); the provider picks the new task's ID. `CONTRACT_VERSION` is `2.0`, so the registries refuse an adapter built against `1.x`.
  The workflow step `type: file-tasks` is its caller: it creates a task per draft of a node's output and delivers the created IDs.
  Migration: a task provider implements `create_task(spec: TaskSpec) -> CreatedTask`, imports both from `dopflow.plugin` and declares `contract_version = "2.0"`; every other adapter only declares `contract_version = "2.0"`.
- The journal gains the event `task_created`, one per task a `file-tasks` step creates; a reader of `events.jsonl` that refuses unknown events must accept it.
- A workflow whose entry flow reaches a `pool` step runs as one wave run (ADR-0005): `dop run` cuts a wave lane, each pool with `items: wave.units` starts one unit run per unit on a unit lane that lands on the wave lane, and the wave lands once.
  A pool no longer runs its flow inline in a task's run, and its `concurrency` no longer sets the scheduler's lane count; `WorkflowSpec.lane_concurrency` is gone.
  `dop validate` refuses, in such a workflow, `task.*`, `unit.*` and `leaf.*` outside a pool's flow, `scheduler.concurrency`, a missing `scheduler.land`, nested pools and a pool flow reading an output of a later wave step; `wave` is a reserved output name.
  A pool's `items` is `wave.units` or a declared output of an earlier wave step that lists task IDs, which `dop validate` checks; at the pool's start each task is read again and must pass the intake, and `pool_started` records the tasks kept out with the reason.
  A unit run that parks on an account limit makes its pool wait for the reset within `policy.wait_for_reset_up_to_min` and continue it, or else start no further unit and park the wave run; the wave journal gains the event `unit_run_parked` for it.
  Migration: a workflow that used a pool only to set the lane count drops the pool and sets `scheduler.concurrency`; a wave step that rendered `{{task.id}}` renders `{{wave.id}}`, as `fixme-commit` in `examples/build.yaml` does.
- `dop audit` reads a commit's task and run from one `Dopflow: <task id> | <run id> | …` trailer; it no longer reads `Task:` and `Dopflow-Run:` trailers, so an older commit is found through the journals only.
  `examples/build.yaml` commits with this trailer and an emoji before each joke.
  Migration: change a commit module's `--trailer Task:… --trailer Dopflow-Run:…` to `--trailer "Dopflow: $task | $run"`.
- Every declared output is readable directly as `{{<key>}}` and as `<key>` in `when:` and edge conditions, and the fixed list of directly readable outputs (`CONTEXT_OUTPUTS`, exported by `dopflow.engine`) is gone.
  A declared output whose first name is one of the engine's context names (`task`, `unit`, `leaf`, `run`, `runs`, `base`, `lane`, `attempt`, `diff`, `failure`, `history`, `snapshots`, `milestone`, `output`, `outputs`, `transition`) now fails `load_workflow`, except `task.park` and `diff.files`, `diff.lines`, `diff.touches_tests`, and so do two declared outputs where one sits inside the other (`foo` and `foo.bar`).
  Migration: rename such outputs under the module's own name (`task.manifest` becomes `implementer.manifest`).
- A `when:` or edge condition that evaluates a declared output no node has produced yet fails the flow instead of reading `None`; guard a conditional producer's output with `and`.
  In a template such an output renders as the empty string: `{{review.findings}}` before the first review renders empty, not `[]`.
- `policy.spread_across_subscriptions` is `policy.prefer`, and a route chooses among its free accounts by a preference: `order`, `least-busy` (the default), `least-headroom` or `most-headroom`.
  A route in `routes:` is a list of accounts, as before, or a mapping `{accounts: [...], prefer: ...}`; `RouteSpec` is the model of the mapping, and `PolicySpec.routes` holds one per route key.
  Migration: a policy with `spread_across_subscriptions: true` reads as `prefer: least-busy` and one with `false` as `prefer: order`, with a deprecation warning; rename the key in `policy.yaml` to silence it.
  A policy holding both keys is rejected.
  A `node_started` event gains `prefer`, the preference that chose the account.
- `RunnerAdapter` has no `manual_only` any more, and `dopflow.harnesses.harness_is_manual_only` is gone: the policy decides whether an account runs in automatic routes.
  An account with `opt_in: true` runs in an automatic route only in a run that allows its harness with `dop run --allow-harness <harness>`, never in an experiment arm, and always with `--harness`; a route and `--route` may list it, and `dop validate` warns about one no route lists.
  `CONTRACT_VERSION` is `2.2`; an adapter built against `2.0` or `2.1` still loads, and its `manual_only` is ignored.
  Migration: give each account billed per token `opt_in: true` in policy.yaml; without it, such an account runs in every route that lists it and wherever a kind has no route.

### Added

- `TaskProvider` gains an optional `append_note(task_id, body)` method that appends a note to a task without changing its status or labels (`dopflow-backlog-md` runs `backlog task edit --append-notes`, `dopflow-yaml` appends to `meta.notes`); `dop board note` calls it and fails on a provider without it.
  `CONTRACT_VERSION` is `3.2`; adapters built against `3.0` or `3.1` keep loading without change.
- `Workspace` gains an optional `env` mapping (`dict[str, str]`, default `{}`) that the engine merges into exec and agent node environments; `dopflow-git-worktree` sets `GIT_CEILING_DIRECTORIES` there to stop git from walking out of a worktree or `.dopflow/` into the base repository.
  `CONTRACT_VERSION` is `3.1`; adapters built against `3.0` keep loading without change.
- `SessionRequest` gains `settings_files` and `hooks`, which the engine fills from the routed account's `settings:` and `hooks:` in policy.yaml, and a runner adapter that merges them declares `merges_settings = True`.
  `CONTRACT_VERSION` is `2.1`; an adapter built against `2.0` still loads, and a node whose account names extra settings fails on an adapter without `merges_settings`.

### Fixed

- `backlog-md` finds finished tasks in `.backlog/completed/`, where Backlog.md 2.0 moves them when they are archived or cleaned up, so a dependency on one resolves by its status instead of as missing.
  A task written during a run and moved there before the board commit enters that commit.

- A task whose dependency cannot be read, such as one whose task file on a `backlog-md` board does not parse, waits with the error as its reason.

- `backlog-md` reads and creates tasks under the board's `task_prefix` (`backlog.config.yml` or `config.yml`, default `task`).
  A board with another prefix needs no configuration in the workflow, and a board config that cannot be read is an error.

- `backlog-md` starts a task that already has an assignee: it confirms the take-over Backlog.md 2.0 asks for and names the previous holder in the task's notes.
  A task that was reassigned or moved on the board since dopflow read it stays with its new holder, and the start fails.
