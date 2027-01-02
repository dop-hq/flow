# Projects

One file per machine names every project with its repositories, task boards, runs folders, lanes folders, handoff folder, and plugins.
Its default path is `~/.config/dop/projects.toml`, beside `~/.config/dop/policy.yaml`; `$DOP_PROJECTS` or `--file` selects another path.

## File format

```toml
plugins = []

[projects.example]
root = "~/projects/example"
folder = "~/projects/example/code"
runs = ["~/projects/example/work/runs"]
lanes = ["~/projects/example/work/lanes"]
checks = ["~/projects/example/work/checks"]
automation = ["~/projects/example/work/auto/engine"]
handoffs = "~/projects/example/home/handoffs"
plugins = ["example-dopflow"]

[projects.example.repos.code]
path = "~/projects/example/code"
workflow = "~/projects/example/code/dopflow.yaml"

[projects.example.repos.home]
path = "~/projects/example/home"

[projects.example.boards.EX]
board = "~/projects/example/home/.backlog"
repo = "code"
```

## Top-level keys

- `plugins`: list of machine-wide plugin names active in every project (default `[]`).
- `projects`: table mapping each project name to its project entry (required; at least one project).

## Project keys

Each `[projects.<name>]` table accepts these keys:

- `root`: root directory containing the project (optional; must be an existing absolute or `~`-relative directory).
- `folder`: default working directory when no task names a repository (optional; defaults to the first entry of `repos`).
- `repos`: table mapping each repository name to a directory path string or a table with `path` and optional `workflow` (required; at least one repository).
  - `path`: existing directory of the repository checkout.
  - `workflow`: path to the repository's `workflow.yaml` or `dopflow.yaml` file (relative paths are resolved from `path`; must be an existing file).
- `boards`: table mapping each task prefix (such as `TASK` or `FLOW`) to a board directory path string or a table with `board` and optional `repo` (default `{}`).
  - `board`: existing directory of the task board (for example the `.backlog` folder).
  - `repo`: repository name from `repos` or an existing directory path (defaults to `folder`).
  - Task prefixes are unique across all projects, case-insensitively.
- `runs`: list of runs directories or `*` glob patterns such as `~/projects/example/work/auto/*/runs` (default `[]`). The first non-glob entry is the project's primary writable runs directory; when omitted, `dop` uses `<root or folder>/.dopflow/runs` so projects never share a runs directory unless their entries say so.
- `lanes`: list of lanes directories or `*` glob patterns (default `[]`). The first non-glob entry is the project's primary writable lanes directory; when omitted, `dop` uses `<root or folder>/.dopflow/worktrees`.
- `checks`: list of test-run directories or `*` glob patterns (default `[]`).
- `automation`: list of path prefixes for automation-owned worktrees excluded from working trees (default `[]`).
- `handoffs`: existing directory where handoffs for the project are stored (optional).
- `evaluations`: existing directory for wave evaluations (optional). When set and `feedback` is omitted, the feedback file defaults to `<evaluations>/feedback.jsonl`.
- `feedback`: path to the project's feedback JSONL file (optional; parent directory must exist).
- `findings`: path to the project's residual findings JSONL file (optional; parent directory must exist).
- `audit`: existing directory for skill audit CSVs (optional).
- `audit_checks`: existing directory for skill audit check files (optional).
- `yard`: whether `dop yard follow` sends this project's runs to the hosted yard (optional; `false` by default). Accepts a boolean (`yard = true`) or a table (`[projects.<name>.yard]` with `send = true` and optional `details = true`).
- `plugins`: list of plugin names active in this project only (default `[]`).

## Project resolution

Every `dop`, `dop yard`, and `dop burst` command resolves its active project from `~/.config/dop/projects.toml`:

1. `--project NAME` selects that project from any directory and wins over the current folder.
2. Otherwise, the command matches the current directory (or `--repo`) — resolving subfolders and linked git worktrees to their main checkout — against each project's `repos`, then `folder`, then `root`.
3. `dop run`, `dop plan`, and `dop resume` without an explicit workflow path take the `workflow` configured on the matched repository entry.
4. Outside every listed project, `dop run` without a workflow path starts nothing and explains how to add the project or pass a workflow path; passing an explicit workflow path works as before.

## Validation and errors

`dop projects --check` validates the file and prints a summary.
Every path in `root`, `folder`, `repos`, `boards`, `runs`, `lanes`, `checks`, `handoffs`, `evaluations`, `audit`, and `audit_checks` (and the parent directory of `feedback` and `findings`) is checked on load; for a `*` glob pattern, the concrete directory before the first wildcard must exist.
A folder or workflow file that does not exist, an unknown key, or a name, repository, or task prefix used twice is reported with the file path and 1-based line number where it stands.

## Console integration

`dop projects --names` prints the project names as a JSON list, which a `yard-tui` manifest can pass to `[switch].command`.
Adding a project to `~/.config/dop/projects.toml` makes it appear in the console on the next start without editing any other file or installing anything in the project.
