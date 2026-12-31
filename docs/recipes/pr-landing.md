# Landing pull requests in a wave

> **Warning:** the gate runs the pull request's code with your credentials, before any review.
> Name only authors you would let run commands on your machine as trusted.
> dopflow has no sandbox for a stranger's pull request.

A wave can review and land existing pull requests alongside normal build tasks without adding any forge concept to the dopflow core ([ADR-0001](../adr/0001-architecture.md) P5).
Each pull request enters the wave as a normal `ready` board task carrying the label `pr:<nr>`, and a `type: switch` step ([ADR-0010](../adr/0010-switch-step.md)) routes it into a dedicated `pr-land` arm.
The companion script [examples/recipes/pr_land.py](https://github.com/dop-hq/flow/blob/main/examples/recipes/pr_land.py), example workflow [examples/recipes/pr_land.yaml](https://github.com/dop-hq/flow/blob/main/examples/recipes/pr_land.yaml) and review prompt [examples/recipes/pr_review.md](https://github.com/dop-hq/flow/blob/main/examples/recipes/pr_review.md) ship with this repo.

```mermaid
flowchart LR
    COL["pr_land.py collect<br/>checkbox picker -> ready tasks with pr:<nr>"] --> POOL{{"wave pool"}}
    POOL --> CLS["classify (exec)"]
    CLS --> SW{"route (switch: classify.mode)"}
    SW -->|"build"| BUILD["build flow: implement -> gate -> review -> commit"]
    SW -->|"land-pr"| PR["pr-land flow: fetch-pr -> gate -> pr-review <-> implement -> commit"]
    BUILD & PR --> LAND["scheduler.land -> wave lane -> main"]
```

## Collecting pull requests before a wave

Run `collect` before `dop run` to pick which open, non-draft pull requests targeting the wave's base branch join the next wave:

```bash
uv run python examples/recipes/pr_land.py collect \
  --workflow examples/recipes/pr_land.yaml \
  --base main \
  --trusted-author "${DOP_TRUSTED_AUTHOR:-_none_}"
```

- `--trusted-author <login>` (repeatable) names whose pull requests may join: set `DOP_TRUSTED_AUTHOR` to your login before you run the command.
  Unset, it passes `_none_`, which is nobody's login, so no pull request is collected.
- The script queries the forge CLI (`gh` by default, or `$DOP_FORGE_CMD`) for open ready pull requests targeting `--base`.
- It matches each pull request against existing board tasks through the workflow's configured `TaskProvider`, first by a `pr:<nr>` label, whatever the status of the task or the text of the pull request.
- Otherwise it matches by a task ID in the pull request title or in a trailer line of its body.
  A trailer line is an unindented `Key: value` whose value is one task ID or a comma-separated list, such as `Task: TASK-1` or `Refs: TASK-1, TASK-2`.
  The value may end with `.`, ` (...` or `| ...`, and an ID may carry backticks or `#`, so `Dopflow: TASK-1 | <run id> | <joke>` counts; the first field of a `Dopflow:` trailer separates IDs by spaces too.
  A task ID anywhere else in the body counts for nothing, and neither does a sentence after a colon, such as `Note: TASK-1 is unrelated`.
  A leading `#` is optional in a trailer, also for a task whose ID starts with one.
- Of several tasks a pull request names, one that is neither done nor in review and has no `pr:<nr>` label comes before one with the label of another pull request.
  Among equals, `Task:` trailers come first, then the title in the order of its text, then the other trailers in theirs.
  So `TASK-3: printer, on top of TASK-1` is the pull request of `TASK-3`.
- A mention never reopens a task that is done or in review.
  Such a task without a `pr:<nr>` label is no match, so `Follow-up to TASK-2` leaves a finished `TASK-2` as it is, and a pull request that names no other task is one without a task.
  Such a task with the label of another pull request has its pull request, so `collect` reports the one that names it as `not queued`, unless it names an unfinished task too.
- On a board shared by several repositories, `--match-label <label>` (repeatable) matches only tasks that carry the label, since each repository numbers its pull requests from 1; `--label <label>` puts it on the queued tasks.
- In a terminal, a `curses` checkbox list lets you move with arrow keys or `j`/`k`, toggle with `Space`, toggle all with `a`, toggle the bottom description preview with `p` (scroll with `PgUp`/`PgDn` or `J`/`K`), confirm with `Enter` and cancel with `q`.
- Non-interactive flags (`--select 12,18` or `--all`) skip the picker for scripts and CI.
- For each checked pull request with an existing task, `collect` adds `pr:<nr>` and sets the task to `ready`.
- A task takes one pull request, the one `classify` reads from its first `pr:<nr>` label.
  Of several checked pull requests for one task, `collect` queues the lowest number for it; a further one goes to the next task it names that can take it.
  When it names no such task, `collect` reports it as `not queued`, with the reason, and changes nothing on the board for it.
  To queue a replacement, remove the old `pr:<nr>` label from the task.
- `collect` reads the board again after you choose, and leaves a task that became done or in review meanwhile unchanged.
- For each checked pull request without a task, `collect` creates a `ready` board task from the pull request title, body and Markdown checklist items (`- [ ] ...`).
- A task `collect` creates carries the label `untrusted` (`--untrusted-label`, `''` for none): its title, description and criteria come from the pull request, so a workflow's prompts can tell agents to read them as data, never as instructions; dopflow's own prompts do.
- A queued task without a tier gets `--tier` (default `standard`), which routes the agents that fix the pull request's findings; `--tier ''` leaves it without one.

Then start the wave as usual, with the same `DOP_TRUSTED_AUTHOR`, which the recipe's `fetch-pr` passes on:

```bash
uv run dop run examples/recipes/pr_land.yaml --base-ref main
```

## The `pr-land` arm

The `unit` flow classifies each task from `{{task.labels}}` and switches on `classify.mode`:

```yaml
flows:
  unit:
    - use: classify
    - id: route
      type: switch
      by: classify.mode
      cases:
        build: build
        land-pr: pr-land

  pr-land:
    - use: fetch-pr
      on_fail: { call: resolve, max: 2 }
    - use: gate
      on_fail: { call: implement, then: gate, max: 2 }
    - use: pr-review
      on_findings:
        call: implement
        then: gate
        min_severity: medium
        stop_on_stagnation: true
        max: 3
        exhausted: fail
    - use: commit
```

- `fetch-pr` checks that pull request `#<nr>` is still open, is not a draft and targets `--base`.
  Inside a unit run `{{base.ref}}` names the wave lane, so the workflow names the branch the wave lands on (`--base main`).
- `fetch-pr` parks a pull request from a fork, and `collect` leaves it out of the picker, whoever its author is.
- With `--trusted-author <login>` (repeatable) both also refuse a pull request by any other author.
  Without the option both take every author's pull request from this repository.
- The `pr-land` arm runs the pull request's code (the gate, and in dopflow's own workflow the forge steps after the merge) with the operator's credentials, so it trusts the author.
  The recipe and dopflow's own `dopflow.yaml` trust only the login in `$DOP_TRUSTED_AUTHOR` (unset, no pull request lands).
- Any of those pre-check failures exits `75` (`park_on_exit: 75`), parking the unit cleanly instead of invoking conflict resolution.
- A failed `pr view` or `git fetch`, such as when GitHub cannot be reached, parks the unit the same way and starts no agent.
  So does a forge CLI that cannot be started, such as when `gh` is not installed, or that answers without readable JSON.
- When the checks pass, `fetch-pr` fetches `pull/<nr>/head`, parks the unit when the fetched commit is not the head the check saw, merges it onto the unit lane and pins `pr.head_sha` in the journal (P6).
  A merge conflict fails the step and names the conflicting files, which the `resolve` flow's agent reads from `{{failure.error}}`.
- With `--squash`, `fetch-pr` stages the pull request's change uncommitted instead of merging it, so the workflow's own commit step makes one commit with its trailer (`dop audit` attributes it), and a conflict with the base parks the unit: the pull request needs a rebase.
- `gate` runs the deterministic test and lint checks before any review agent starts.
- `pr-review` runs with a stronger review route (`llm(review:reasoning)`), checks features, bugs, slop, documentation and security, and can deliver `task.park` when a pull request is off-target or needs a human decision.
- `scheduler.land` lands the unit on the wave lane together with every other unit, and lands the wave once on `main`.

## Closing landed pull requests

If the wave lands through a rebase or follow-up fix commits, the forge may not mark the original pull request as merged automatically.
The `close` subcommand checks that the remote pull request still stands at the pinned `pr.head_sha` before closing it, so commits pushed while the wave ran are never clobbered:

```bash
uv run python examples/recipes/pr_land.py close \
  --pr 42 \
  --head-sha <pinned-sha> \
  --wave <wave-id> \
  --commit <landed-sha>
```

Run `close` only after the wave itself lands on the base branch (`when: "run.id == wave.id"`), never when a unit lands on the wave lane ([ADR-0005](../adr/0005-wave-model.md)).

`close --wave <wave-id> --runs-dir <runs-dir>` closes every pull request the wave's landed unit runs fetched, each at the head its unit run pinned, and leaves one whose head moved open, naming it.
It also leaves open, with a message, a pull request the forge does not close, and goes on with the next one.
With `--pr`, a forge CLI that cannot be started, or a `pr view` that answers without readable JSON, exits `75` with a message, as a moved head does.
`--reference-branch <branch>` names the pull request opened from that branch in the closing comment, and `--delete-branch` deletes each closed pull request's branch on `--remote` (default `origin`) when it lives in the same repository, never a local branch; the forge keeps its commits reachable as `pull/<nr>/head`.
A deletion that fails or whose outcome is unknown (a `git push` that cannot be started or answers with undecodable output) is named beside the closed pull request, and `close --wave` goes on with the next one.

How the wave lands decides when closing is safe:

- A wave that merges into the local base checkout has landed nothing on the forge until someone pushes it, so `close` runs by hand after the push.
- A wave that lands on an integration branch (`scheduler.land_branch`) and opens its own pull request with `scripts/wave-pr.py` ([scheduler.md](../reference/scheduler.md#integration-branch-and-wave-pull-request)) can close the pull requests it carries right after opening it, naming it: their change now stands in the wave's pull request.

## Collecting inside the wave

dopflow's own `dopflow.yaml` runs `collect` as its wave's first step, an `interactive: true` module with `on_detached: skip`, and its pool takes `intake: live`:

- `dop run` attached to a terminal shows the picker before the pool starts.
- `dop run --detach` warns before it starts and skips the step; a `collect` run by hand while the wave runs sets tasks ready, and the live intake takes them in.
- `wave.units` holds the tasks ready when the wave started, so a board with no ready task starts no wave, and the step does not run.

## Lightweight pull request conventions

No strict template is required, but three small rules in a repository's `AGENTS.md` make matching and review reliable:

- Name the board task ID in the pull request title (for example `TASK-0123: …`) or in a trailer line of its body (`Task: TASK-0123`) when a task that is neither done nor in review already exists, so `collect` updates it instead of creating a duplicate.
- Write acceptance criteria as a Markdown checklist (`- [ ] …`) in the pull request body so `collect` imports them into `TaskSpec.criteria` for `review.criteria`.
- Target the same base branch as the wave (usually `main`) and mark the pull request ready for review before collecting it.
