# ADR-0008: One commit per writing node and merge landing

| | |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-12-15 |
| **Relates to** | [ADR-0001](0001-architecture.md), P1–P6; [ADR-0003](0003-optional-outputs.md); [ADR-0005](0005-wave-model.md); [ADR-0007](0007-audit-and-telemetry.md) |
| **Task** | TASK-0215 |

## Context

Today a lane in `dopflow.yaml` leaves its implementation uncommitted across `gate` and `review` loops, commits once at the end of `build`, and lands by rebasing onto the base and fast-forwarding (`--ff-only`).
When a rebase conflicts, `resolve-conflicts` folds its edits into the rebased commits, and TASK-0209 (`lane-commit-message` and `reword-last-commit`) rewords the lane's last commit so the journaled `commit.message` matches what lands.
Neither `dop audit` nor `evaluate-runs` can tell from git history what `implement` attempt 2, a review loop, a conflict resolution or a lane repair changed: intermediate attempts leave no commit of their own, rebasing rewrites commit hashes, and conflict resolutions merge into other steps' commits.

This ADR defines a three-level commit model: each writing node leaves one commit on the lane, each task lands as one `--no-ff` merge commit carrying `commit.message`, and an opt-in wave pull request (TASK-0213) summarizes the wave.
The research notes, code audit and ready-to-file follow-up tasks live in `docs/spikes/node-commits-and-merge-landing.md`, and real-git prototypes sit in `tests/test_node_commits_spike.py`.

```mermaid
flowchart LR
    B0[("base B0")] --> N1["build/implement#1"]
    N1 --> N2["build/implement#2"]
    B0 --> B1[("base B1")]
    N2 --> M_RES["resolve/resolve-conflicts#1"]
    B1 --> M_RES
    M_RES --> M_TASK["task merge commit (--no-ff, commit.message)"]
    B1 --> M_TASK
    M_TASK --> PR["wave PR (scripts/wave-pr.py, opt-in)"]
```

## Decision

### 1. Where node commits come from

Commit granularity is a workflow choice, because projects legitimately want different histories (one commit per writing node, one per task, or squashed).
Per [ADR-0001](0001-architecture.md) (*Where a feature goes*), the core builds the mechanism, the `WorkspaceProvider` performs the VCS write, and `workflow.yaml` chooses the mode:

```yaml
commits:
  mode: per-node          # manual (default) | per-node
  exclude: [".backlog"]   # pathspecs never staged by node commits (default [])
```

- `commits.mode: manual` (the default) creates no engine commits: workflows keep composing one-commit-per-task or squash commits from `exec` nodes ([ADR-0001](0001-architecture.md), Decision 2), and existing workflows and `local-dir` workspaces behave unchanged (P4).
- `commits.mode: per-node` instructs the engine to commit after every completed `worktree-write` node (`agent` or `exec` with exit status 0 and valid outputs) that left tracked or untracked changes outside `commits.exclude` or holds an in-progress merge (`MERGE_HEAD`).
- The engine invokes an optional `WorkspaceProvider.commit(ws, message, *, trailers, exclude)` method **before** appending `NodeCompletedEvent`, so `NodeCompletedEvent.head` records that node attempt's commit SHA directly and the engine core runs no `git` command (P5).
- `GitWorktreeProvider.commit` stages with `git add -A -- .` plus `:!<path>` for each entry in `exclude`, checks `git diff --cached --quiet` and `MERGE_HEAD`, returns `None` when nothing is staged and no merge is pending (no empty commits), and otherwise commits with `git commit --no-verify` so machine-local git hooks do not block intermediate ungated node commits (P4).
- A failed or waiting node produces no commit, leaving its worktree state for resume or `refs/dop/kept/*`.
- If a session commits on its own and leaves the worktree clean, `WorkspaceProvider.commit` makes no second commit and `NodeCompletedEvent.head` still records the moved `HEAD`.
- If `WorkspaceProvider.commit` raises an error, the node fails (`NodeFailedEvent`) rather than dropping the commit silently (P3).
- Adding optional `WorkspaceProvider.commit` bumps `CONTRACT_VERSION` minor version from `2.2` to `2.3`; `dop run` refuses `commits.mode: per-node` before the first node when the active workspace provider does not implement `commit` (such as `local-dir`).
- `dopflow.yaml` and `examples/build.yaml` adopt `commits.mode: per-node` (with `exclude: [".backlog"]` in `dopflow.yaml`).

### 2. Node commit message and fallback

- The engine reads the node's own optional `<module>.summary` output from **this attempt's** delivered outputs only, never from an earlier attempt's value.
- `<module>.summary` remains optional and never steers control flow ([ADR-0003](0003-optional-outputs.md)); writing modules (`implement`, `resolve-conflicts`, `lane-repair`, `repair`) declare `{name: <module>.summary, optional: true}`.
- A single-line summary of at most 72 characters, or a multi-paragraph summary with a blank line after its subject, is used verbatim.
- A single-paragraph summary longer than 72 characters is formatted with a word-boundary truncated subject (at most 72 characters, ending with `…`), a blank line, and the full original summary in the body, keeping `git log --oneline` readable without losing text.
- When `<module>.summary` is absent, blank or undeclared, the engine uses a deterministic fallback:
  - `<node_id>#<attempt>: <task_id>` for a normal writing node (for example `build/implement#2: TASK-0215`, or `<wave_id>` for a wave step without a task);
  - `<node_id>#<attempt>: merge <base.ref> into <lane.branch>` when finalizing `MERGE_HEAD` without a summary.

### 3. Trailer format

Node commits keep the single `Dopflow:` trailer convention and place `<node_id>#<attempt>` in field 3:

```text
Dopflow: <task_id> | <run_id> | <flow>/<step_id>#<attempt>
```

- Example node commit trailer: `Dopflow: TASK-0215 | 20261215-0647-6a22 | build/implement#2`.
- `<node_id>` is the full `<flow>/<step_id>` key that `events.jsonl` uses (`build/implement`, `resolve/resolve-conflicts`, `repair-lane/lane-repair`, `repair-base/repair`), avoiding collisions between flows; wave steps without a task put `<wave_id>` in field 1, as today.
- Task merge commits keep today's trailer form `Dopflow: <task_id> | <run_id> | <joke>` (or `Dopflow: <task_id> | <run_id>` without a joke), with no `<flow>/<step>#<attempt>` in field 3.
- Because a `<flow>/<step>#<attempt>` token matches `^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+#[1-9][0-9]*$` while jokes and freeform strings do not, readers distinguish node commits from task merge commits and legacy commits without adding a second trailer line, and older `dop audit` versions still read fields 1 and 2 cleanly.

### 4. Merge-based landing and the `--no-ff` task merge commit

Landing stays workflow content in `scheduler.land`, switching from rebase + `--ff-only` to merge-in + `--no-ff`:

```mermaid
flowchart TB
    MB["land/merge-base: git merge --no-commit base"] -->|"conflict"| RES["call resolve"]
    MB -->|"clean"| LG["land/gate"]
    LG -->|"fail"| RL["call repair-lane"]
    RES --> BC["land/base-clean"]
    RL --> BC
    LG -->|"ok"| BC
    BC --> MG["land/merge: ancestor check + --no-ff commit.message"]
    MG -->|"base moved"| MB
    MG -->|"ok"| BG["land/base-gate"]
    BG -->|"fail"| RB["call repair-base"]
    RB --> BC
```

- **Merge base into lane (`merge-base`):** `git merge --no-commit {{base.ref}}` replaces `git rebase {{base.ref}}`.
  When the base has not moved, git exits 0 ("Already up to date.") with no `MERGE_HEAD` and no commit is created.
  When the base moved and merges cleanly, `MERGE_HEAD` is finalized by `commits.mode: per-node` as `land/merge-base#<attempt>`.
- **Conflict resolution (`resolve`):** a conflicting `merge-base` leaves `MERGE_HEAD` and conflict markers and calls `resolve`:
  - `resolve-conflicts` resolves conflicts keeping both intents and leaves the commit to dopflow, so `commits.mode: per-node` finalizes `MERGE_HEAD` as a two-parent commit (`resolve/resolve-conflicts#1`) without rewriting any earlier node commit;
  - `merge-check` replaces `rebase-check` (`test ! -f "$(git rev-parse --git-path MERGE_HEAD)" && ! git grep -qE '^(<<<<<<<|>>>>>>>)( |$)' -- .`);
  - review findings loop back to `resolve-conflicts`, producing a separate follow-up commit (`resolve/resolve-conflicts#2`) rather than `git commit --amend`;
  - `commit-message` runs again against `git merge-base {{base.ref}} HEAD..HEAD` to refresh the journaled `commit.message`.
- **Semantic conflict repair (`repair-lane`):** when `land/gate` fails after a clean `merge-base`, `lane-repair` locates the latest merge commit with `m=$(git rev-list --merges -n 1 HEAD)` and, when non-empty, lists the base commits brought in via `git log "$m^1..$m^2"` (replacing the `@{1}` reflog lookup while still working on attempt 2+ after `repair-lane/lane-repair#1` adds a single-parent commit and handling a no-op `merge-base`), fixes the lane as `repair-lane/lane-repair#<attempt>`, passes gate and review, and refreshes `commit.message`.
- **Unified `commit-message`:** `build`, `resolve` and `repair-lane` share one read-only `commit-message` module that diffs `git merge-base {{base.ref}} HEAD` against `HEAD` and delivers `commit.message` to the journal without making or rewording a lane commit.
- **Ancestor guard and `--no-ff` merge (`land/merge`):** holding `access: base-write` and `lock: base`, `land/merge` first runs `git -C {{base.dir}} merge-base --is-ancestor HEAD {{lane.branch}}` so a base that moved while waiting for the lock fails cleanly back to `merge-base` (preserving the invariant that only a gated tree lands).
  It then runs `git -C {{base.dir}} merge --no-ff --no-commit {{lane.branch}}` followed by `git -C {{base.dir}} commit -q --no-verify -m {{commit.message}} --trailer "Dopflow: ..."` (because `git merge` has no `--trailer` flag and does not accept `-F -`).
  The resulting merge commit's tree is identical to the gated lane tip's tree, its first parent is the previous base tip, and its second parent is the lane tip.
- **Post-merge base repair (`repair-base`):** because `--no-ff` leaves `{{lane.branch}}` at `M^2` while `{{base.ref}}` is at `M`, `repair-base` starts with `git merge --ff-only {{base.ref}}` so the repair node commit (`repair-base/repair#<attempt>`) sits directly on `M`, refreshes `commit.message` for the repair, and lands through `base-clean` and `merge`.
- **First-parent usability and existing workspace mechanics:** `git log --first-parent` and `git bisect --first-parent` traverse only gated task merge commits while intermediate node commits need not pass the gate.
  `GitWorktreeProvider.carry_snapshot`, `diff_stats`, `base-clean` (`{{base.ref}}...{{lane.branch}}`), and `release` (`merge-base --is-ancestor` and `git branch -d`) all work across merge-in and `--no-ff` landing without change, verified in `tests/test_node_commits_spike.py`.

### 5. Fit with TASK-0213 and TASK-0209

- **TASK-0213 (integration branch and wave pull request):** the three levels compose without adding any forge or pull-request concept to the core (P4, P5):
  1. **Node commits** live on each unit lane (`dop/lane-<task>`).
  2. **Task merge commits** (`--no-ff`, carrying `commit.message`) land on the wave lane (`dop/wave-<wave-id>`) in a wave workflow, or on `scheduler.land_branch` in scheduler mode.
     In a wave workflow targeting a per-wave PR branch (`scheduler.land_branch: "wave/{{wave.id}}"`), the wave run's `land` flow fast-forwards `wave/{{wave.id}}` onto the wave lane (`when: "run.id == wave.id"`) so the PR's `--first-parent` history is one gated merge commit per task; for a shared long-lived integration branch or direct landing onto `main`, the wave's `land` flow may merge `--no-ff` instead.
  3. **Wave pull request** stays in opt-in workflow `exec` steps calling `scripts/wave-pr.py`.
     `update-pr` passes `--landed-commit $(git -C {{base.dir}} rev-parse HEAD)` (the task merge commit on the wave lane) rather than `$(git rev-parse HEAD)` (the unit lane tip); `scripts/wave-pr.py` already prefers `landed_sha` over `sha` from `dopflow.report.build_report`.
- **Units of several tasks (`units.by: parent` or `label`, [ADR-0005](0005-wave-model.md)):** with `land_per: task`, each task lands as its own `--no-ff` merge commit; with `land_per: unit`, the unit lands as one `--no-ff` merge commit whose second-parent chain holds every pass's node commits, each trailer naming its pass's task ID.
- **TASK-0209 (`lane-commit-message` and `reword-last-commit`):** superseded in `per-node` workflows because `commit.message` is never placed on a lane commit and reworded later; `resolve` and `repair-lane` simply re-run `commit-message` and `land/merge` places the latest journaled `commit.message` on the merge commit once.
  Workflows that stay on `commits.mode: manual` keep using `reword-last-commit` unchanged.

### 6. Readers that change and backward compatibility

Every reader keeps reading pre-ADR commits (single-parent, joke in field 3, or no trailer) and pre-ADR journals (no per-node `head`, no `attempt` on `NodeCompletedEvent`) with no migration:

| Reader | What changes | How existing commits and journals stay readable |
|---|---|---|
| `dop audit` (`src/dopflow/audit.py`) | Extend `_parse_trailer` to parse optional field 3 `<flow>/<step>#<attempt>` when it matches the node-attempt pattern; extend `_journaled_by` to return `(node_id, attempt)` (from an optional `attempt` field on `NodeCompletedEvent`, falling back to counting `NodeStartedEvent`s); add `node`, `attempt` and focused attempt details to `build_audit` JSON and `render_audit` text while keeping all existing keys. | Legacy trailers (`Dopflow: <task> \| <run> \| <joke>`, `Dopflow: <task> \| <run>`) parse with `node: null, attempt: null`; trailerless commits still resolve via `_journaled_by` on `ev.head`/`ev.base_head`; legacy journals without `NodeCompletedEvent.attempt` count `NodeStartedEvent`s. |
| `dop report` (`src/dopflow/report.py`) | Resolve `task["commit"]` to `landed_sha` (`ev.base_head`, carrying `commit.message`) when no `commit*` exec node ran, falling back to the last node `ev.head` before landing; attach per-attempt `commit` SHA to `duration_ms["attempts"]` and add `node_commits` (`[{node, attempt, sha, subject}]`) per task. | Journals with `commit*` exec modules or without `head`/`base_head` keep the existing `commit_node` -> time-window `_commit_of` -> `landed_sha` fallback; attempts without `ev.head` carry `commit: null`. |
| `evaluate-runs` (`.claude/skills/evaluate-runs/scripts/collect.py`) | Read the task's commit SHA from `dop report --json` first (falling back to `--grep` for legacy journals); run `git show --first-parent -m --numstat --format=` so LOC/file counts are always diffed against `^1` regardless of git config; compare the landed message against the **latest** journaled `commit.message` in `events.jsonl` rather than the first `outputs/*/commit.message.json` file; collect per-node commit metrics from `M^1..M^2` / `node_commits`. | `git show --first-parent -m --numstat` works identically on legacy single-parent commits and `--no-ff` merge commits; `events.jsonl` lookup falls back to `outputs/*/commit.message.json`; `--grep` fallback handles pre-`head` journals. |
| Notifiers (`src/dopflow/engine/landing.py`) | `RunLanded.commit` reports the landed `base_head` when present, falling back to `self._head_of(ws)` (re-anchoring stays valid because `M` and `M^2` share the same tree). | Workflows whose merge does not record `base_head` keep `self._head_of(ws)`. |
| `scripts/wave-pr.py` and docs (`workflow.md`, `scheduler.md`, `runs.md`, `api.md`, `CONTEXT.md`) | Update wave workflow examples so `update-pr` passes `--landed-commit $(git -C {{base.dir}} rev-parse HEAD)`; document `commits:`, merge landing, `WorkspaceProvider.commit` and node-level `dop audit`. | `scripts/wave-pr.py` already prefers `landed_sha` over `sha` and needs no breaking CLI change. |

## Premise check

| Premise | How this ADR holds it |
|---|---|
| P1 (opaque session) | Node commits run between sessions after a node ends ok, using only the workspace and declared `<module>.summary`; dopflow never inspects tool calls or runner internals. |
| P2 (deterministic, auditable, cross-session) | Deterministic per-node commits, trailers, `NodeCompletedEvent.head` and gated `--no-ff` merge commits belong between sessions and strengthen auditability. |
| P3 & ADR-0003 (objective signals) | `<module>.summary` stays optional and never steers; landing branches only on exit codes (`merge --no-commit`, `merge-check`, `gate`, `merge-base --is-ancestor`) and required outputs (`review.findings`, `commit.message`). |
| P4 (opt-in) | `commits.mode` defaults to `manual`; `--no-verify` avoids hidden local git hook side effects; landing and wave PR steps remain workflow opt-in. |
| P5 (adapter isolation) | Staging, path exclusions, `MERGE_HEAD` finalization and commits live in `GitWorktreeProvider.commit` behind `WorkspaceProvider`; the engine runs no `git` and carries no forge or PR concept. |
| P6 (continuity across sessions) | Immutable node commits recorded in the journal preserve every prior attempt's exact state across resumes and handovers without rebase history rewrites. |
| ADR-0005 & ADR-0007 | Fits wave lanes, multi-task units and Class A audit evidence (`events.jsonl` links every node commit and merge commit to its node attempt without Class C session logs). |

The four-question test: this design acts on no tool call or agent context (P1), keeps git operations inside `WorkspaceProvider` and forge steps outside the core (P5), branches only on exit codes and required declared outputs (P3), and changes no existing workflow without opting into `commits.mode: per-node` (P4).

## Considered options

- **Explicit `exec` commit steps after every writing node in `workflow.yaml`.**
  Rejected: every writing node across `build`, `resolve`, `repair-lane` and `repair-base` would need a paired commit step, cluttering flows and `dop diagram`; a separate `exec` step has its own `attempt.node`/`attempt.number` rather than the writing node's, cannot read `<module>.summary` dynamically without duplicating modules or adding engine context anyway, and shifts `NodeCompletedEvent.head` off the writing node onto a synthetic commit step.
- **Make `commits.mode: per-node` the default.**
  Rejected: breaks existing workflows whose `build` flow runs a `commit` step after `implement` (which would fail with a clean working tree) and breaks workflows using `local-dir` workspaces (violates P4).
- **Add a second trailer (`Dopflow-Node: <node>#<attempt>`).**
  Rejected: reverses the single-trailer consolidation (`Dopflow: <task> | <run> | <anything>`) when field 3 already exists and is strictly distinguishable from freeform jokes by `<flow>/<step>#<attempt>`.
- **Make `<module>.summary` a required output.**
  Rejected: violates [ADR-0003](0003-optional-outputs.md); a writing node that completed its work must not fail because the agent omitted a summary sentence.
- **Rebase the lane and still land with `--no-ff`.**
  Rejected: rebasing rewrites node commit SHAs (breaking `NodeCompletedEvent.head` references) and folds conflict resolutions into rewritten earlier commits, losing which node made which change.
- **Squash the lane into one commit on landing (TASK-0209's first design).**
  Rejected: destroys per-node history and defeats node-level `dop audit` and rework analysis in `evaluate-runs`.
- **Add `per-task` and `squash` modes to `commits.mode` in the core.**
  Rejected: single-point commits compose cleanly from existing `exec` steps under `commits.mode: manual` ([ADR-0001](0001-architecture.md), Decision 2).

## Consequences

- `dopflow.plugin.CONTRACT_VERSION` bumps from `2.2` to `2.3` with optional `WorkspaceProvider.commit`; existing `2.0`–`2.2` adapters keep loading.
- `NodeCompletedEvent` gains an optional `attempt: int | None` field (additive, backward-compatible) so journal lookup identifies `(node_id, attempt)` directly even on trailerless commits.
- `dopflow.yaml` drops `commit-with-message`, `lane-commit-message` and `reword-last-commit`, replacing `rebase`/`rebase-check`/`merge --ff-only` with `merge-base`/`merge-check`/`merge --no-ff` and `commits.mode: per-node`.
- When an operator merges a wave pull request on a forge, choosing a merge commit or fast-forward preserves all three levels on `main`, whereas a forge-side squash collapses them (the operator's choice, outside dopflow).
- Follow-up build tasks (labelled `adr:0008`, specified in `docs/spikes/node-commits-and-merge-landing.md`) deliver the implementation in order: workspace commit protocol and engine `commits:` setting, `dop audit` and `dop report` updates, `evaluate-runs` collector and notifier updates, and `dopflow.yaml` / prompts / docs migration.
