# ADR-0011: Runtime state lives outside the repository under the XDG state directory

| | |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-12-21 |
| **Relates to** | [ADR-0001](0001-architecture.md), P2, P4, P5; [ADR-0007](0007-audit-and-telemetry.md) |
| **Task** | TASK-0250 |

## Context

`<repo>/.dopflow/` holds two kinds of content today.
Project configuration (`workflow.yaml`, `prompts/`, `yard-tui.toml`) belongs in git.
Runtime state (`runs/`, `worktrees/`) is ephemeral, large and per machine.

Keeping both under one directory costs three things:

- `GitWorktreeProvider` writes `.dopflow/runs/` and `.dopflow/worktrees/` to `.git/info/exclude`, and `dop init` writes the same two lines to `.gitignore`; a project that ignores `.dopflow/` whole hides its own configuration from git, which `dop init` already has to warn about.
- Lanes are git worktrees nested inside the main checkout, so tools that walk the tree (editors, `grep`, test discovery, the agent's own file search) descend into every lane, and the provider has to set `GIT_CEILING_DIRECTORIES` so git does not walk out of a lane into the base repository.
- Runs accumulate in the repository tree with no owner that removes them; a deleted repository takes its runs along, but a repository that stays grows silently.

`paths.runs` and `paths.worktrees` in `policy.yaml` already let one machine put both directories elsewhere.
What is missing is a default that keeps them out of the repository, a key that maps a repository to its state, and a lifecycle for that state.

### Premise check

- **P4 (opt-in).** Writing under `~/.local/state` is dopflow's own storage, not the user's environment: no hook, credential, variable or board write changes.
  The move removes dopflow's two entries from `.git/info/exclude` and `.gitignore`, which is less intrusion than today.
  An existing repository keeps its current locations until the user runs `dop state migrate`, so no run or lane moves without a command that asked for it.
- **P5 (adapters know their own domain).** Where a lane lives is the `WorkspaceProvider`'s business (`worktrees_root`); the core hands it a directory.
  `.git/info/exclude`, `git worktree repair` and the common-dir are git detail and stay in `dopflow-git-worktree`.
  The core owns only the state layout, the repository key and the runs directory.
- **P2 (deterministic, auditable).** The state path is a pure function of the repository's main checkout, the environment and the policy, and `dop state path` prints it, so a run's location is never a guess.
- **P1, P3, P6** are not touched: no session, branch condition or handover changes.

Placement by the test for a new feature: the layout, the key and the lifecycle hold for every workflow and adapter, so they are **core**; the base directory is a machine choice, so it is **policy** (and an environment variable); the exclude rules stay in the **WorkspaceProvider plugin**.

## Decision

1. **State directory.**
   The state root is the first of these that is set:
   1. `DOPFLOW_STATE_DIR`;
   2. `paths.state` in `policy.yaml`;
   3. `$XDG_STATE_HOME/dopflow`;
   4. `~/.local/state/dopflow`.
   An empty or relative value is an error naming its source, never a silent fallback.

2. **Layout.**

   ```text
   <state-root>/repos/<repo-key>/
     repo.json        # {"path": "<main checkout>", "key": "...", "created": "...", "last_used": "..."}
     runs/<run-id>/   # journals, logs, outputs, as today
     worktrees/<lane>/
   ```

   `runs/` and `worktrees/` keep their contents and names.
   Only their parent changes, so a run directory is the same tree wherever it lives.
   `repo.json` is written when the key directory is first created and `last_used` is updated on every `dop run` and `dop resume`.

3. **Defaults for the paths.**
   `DEFAULT_RUNS` becomes `{state}/runs` and `DEFAULT_WORKTREES` becomes `{state}/worktrees`, with two new placeholders: `{state}` (the key directory above) and `{repo_key}`.
   `paths.runs` and `paths.worktrees` keep working and win over the state root, so a policy that sets them explicitly behaves as before.
   Precedence for one directory: `--runs-dir` flag, then `paths.runs` / `paths.worktrees`, then the state root.
   `feedback`, `evaluations`, `expectations` and the audit directories are versioned project records and stay under `{repo}`.

4. **Repository key.**
   The key is `<name>-<hash>`: `name` is the basename of the main checkout, lowercased and reduced to `[a-z0-9._-]`, and `hash` is the first 12 hex digits of the SHA-256 of the canonical path of the main checkout.
   The main checkout is what the `WorkspaceProvider` names through `main_checkout()` (the optional method `{repo}` already uses); the git provider derives it from `git rev-parse --git-common-dir`, so every linked worktree of one repository, and `dop` run from a subdirectory, share one key.
   A separate clone of the same remote has its own key and its own runs.
   A provider without `main_checkout()` falls back to the canonical path of the directory `dop` runs in.
   The path is canonical when symlinks are resolved (`Path.resolve`), so two spellings of one directory give one key.
   A directory that is not a git repository uses its own canonical path.
   The same function backs `{repo_key}`, so a policy template can name it.

5. **Move or rename of a repository.**
   The key follows the path, so a moved repository starts with an empty key directory and its old runs are orphaned, not lost.
   `dop state adopt <old-key>` moves (same filesystem) or copies the old key directory under the current key, rewrites `repo.json` and asks the `WorkspaceProvider` to repair its lanes for the new location (an optional `relocate_lanes()` method; the git provider runs `git worktree repair`).
   `dop state list` shows each key with its recorded path, whether that path exists, size and last use, which is how the old key is found.
   A stable ID stored in `.git/` was rejected (see below).

6. **Locating state from inside the repository.**
   Every command that reads runs (`dop status`, `dop report`, `dop tail`, `dop audit`, `dop resume`, `dop prune`) resolves the runs directory through the one function, `resolve_runs_dir`, and so follows the same precedence; `--runs-dir` stays as the explicit override.
   A new group prints what that function resolves:
   - `dop state path [runs|worktrees|root]` prints one absolute path and nothing else, for scripts and `cd "$(dop state path runs)"`;
   - `dop state show` prints the key, the repository path, the source of the base directory (`env`, `policy`, `xdg`, `legacy`) and the size of both directories;
   - `dop state list` and `dop state adopt` as above.
   `dop init` writes `paths.runs` only when a flag asks for it, and `examples/yard-tui.toml` reads the directory through `dop state path runs` instead of a repo-relative literal.
   A run's journal records the absolute runs directory it ran in, so a report from another checkout still finds it.

7. **A tracked `.dopflow/`.**
   With the default layout `<repo>/.dopflow/` holds only configuration: nothing dopflow writes at runtime lands in it, so the whole directory can be tracked.
   - The WorkspaceProvider writes no entry to `.git/info/exclude` when the worktrees directory lies outside the repository; it adds `.dopflow/runs/` and `.dopflow/worktrees/` only for the legacy locations that are inside the main checkout (derived from `runtime_suffixes`).
   - `dop init` stops writing `.gitignore` lines for the default layout; it adds them only when `paths.runs` or `paths.worktrees` points inside the repository.
   - The warning about a `.gitignore` that ignores `.dopflow/` whole stays, because that line now hides configuration for nothing.
   - The provider no longer needs `GIT_CEILING_DIRECTORIES` for the default layout, since a lane is not under the repository tree; the ceiling stays for a policy that nests lanes.
   - `dop state migrate` has the `WorkspaceProvider` remove the two legacy exclude entries it added, and only those, as part of `relocate_lanes()`; the core removes only the `.gitignore` lines `dop init` wrote.

8. **Migration of existing state.**
   - **Detection.** If `<repo>/.dopflow/runs/` or `<repo>/.dopflow/worktrees/` exists and the key directory does not, dopflow keeps using the legacy directories for that repository and prints one line per command saying so (`dop state show` names the source `legacy`).
     A fresh repository, or one without those directories, uses the external layout at once.
   - **Command.** `dop state migrate` moves `runs/` and `worktrees/` into the key directory, has the `WorkspaceProvider` repair its lanes through `relocate_lanes()`, rewrites absolute paths a journal recorded where it can (the journal is append-only, so it appends one `state_moved` event and rewrites nothing), has the provider remove its legacy exclude entries (see decision 7), removes the two `.gitignore` lines `dop init` wrote, and leaves the rest of `.dopflow/` alone.
     It refuses while a run is active or parked, naming it, and it is idempotent: a second call finds nothing to move.
     `--dry-run` lists what would move.
   - **Reading across both.** For one release, read commands look in the external runs directory first and in the legacy one second, so a run started before the migration stays visible to `dop report` and `dop audit` without a flag.
   - **Policy that sets paths.** A `paths.runs` or `paths.worktrees` set in `policy.yaml` is never migrated or overridden.
   - **Journal format.** The journal schema is unchanged apart from the one event; `CHANGELOG.md` records the changed default.

9. **Lifecycle and cleanup.**
   Four kinds of state, four owners:

   | State | Created by | Ended by | Reclaimed by |
   |---|---|---|---|
   | Lane worktree (`worktrees/<lane>`) | `WorkspaceProvider.create` for a lane | the scheduler releases it when its task lands, parks or fails, as today | release removes the worktree and keeps the branch; `dop prune --worktrees` removes a lane that no active run holds |
   | Run directory (`runs/<run-id>`) | `dop run` | the run closes (`done`, `failed`, `cancelled`) | `dop prune` by class and age (ADR-0007: Class C 14 days, B 30, A 90 by default) |
   | Key directory | the first `dop run` for a repository | never by itself | `dop prune --orphans`, `dop prune --all` |
   | Legacy directories | an earlier dopflow | `dop state migrate` | `dop prune` reads them as it reads the key directory |

   - **Release.** Automatic release is unchanged: it is the scheduler's lane release, and the journal records it.
   - **Orphaned lanes.** A lane is orphaned when its directory exists and no run in `runs/` that is active or parked names it, which is what a crash leaves behind.
     `dop prune --worktrees` lists such lanes first, and removes one only when it is clean and its branch is merged or pushed; a lane with uncommitted or unpushed work is reported and kept unless `--force` is given.
     After each removal the provider drops its own record of the lane (the git provider runs `git worktree prune`), so its list matches the disk.
   - **Runs.** `dop prune` is the retention command of ADR-0007 (TASK-0199): it never deletes an active or parked run, and it honours `--only-published`.
     It reads the key directory of the current repository by default.
   - **Orphaned repositories.** A key directory is orphaned when the path in its `repo.json` no longer exists or is no longer what the `WorkspaceProvider` names as the main checkout for that path; the core compares the recorded path with the provider's answer and knows no git detail.
     `dop prune --orphans` removes the runs and lanes of orphaned keys by the same retention rules as `dop prune`, and removes the key directory when it is empty; an orphan whose runs are still inside their retention window stays and is listed with the days left.
     `dop prune --all` applies retention to every key directory of the state root, orphaned or not.
     Both print what they would remove first and need `--yes` to remove, or `--dry-run` to stop after the list.
   - **Disk growth.** `dop run` and `dop state show` print the size of the key directory and warn once it passes `paths.state_warn` (default `10GiB`, policy key, `0` turns the warning off).
     dopflow never deletes on its own: retention is a command, so P4 holds and the deletion is auditable; a policy may schedule `dop prune` through the user's own cron or timer.
   - **Safety.** `dop prune` refuses a key directory without a readable `repo.json`, resolves every path before deleting and removes nothing outside the state root.

## Considered options

- **Keep `.dopflow/runs` and `.dopflow/worktrees` and only narrow the ignore rules.**
  This is the state today after the exclude entries were narrowed.
  It keeps lanes nested in the tree and the growth unowned; it stays the behaviour for a repository that has not migrated.
- **A hidden directory next to the repository (`../.<repo>-dopflow`).**
  Rejected: it writes outside the repository into a directory the user does not own, and breaks for a repository in a read-only parent.
- **A repository key from a stable ID stored in `.git/dopflow-id`.**
  It would survive a move, but it writes into `.git`, a fresh clone gets a new ID, a copied directory duplicates it, and a bare path hash needs no state to look up.
  A move is rare and `dop state adopt` recovers it.
- **A key from the remote URL.**
  Rejected: a repository without a remote has none, and two clones of one remote would share runs and lanes that belong to different checkouts.
- **A key from the repository's first commit.**
  Rejected for the same reason as the remote URL: every clone shares it.
- **Automatic retention inside `dop run`.**
  Rejected: deletion on a command that does not say so is surprising, and a deleted run cannot be audited (P4, ADR-0007).
- **`DOPFLOW_STATE_DIR` only, no `paths.state`.**
  Rejected: `policy.yaml` is where one machine's directories are set today, and the environment variable cannot be committed to a machine's policy.

## Consequences

- `<repo>/.dopflow/` can be tracked whole, with `workflow.yaml`, `prompts/` and `yard-tui.toml`, and no ignore rule is needed.
- Lanes are no longer under the repository tree, so tools that walk it no longer see them.
- `schema.py` gains `paths.state` and `paths.state_warn`, the two placeholders and new defaults; `paths.py` gains the key function and the state-root resolution; `docs/reference/policy.md` and `docs/reference/runs.md` describe them, and `CHANGELOG.md` records the changed default.
- The CLI gains `dop state` (`path`, `show`, `list`, `adopt`, `migrate`) and `dop prune` gains `--worktrees`, `--orphans` and `--all`; `docs/reference/cli.md` is regenerated.
- `GitWorktreeProvider._ensure_excluded` writes only for locations inside the repository, and `dop init` drops its default `.gitignore` lines.
- An existing repository sees no change until `dop state migrate`, so the default flips without moving a run.
- Disk use moves out of the repository into the home directory; `dop state show` and the size warning make it visible, and the three `dop prune` forms reclaim it.
- Follow-up tasks: the state root, key and `dop state` commands; the provider and `dop init` changes; `dop prune --worktrees`, `--orphans` and `--all` on top of TASK-0199; `dop state migrate`.
