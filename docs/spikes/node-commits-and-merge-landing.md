# Spike: Per-node commits and merge-based landing (TASK-0215)

Research notes, codebase audit, empirical git verification and follow-up build task specifications backing ADR-0008 (`docs/adr/0008-node-commits-and-merge-landing.md`).

## Codebase audit

### Current commit and landing path

- `dopflow.yaml`:
  - `build` runs `implement`, `gate`, `review`, `security-review`, `commit-message`, `commit-with-message` (via `scripts/commit.sh`).
  - `land` runs `rebase` (`git rebase {{base.ref}}`, calling `resolve` on conflict), `gate` (calling `repair-lane` on failure), `base-clean`, `merge` (`git -C {{base.dir}} merge --ff-only {{lane.branch}}`), `base-gate` (calling `repair-base` on failure).
  - `resolve` runs `resolve-conflicts`, `rebase-check`, `gate`, `review`, `lane-commit-message`, `reword-last-commit` (TASK-0209).
- `src/dopflow/engine/nodes.py` and `src/dopflow/engine/agent.py`:
  - Both record `heads = self._heads(lane_ws or ws, mod)` before running a node and attach `**self._moved_heads(lane_ws or ws, mod, heads)` (`head`, `base_head`) onto `NodeCompletedEvent`.
  - `_execute_module` then runs `_snapshot`, `_carry_snapshots`, `_post_attempt_comment` and `_deliver`.
  - Both `agent` and `exec` modules default to `access: worktree-write` in `src/dopflow/schema.py`.
- `src/dopflow/workspaces/git_worktree.py`:
  - `carry_snapshot` computes `old = merge-base(ref, base)` and `new = merge-base(HEAD, base)` and runs `git merge-tree --write-tree --merge-base=<old> <new> <ref>`. Verified empirically in `tests/test_node_commits_spike.py` to work identically after `git merge --no-commit <base>` + commit as after `git rebase <base>`.
  - `diff_stats` computes `fork = merge-base(HEAD, base)` and diffs `fork` against the worktree. Verified to report only the lane's changes after `merge-base`.
  - `release` checks `git status --porcelain`, `git merge-base --is-ancestor head base` and runs `git branch -d`. Verified to succeed cleanly after `git merge --no-ff`.
- `src/dopflow/audit.py`:
  - `_parse_trailer` splits `Dopflow:` on `|`, returning `(task_id, run_id)` and ignoring field 3+. Existing code already parses `(task_id, run_id)` from `Dopflow: <task> | <run> | <node>#<attempt>`.
  - `_journaled_by` scans `NodeCompletedEvent` for `sha in (ev.head, ev.base_head)` and returns `(run_id, task_id)`. Adding optional `attempt` to `NodeCompletedEvent` (with fallback to counting `NodeStartedEvent`s) lets journal lookup resolve `(node_id, attempt)` too.
- `src/dopflow/report.py`:
  - Tracks the first `exec` module whose name starts with `commit` (`commit_node`) to pick `lane_sha`, and the last `ev.base_head` as `landed_sha`.
  - `_commit` already falls back to `landed_sha` when no `commit*` module ran (added in TASK-0213), but does not yet fall back to the last node's `ev.head` for unlanded `per-node` runs, nor expose per-attempt commit SHAs or `node_commits`.
- `.claude/skills/evaluate-runs/scripts/collect.py`:
  - `run_commit` searches `git log --first-parent HEAD` (then `--branches`) by `--grep=<unit>` and author date window, then runs `git show --numstat --format= <sha>`. Passing `--first-parent -m` explicitly makes `--numstat` independent of user `diff.merges` config across both `--no-ff` merge commits and single-parent commits.
  - `agent_message` reads the **first** `outputs/*/commit.message.json` file alphabetically rather than the **latest** journaled `commit.message`, which breaks comparison whenever `resolve` or `repair-lane` regenerates `commit.message`.
- `src/dopflow/engine/landing.py`:
  - `_notify_run_ended` (`build_landed`) sets `RunLanded.commit = self._head_of(ws)`. Under `--no-ff` landing, `self._head_of(ws)` is the lane tip (`M^2`), whereas the landed commit on the base is `ev.base_head` (`M`).
- `scripts/wave-pr.py` and `docs/reference/scheduler.md`:
  - `scripts/wave-pr.py` already prefers `landed_sha` over `sha` from `build_report`.
  - The example `update-pr` command in `docs/reference/scheduler.md` passes `--landed-commit $(git rev-parse HEAD)` (the lane tip); under `--no-ff` landing it must pass `--landed-commit $(git -C {{base.dir}} rev-parse HEAD)`.

### Empirical git findings (`tests/test_node_commits_spike.py`)

1. `git merge` (tested on Git 2.53.0) has no `--trailer` flag and rejects `-F -` (exit 129).
   Landing with `--no-ff` and a `Dopflow:` trailer therefore runs:
   ```sh
   git -C "$base_dir" merge-base --is-ancestor HEAD "$lane_branch"
   git -C "$base_dir" merge --no-ff --no-commit "$lane_branch"
   git -C "$base_dir" commit -q --no-verify -m "$message" --trailer "Dopflow: $task | $run | $joke"
   ```
   (checking that `HEAD != $lane_branch` or `MERGE_HEAD` exists so an empty lane does not fail `git commit`).
2. `git add -A -- . ':!.backlog'` cleanly resolves unmerged index entries after `resolve-conflicts` edits conflicted files and leaves `.backlog/` unstaged; subsequent `git commit --no-verify` finalizes `MERGE_HEAD` into a two-parent merge commit `(lane_tip, base_tip)`.
3. `git show --first-parent -m --numstat --format= <sha>` produces identical, accurate file/LOC stats for both `--no-ff` task merge commits and legacy single-parent commits.

## Follow-up tasks

> **Board note:** This spike ran inside an isolated dopflow lane where `prompts/implement.md` forbids touching `.backlog/`, `scripts/commit.sh` excludes `.backlog/`, and `dopflow.yaml` has no `file-tasks` step (ADR-0001 P5; ADR-0005 Decision 7). Once ADR-0008 is accepted, file the five tasks below on the board (each carries its premises, dependencies and acceptance criteria).

### Task 1: Workspace commit protocol and engine `commits.mode: per-node`

- **Title:** Add optional `WorkspaceProvider.commit` and workflow `commits.mode: per-node`
- **Type:** `feature`
- **Labels:** `product`, `tier:standard`, `adr:0008`
- **Milestone:** `m-0`
- **Dependencies:** none
- **Premises:** `docs/adr/0001-architecture.md` (P1, P2, P3, P4, P5), `docs/adr/0003-optional-outputs.md`, `docs/adr/0008-node-commits-and-merge-landing.md`
- **Description:**
  Implement the workflow `commits:` configuration (`mode: manual | per-node`, default `manual`; `exclude: list[str]`, default `[]`) in `src/dopflow/schema.py` and `src/dopflow/validation.py`, add optional `WorkspaceProvider.commit(ws, message, *, trailers, exclude)` in `src/dopflow/protocols.py` (bumping `CONTRACT_VERSION` from `2.2` to `2.3`) and implement it in `src/dopflow/workspaces/git_worktree.py`.
  Under `commits.mode: per-node`, after every completed `worktree-write` node (`agent` or `exec`), before appending `NodeCompletedEvent`, the engine commits staged/unstaged/untracked work outside `exclude` or a pending `MERGE_HEAD` using `--no-verify`, the node's own attempt `<module>.summary` (formatted to a <=72-char subject when single-paragraph, or deterministic fallback `<node_id>#<attempt>: <task_id>` / `<node_id>#<attempt>: merge <base.ref> into <lane.branch>`), and trailer `Dopflow: <task> | <run> | <node_id>#<attempt>`.
  Clean worktrees without `MERGE_HEAD` make no commit; failed or waiting nodes make no commit; `dop run` refuses `commits.mode: per-node` on a workspace provider without `commit` before the first node; `NodeCompletedEvent` gains optional `attempt: int | None` (additive).
  Update `docs/reference/workflow.md`, `docs/reference/api.md` (via `protocols.py` docstrings) and `CHANGELOG.md`.
- **Acceptance criteria:**
  1. `workflow.yaml` accepts `commits.mode` (`manual` default, `per-node`) and `commits.exclude`; `dop validate` rejects unknown modes and `dop run` refuses `per-node` on `local-dir` before the first node.
  2. `GitWorktreeProvider.commit` stages changes excluding `commits.exclude`, skips empty commits when clean without `MERGE_HEAD`, finalizes `MERGE_HEAD` into a two-parent commit with `--no-verify`, and adds `Dopflow: <task> | <run> | <node_id>#<attempt>`.
  3. Message resolution reads only the current attempt's `<module>.summary`, wraps long single-paragraph summaries into a <=72-char subject plus full body, and falls back deterministically when absent or blank without failing the node (ADR-0003).
  4. `NodeCompletedEvent.head` records the node commit SHA and `NodeCompletedEvent.attempt` records the attempt; failed/waiting nodes create no commit.
  5. `CONTRACT_VERSION` is bumped to `2.3`, existing `2.0`–`2.2` adapters keep loading, and docs/tests pass.

### Task 2: `dop audit` resolves node commits and reports the node and attempt

- **Title:** `dop audit` reads `<node>#<attempt>` from `Dopflow:` trailers and journals to name the node that made each commit
- **Type:** `feature`
- **Labels:** `product`, `tier:standard`, `adr:0008`, `reporting`
- **Milestone:** `m-0`
- **Dependencies:** Task 1
- **Premises:** `docs/adr/0001-architecture.md` (P2, P5), `docs/adr/0007-audit-and-telemetry.md`, `docs/adr/0008-node-commits-and-merge-landing.md`
- **Description:**
  Update `src/dopflow/audit.py` so `dop audit <rev>` identifies the exact node and attempt when auditing a node commit:
  - `_parse_trailer` parses optional field 3 `<flow>/<step>#<attempt>` (`^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+#[1-9][0-9]*$`) and ignores freeform jokes or extra fields.
  - `_journaled_by` returns `(run_id, task_id, node_id, attempt)` by reading `NodeCompletedEvent.attempt` and falling back to counting `NodeStartedEvent`s in older journals.
  - `build_audit` keeps all existing JSON keys and adds `node`, `attempt` and a focused `node_attempt` record (route, model, duration, cost, prompt/log paths, outputs) when a node commit is audited; `render_audit` prints `· node <node>#<attempt>` in the header and shows the attempt summary alongside the narrowed report and journal.
  - Update `docs/reference/runs.md`.
- **Acceptance criteria:**
  1. `dop audit <node-commit>` extracts `(task, run, node, attempt)` from `Dopflow: <task> | <run> | <node>#<attempt>` and renders the node and attempt in plain text and `--json`.
  2. `dop audit <rev>` on a trailerless node commit resolves `(run, task, node, attempt)` from the journal (`ev.head`), including legacy journals without `NodeCompletedEvent.attempt`.
  3. `dop audit <rev>` on legacy commits (`Dopflow: <task> | <run> | <joke>`, `Dopflow: <task> | <run>`) and task merge commits stays backward-compatible with `node: null, attempt: null`.
  4. Tests cover node trailers, joke trailers, minimal trailers, trailerless lookup, legacy journals and `docs/reference/runs.md` is updated.

### Task 3: `dop report` and `RunLanded` notifier support per-node commits and `--no-ff` merge landing

- **Title:** `dop report` exposes per-attempt node commits and prefers the landed `--no-ff` merge commit for task summaries
- **Type:** `feature`
- **Labels:** `product`, `tier:standard`, `adr:0008`, `reporting`
- **Milestone:** `m-0`
- **Dependencies:** Task 1
- **Premises:** `docs/adr/0001-architecture.md` (P2, P5), `docs/adr/0005-wave-model.md`, `docs/adr/0007-audit-and-telemetry.md`, `docs/adr/0008-node-commits-and-merge-landing.md`
- **Description:**
  Update `src/dopflow/report.py` and `src/dopflow/engine/landing.py`:
  - In `build_report`, attach `commit` (`ev.head`) to each attempt in `duration_ms["attempts"]` and add `node_commits` (`[{node, attempt, sha, subject}]`) per task.
  - When a run has no `commit*` exec node, resolve `task["commit"]` to `landed_sha` (`ev.base_head`, carrying the task merge commit's `commit.message`) when landed, else the last node `ev.head` before landing; keep legacy `commit*` and `_commit_of` fallbacks intact.
  - Render per-attempt short SHAs in `render_report` and keep `run_summary_note` showing the task merge commit.
  - In `src/dopflow/engine/landing.py`, set `RunLanded.commit` from the landed `base_head` when present, falling back to `self._head_of(ws)`.
  - Update `docs/reference/runs.md`.
- **Acceptance criteria:**
  1. `dop report --json` includes per-attempt `commit` SHAs and `node_commits` per task, and resolves `task["commit"]` to the `--no-ff` landed merge commit (or last node `head` if unlanded) when no `commit*` module ran.
  2. Existing journals with `commit*` exec nodes or without `head`/`base_head` produce identical reports to today.
  3. `RunLanded.commit` reports the landed merge commit (`base_head`) when present, with review findings still re-anchored accurately.
  4. Tests cover `per-node` + `--no-ff` runs, unlanded `per-node` runs, legacy journals and `RunLanded`, and `docs/reference/runs.md` is updated.

### Task 4: `evaluate-runs` collector handles `--no-ff` merge commits, latest `commit.message` and per-node commit metrics

- **Title:** `evaluate-runs` collector reads `--no-ff` merge commits, latest journaled `commit.message` and per-node commits
- **Type:** `feature`
- **Labels:** `product`, `tier:standard`, `adr:0008`
- **Milestone:** `m-0`
- **Dependencies:** Task 3
- **Premises:** `docs/adr/0001-architecture.md` (P2), `docs/adr/0002-pdca-loop.md`, `docs/adr/0008-node-commits-and-merge-landing.md`
- **Description:**
  Update `.claude/skills/evaluate-runs/scripts/collect.py` and `tests/test_evaluate_runs_collector.py`:
  - Read the task's commit SHA from `dop report --json` first (falling back to `--grep=<unit>` only for legacy journals without `head`/`base_head`).
  - Use `git show --first-parent -m --numstat --format=` so LOC/file counts are always computed against `^1` on `--no-ff` merge commits and single-parent commits alike regardless of user git config.
  - Read the **latest** journaled `commit.message` from `events.jsonl` (falling back to `outputs/*/commit.message.json`) when computing `message_amended`, so regenerated messages from `resolve` or `repair-lane` compare accurately.
  - Collect per-node commit stats (count, node/attempt labels, per-node added/deleted lines) from `node_commits` / `M^1..M^2`.
- **Acceptance criteria:**
  1. `collect.py` measures accurate `added`, `deleted`, `files` and `usd_per_100_added` on both `--no-ff` merge commits and legacy single-parent commits.
  2. `message_amended` compares the landed merge commit body against the latest journaled `commit.message` (after `resolve` or `repair-lane`), not the first `outputs/*/commit.message.json` file.
  3. `collect.py` records per-node commit breakdown for `per-node` runs while keeping legacy runs readable without error.
  4. Tests in `tests/test_evaluate_runs_collector.py` cover `--no-ff` merge commits, regenerated `commit.message` after conflict resolution, and legacy single-parent runs.

### Task 5: Switch `dopflow.yaml`, prompts and landing docs to `commits.mode: per-node` and `--no-ff` merge landing

- **Title:** Switch `dopflow.yaml`, prompts and reference docs to `commits.mode: per-node` and `--no-ff` merge landing
- **Type:** `feature`
- **Labels:** `product`, `tier:standard`, `adr:0008`
- **Milestone:** `m-0`
- **Dependencies:** Task 1, Task 2, Task 3
- **Premises:** `docs/adr/0001-architecture.md` (P2, P3, P4, P5), `docs/adr/0005-wave-model.md`, `docs/adr/0008-node-commits-and-merge-landing.md`
- **Description:**
  Migrate `dopflow.yaml`, `examples/build.yaml`, `scripts/`, `prompts/`, `CONTEXT.md` and `docs/reference/scheduler.md`:
  - Enable `commits: { mode: per-node, exclude: [".backlog"] }` in `dopflow.yaml` and add optional `<module>.summary` outputs to `resolve-conflicts`, `lane-repair` and `repair`.
  - Remove `commit-with-message`, `lane-commit-message` and `reword-last-commit`; unify `prompts/commit-message.md` on `git merge-base {{base.ref}} HEAD..HEAD` and drop `prompts/lane-commit-message.md`.
  - Replace `rebase`/`rebase-check`/`merge --ff-only` with `merge-base` (`git merge --no-commit {{base.ref}}`), `merge-check` (`MERGE_HEAD` + conflict markers), ancestor-guarded `--no-ff` merge (`scripts/land-merge.sh` running `merge-base --is-ancestor`, `git merge --no-ff --no-commit`, `git commit --no-verify -m ... --trailer ...`), and fast-forward lane sync at the start of `repair-base`.
  - Update `prompts/implement.md`, `prompts/resolve-conflicts.md`, `prompts/repair-lane.md` (`m=$(git rev-list --merges -n 1 HEAD)` and, when non-empty, `git log "$m^1..$m^2"` instead of `@{1}` reflog), `prompts/repair-base.md` and `prompts/review.md`.
  - Update `docs/reference/scheduler.md` (including `update-pr` passing `--landed-commit $(git -C {{base.dir}} rev-parse HEAD)`) and `CONTEXT.md` (*Land*), and retire `tests/test_node_commits_spike.py` into real integration tests.
- **Acceptance criteria:**
  1. `dopflow.yaml` uses `commits.mode: per-node`, `merge-base`, `merge-check`, ancestor-guarded `--no-ff` merge carrying `commit.message`, and unified `commit-message` across `build`, `resolve` and `repair-lane`.
  2. Integration tests verify clean landing, conflict resolution (`resolve/resolve-conflicts#1` and `#2`), semantic repair (`repair-lane/lane-repair#1`), moved-base retry via ancestor guard, `repair-base`, `--first-parent` history, and lane release.
  3. Wave PR example in `docs/reference/scheduler.md` passes `--landed-commit $(git -C {{base.dir}} rev-parse HEAD)` and works with `scripts/wave-pr.py`.
  4. `dop validate dopflow.yaml`, `pytest`, `ruff`, `mypy` and `zensical build --strict` pass.

### Ready-to-run `backlog task create` commands

```bash
BACKLOG_CWD=$PWD backlog task create \
  "Add optional WorkspaceProvider.commit and workflow commits.mode: per-node" \
  --type feature -l product -l tier:standard -l adr:0008 -m m-0 \
  --ref docs/adr/0001-architecture.md --ref docs/adr/0003-optional-outputs.md --ref docs/adr/0008-node-commits-and-merge-landing.md \
  --description "Implement ADR-0008 Decisions 1-3. See docs/spikes/node-commits-and-merge-landing.md (Task 1). Premises: docs/adr/0001-architecture.md (P1-P5), docs/adr/0003-optional-outputs.md, docs/adr/0008-node-commits-and-merge-landing.md." \
  --ac "workflow.yaml accepts commits.mode (manual default, per-node) and commits.exclude; dop validate rejects unknown modes and dop run refuses per-node on local-dir before the first node" \
  --ac "GitWorktreeProvider.commit stages changes excluding commits.exclude, skips empty commits when clean without MERGE_HEAD, finalizes MERGE_HEAD into a two-parent commit with --no-verify, and adds Dopflow: <task> | <run> | <node_id>#<attempt>" \
  --ac "Message resolution reads only the current attempt's <module>.summary, wraps long single-paragraph summaries into a <=72-char subject plus full body, and falls back deterministically when absent or blank without failing the node (ADR-0003)" \
  --ac "NodeCompletedEvent.head records the node commit SHA and NodeCompletedEvent.attempt records the attempt; failed/waiting nodes create no commit" \
  --ac "CONTRACT_VERSION is bumped to 2.3, existing 2.0-2.2 adapters keep loading, and docs/tests pass"

BACKLOG_CWD=$PWD backlog task create \
  "dop audit reads <node>#<attempt> from Dopflow trailers and journals to name the node that made each commit" \
  --type feature -l product -l tier:standard -l adr:0008 -l reporting -m m-0 \
  --ref docs/adr/0001-architecture.md --ref docs/adr/0007-audit-and-telemetry.md --ref docs/adr/0008-node-commits-and-merge-landing.md \
  --description "Implement ADR-0008 Decision 6 (dop audit). See docs/spikes/node-commits-and-merge-landing.md (Task 2). Premises: docs/adr/0001-architecture.md (P2, P5), docs/adr/0007-audit-and-telemetry.md, docs/adr/0008-node-commits-and-merge-landing.md." \
  --ac "dop audit <node-commit> extracts (task, run, node, attempt) from Dopflow: <task> | <run> | <node>#<attempt> and renders the node and attempt in plain text and --json" \
  --ac "dop audit <rev> on a trailerless node commit resolves (run, task, node, attempt) from the journal (ev.head), including legacy journals without NodeCompletedEvent.attempt" \
  --ac "dop audit <rev> on legacy commits (Dopflow: <task> | <run> | <joke>, Dopflow: <task> | <run>) and task merge commits stays backward-compatible with node: null, attempt: null" \
  --ac "Tests cover node trailers, joke trailers, minimal trailers, trailerless lookup, legacy journals and docs/reference/runs.md is updated"

BACKLOG_CWD=$PWD backlog task create \
  "dop report exposes per-attempt node commits and prefers the landed --no-ff merge commit for task summaries" \
  --type feature -l product -l tier:standard -l adr:0008 -l reporting -m m-0 \
  --ref docs/adr/0001-architecture.md --ref docs/adr/0005-wave-model.md --ref docs/adr/0007-audit-and-telemetry.md --ref docs/adr/0008-node-commits-and-merge-landing.md \
  --description "Implement ADR-0008 Decision 6 (dop report and RunLanded). See docs/spikes/node-commits-and-merge-landing.md (Task 3). Premises: docs/adr/0001-architecture.md (P2, P5), docs/adr/0005-wave-model.md, docs/adr/0007-audit-and-telemetry.md, docs/adr/0008-node-commits-and-merge-landing.md." \
  --ac "dop report --json includes per-attempt commit SHAs and node_commits per task, and resolves task.commit to the --no-ff landed merge commit (or last node head if unlanded) when no commit* module ran" \
  --ac "Existing journals with commit* exec nodes or without head/base_head produce identical reports to today" \
  --ac "RunLanded.commit reports the landed merge commit (base_head) when present, with review findings still re-anchored accurately" \
  --ac "Tests cover per-node + --no-ff runs, unlanded per-node runs, legacy journals and RunLanded, and docs/reference/runs.md is updated"

BACKLOG_CWD=$PWD backlog task create \
  "evaluate-runs collector reads --no-ff merge commits, latest journaled commit.message and per-node commits" \
  --type feature -l product -l tier:standard -l adr:0008 -m m-0 \
  --ref docs/adr/0001-architecture.md --ref docs/adr/0002-pdca-loop.md --ref docs/adr/0008-node-commits-and-merge-landing.md \
  --description "Implement ADR-0008 Decision 6 (evaluate-runs). See docs/spikes/node-commits-and-merge-landing.md (Task 4). Premises: docs/adr/0001-architecture.md (P2), docs/adr/0002-pdca-loop.md, docs/adr/0008-node-commits-and-merge-landing.md." \
  --ac "collect.py measures accurate added, deleted, files and usd_per_100_added on both --no-ff merge commits and legacy single-parent commits" \
  --ac "message_amended compares the landed merge commit body against the latest journaled commit.message (after resolve or repair-lane), not the first outputs/*/commit.message.json file" \
  --ac "collect.py records per-node commit breakdown for per-node runs while keeping legacy runs readable without error" \
  --ac "Tests in tests/test_evaluate_runs_collector.py cover --no-ff merge commits, regenerated commit.message after conflict resolution, and legacy single-parent runs"

BACKLOG_CWD=$PWD backlog task create \
  "Switch dopflow.yaml, prompts and reference docs to commits.mode: per-node and --no-ff merge landing" \
  --type feature -l product -l tier:standard -l adr:0008 -m m-0 \
  --ref docs/adr/0001-architecture.md --ref docs/adr/0005-wave-model.md --ref docs/adr/0008-node-commits-and-merge-landing.md \
  --description "Implement ADR-0008 Decisions 4-5 in dopflow.yaml, prompts and docs. See docs/spikes/node-commits-and-merge-landing.md (Task 5). Premises: docs/adr/0001-architecture.md (P2-P5), docs/adr/0005-wave-model.md, docs/adr/0008-node-commits-and-merge-landing.md." \
  --ac "dopflow.yaml uses commits.mode: per-node, merge-base, merge-check, ancestor-guarded --no-ff merge carrying commit.message, and unified commit-message across build, resolve and repair-lane" \
  --ac "Integration tests verify clean landing, conflict resolution (resolve/resolve-conflicts#1 and #2), semantic repair (repair-lane/lane-repair#1), moved-base retry via ancestor guard, repair-base, --first-parent history, and lane release" \
  --ac "Wave PR example in docs/reference/scheduler.md passes --landed-commit \$(git -C {{base.dir}} rev-parse HEAD) and works with scripts/wave-pr.py" \
  --ac "dop validate dopflow.yaml, pytest, ruff, mypy and zensical build --strict pass"
```
