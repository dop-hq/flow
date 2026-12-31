# Architecture

dopflow starts sessions on external runners and decides what happens between them: which step runs next, in which lane, on which account, and what the journal records.
Inside a session belongs to the runner ([ADR-0001](../adr/0001-architecture.md) draws that line and states the premises behind it).

## Layers

Three places keep three questions apart:

- **What** runs: `workflow.yaml` and its prompts, checked into the project repo and free of accounts and costs ([workflow.md](workflow.md)).
- **How** it runs: the adapters, which reach the board, the workspace, the runners and the sandbox ([Plugin sockets](#plugin-sockets)).
- **Where and at whose cost**: `policy.yaml` on the machine, with accounts, routes, experiments and enforcement ([policy.md](policy.md)).

```mermaid
flowchart TB
    subgraph REPO["project repo: what runs"]
        WF["workflow.yaml + prompts"]
    end
    subgraph LOCAL["machine: where, at whose cost"]
        POL["policy.yaml"]
    end
    subgraph CORE["dopflow core"]
        SCH["schema.py + validation.py"]
        SCD["scheduler.py"]
        ENG["engine/ (StepEngine)"]
        RTE["routing.py (PolicyRouter)"]
        JRN["journal.py (events.jsonl)"]
    end
    subgraph ADP["adapters: how it runs"]
        TP["TaskProvider"]
        WP["WorkspaceProvider"]
        RA["RunnerAdapter"]
        SB["SandboxProvider"]
    end
    WF --> SCH
    POL --> SCH
    SCH --> SCD
    SCD -->|"one StepEngine run per unit"| ENG
    SCD --> TP
    ENG <--> RTE
    ENG --> JRN
    ENG --> TP
    ENG --> WP
    ENG --> RA
    ENG --> SB
```

## Components

The core is the package `dopflow` without its adapters:

- `schema.py` parses `workflow.yaml` and `policy.yaml` into Pydantic models and checks the graph; `validation.py` adds the checks that read prompt files.
  `workflow_files.py` reads a workflow file before the models see it: the bases it `extends`, its environment variables and which file states each key ([workflow.md](workflow.md#extending-a-workflow)).
- `scheduler.py` runs `dop run` without `--only` on a workflow without a pool: it asks the task provider for the units the intake admits and runs one `StepEngine` run per unit, each in its own lane ([scheduler.md](scheduler.md)).
- `engine/` holds `StepEngine`, which walks one task through the entry flow and the land flow: steps, edges and loops, agent and exec nodes, declared outputs, task transitions, and resume from the journal.
  Its `wave` module runs a wave workflow as one wave run whose pools start one `StepEngine.run` per unit ([scheduler.md](scheduler.md#waves)).
- `routing.py` holds `PolicyRouter`, which picks an account, model and experiment arm for each agent node from the policy.
- `journal.py` appends every event of a run to `events.jsonl` and rebuilds the run's state from it on resume ([runs.md](runs.md)).
- `jsonl.py` reads and appends the line-per-record files under the runs directory, so a half-written last line never ends up inside one ([runs.md](runs.md#the-journal)).
- `ownership.py` holds the file locks by which one process owns a run, its lane and the runs directory ([runs.md](runs.md#run-ownership)).
- `slots.py` holds the file locks by which every `dop` process of a machine shares the `max_concurrent` of an account and the counts under `locks` ([policy.md](policy.md#limits-across-runs)).
- `board.py` runs the local Unix-socket broker (`$DOP_SOCKET`) that serves `dop board` to agent sessions from the `TaskProvider`: it validates, serialises and journals live writes, and answers `search` and `show` without the board lock or a journal event ([tasks.md](tasks.md#agent-board-channel)).
- `rulings.py` holds the one rule for which paragraphs of a task's notes are rulings, shared by the prompts (`engine/context.py`) and `dop board show`, and the mark that names the session which wrote a note ([tasks.md](tasks.md#who-wrote-a-note)).
- `git_read.py` calls git for reading so that it starts no program the git configuration names ([runs.md](runs.md#programs-git-would-start)); `dopflow.plugin` exports it.
- `rules.py` decides a task's canonical status, the intake and the units ([tasks.md](tasks.md)).
- `findings.py` gives each review finding its id and checks that a verdict names a finding of the run ([workflow.md](workflow.md#finding-ids-and-verdicts)); `findings_store.py` and `findings_view.py` collect residual findings from journals and power `dop findings` ([runs.md](runs.md#dop-findings)).
- `report.py`, `audit.py`, `tail.py` and `session_view.py` read journals for `dop report`, `dop audit`, `dop tail` and `dop session`, and `session_outline.py` builds the [`dop session outline`](runs.md#dop-session-outline) document from the read models of `run_read.py`; `diagram.py` renders a workflow for `dop diagram`.
- `diff_command.py` is `dop diff`: it picks from a run's journals its lane or its landed commit and prints the diff the `WorkspaceProvider` reads ([runs.md](runs.md#dop-diff)).
- `run_read.py` reads a wave or run from its journals into read models (lanes, attempts, prompts, session logs), and a workflow for review with its modules, prompt templates, output readers, `dop validate` findings and routing, for companion tools such as a live wave view; `dopflow.plugin` exports them.
- `feedback.py` reads and appends the human verdicts of `dop feedback` and aggregates them for the reports, `compare.py` sets experiment arms side by side for `dop compare`, and `expectations.py` reads the expectation files and resolves a wave run's range for `dop expectations` ([runs.md](runs.md#dop-expectations)), and `skill_audit.py` sums the skill audit rows for `dop skill-audit` ([runs.md](runs.md#dop-skill-audit)).
- `cli.py` is the `dop` command.
  It imports what a command needs when that command runs, so a tab press stays quick.
  `choices.py` holds the values its options take, and `completion.py` the value completers, and `completion_shells.py` the shell protocols ([shell-completion.md](shell-completion.md)).

Test commands such as `pytest` stay external: an `exec` node runs them, and dopflow reads their exit code and declared outputs.

## Plugin sockets

The core reaches every adapter through a protocol in `dopflow.protocols` and an entry-point group, never by importing it by name; `tests/test_core_adapter_imports.py` holds the core to that.
An adapter in turn imports dopflow only through `dopflow.plugin`, the public API that re-exports every protocol, model and helper an adapter needs; every other module is private ([API](api.md)).
`tests/test_plugin_public_api.py` holds the built-in adapters to that.

| Protocol | Entry-point group | Built in | Chosen by |
|---|---|---|---|
| `TaskProvider` | `dopflow.task_providers` | `yaml` (`dopflow`, extra `yaml`), `backlog-md` (`dopflow[backlog-md]`) | `tasks` in `workflow.yaml` ([tasks.md](tasks.md)) |
| `WorkspaceProvider` | `dopflow.workspace_providers` | `git-worktree` (`dopflow[git-worktree]`), `dir` (`dopflow`, extra `dir`) | the repo: `git-worktree` in a git repository, else `dir` ([scheduler.md](scheduler.md)) |
| `RunnerAdapter` | `dopflow.harnesses` | `claude` (`dopflow[claude]`), `agy` (`dopflow[agy]`) | an account's `harness` in `policy.yaml` ([policy.md](policy.md#accounts)) |
| `SandboxProvider` | `dopflow.sandboxes` | `none` | `enforcement.sandbox` in `policy.yaml` ([policy.md](policy.md#sandbox)) |
| CLI subcommand | `dop.commands` | none (optional companion tools such as `dop-burst` and `dop-yard`) | installed distribution exposing `dop.commands` |

A `RunnerAdapter` may also offer `LogDecoder`, which `dop tail` uses to show its session log line by line, `LogReader`, which `dop session log` uses to show a whole session log as steps, and `SessionStatsReader`, which `dop feedback --from-session` uses to read what a session took.
Every runner adapter, task provider and workspace provider is a distribution of its own in the repository's uv workspace under `packages/` (`dopflow-claude`, `dopflow-agy`, `dopflow-yaml`, `dopflow-backlog-md`, `dopflow-git-worktree` and `dopflow-dir`), installed through an extra of `dopflow` or through `dopflow[all]`.
`dopflow` holds no adapter modules itself and depends on `dopflow-yaml` and `dopflow-dir`, so every install has a task provider and a plain-directory workspace.
A run whose workflow needs a provider that is not installed — including `git-worktree` inside a git repository, which never falls back to `dir` — stops before its first node and names the extra that provides it.
`dopflow.harnesses` keeps what runner adapters share (`base`) and the harness registry, and `dopflow.plugins` holds the task and workspace provider registries.
Every adapter distribution runs its protocol's contract test kit from `dopflow.testing` in its own tests, and the core tests run against fakes.
`CONTRACT_VERSION` versions the protocols, and the registries check every adapter against it ([API](api.md)).
