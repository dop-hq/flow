# dopflow (`dop`)

[![CI](https://github.com/dop-hq/flow/actions/workflows/ci.yml/badge.svg)](https://github.com/dop-hq/flow/actions/workflows/ci.yml)

**Deterministic Orchestration Pipeline** for coding agents.

> Deterministic orchestration for nondeterministic colleagues.

<!-- --8<-- [start:intro] -->
`dopflow` separates **what** runs from **where** and **how** it is billed:

1. **Workflow (`workflow.yaml`)**: checked into your repo; a provider- and cost-agnostic typed graph of `exec` and `agent` nodes, composed by flows with `pool` and `subflow` control steps.
   A review is a role, not a node type: an `agent` or `exec` module that declares `outputs: [review.findings]`.
2. **Pluggable adapters**: small Python `Protocol`s (`TaskProvider`, `WorkspaceProvider`, `RunnerAdapter`, `SandboxProvider`) discoverable via `entry_points`.
   An adapter imports dopflow only through `dopflow.plugin`, the provisional public API in `0.x`; `dopflow.plugin.CONTRACT_VERSION` (MAJOR.MINOR) versions these protocols; each adapter declares the version it was built against as the class attribute `contract_version`, and dopflow refuses an adapter of another major version or a newer minor version when it loads it, so `dop run` stops before its first node. `dop plan` lists the loaded adapters with their versions.
   `dopflow.testing` holds fakes and contract test kits (`CONTRACT_CHECKS`, `TASK_PROVIDER_CONTRACT_CHECKS`, `WORKSPACE_PROVIDER_CONTRACT_CHECKS`) for runner adapters, task providers and workspace providers.
3. **Local policy (`~/.config/dop/policy.yaml`, falling back to `~/.config/dopflow/policy.yaml`)**: subscription and API-key accounts, quota headroom, routes, and deterministic A/B experiments (`hash(task.id)`).
<!-- --8<-- [end:intro] -->

## Cost

A claude session reports its dollar cost; an agy session reports tokens only, so its cost is unknown.
An account in the policy may set `prices` per model, in US dollars per million tokens for `input`, `output` and `cache_read` (thinking tokens cost the output price unless `thinking` prices them):

```yaml
accounts:
  agy-gemini:
    harness: agy
    prices:
      gemini-4-neon-medium: { input: 1.25, output: 10.0, cache_read: 0.125 }
```

For a session whose runner reports no dollar cost and whose model has a price, dopflow estimates the cost from the reported tokens and journals it as `cost_usd_estimated`, apart from the measured `cost_usd`.
`dop report`, `dop status` and `dop run --log` show it as `~$0.0400 est.` and keep the estimated total apart from the measured one; a session without a price stays unknown.
dopflow ships no prices: they change, and they belong to your policy ([Policy](docs/reference/policy.md#billing-and-prices)).

<!-- --8<-- [start:quickstart] -->
## Installation

Every runner adapter, task provider and workspace provider is a distribution of its own, installed through an extra of `dopflow` (`claude`, `agy`, `yaml`, `backlog-md`, `git-worktree`, `dir`, or `all`).
`dopflow` depends on `dopflow-yaml` and `dopflow-dir`, so every install has a task provider and a plain-directory workspace, and no runner harness.

```bash
uv tool install "dopflow[all] @ git+https://github.com/dop-hq/flow"                       # every runner, task and workspace provider
uv tool install "dopflow[claude,backlog-md,git-worktree] @ git+https://github.com/dop-hq/flow"  # pick individual extras
uv tool install git+https://github.com/dop-hq/flow                              # core with yaml and dir only (no harness)
```

A `dop run` whose workflow needs a provider that is not installed — including `git-worktree` inside a git repository — stops before its first node and names the extra to install.
To work on dopflow itself, `uv sync` in a clone installs the core and all six adapter packages from `packages/`.

## Quickstart

Run the demo first: `examples/demo/` holds a workflow, a board with one task and the code the task changes.
An agent implements the task, a test gate sends a failure back to it, and the commit lands.
**A run calls a paid agent**: it uses the account your harness CLI (`claude` or `agy`) is logged in to.
The demo needs no policy file and runs in a scratch repository, so your clone stays as it is.
In a clone of dopflow:

```bash
uv sync
clone="$PWD" && demo="$(mktemp -d)" &&
  cp -r examples/demo/. "$demo" && cd "$demo" &&
  git init -q && git add -A && git commit -qm demo &&
  uv run --project "$clone" dop run workflow.yaml --harness claude --log &&
  git log --oneline
cd "$clone"
```

A clone installs both harness adapters, so `--harness claude` or `--harness agy` picks one; with a single adapter installed the option can be left out.

To look at the demo without calling an agent, and to run the tests of dopflow:

```bash
uv run dop validate examples/demo/workflow.yaml
uv run dop diagram examples/demo/workflow.yaml --format mermaid
uv run pytest
```

`dop --install-completion` sets up shell completion for bash, zsh, fish and PowerShell.

In a repository of your own, `dop init` writes a starter workflow under `.dopflow/` and the runs and worktrees paths to your policy; `dop validate .dopflow/workflow.yaml` checks it.
`dop run <workflow.yaml> --only <task-id>` runs one task in its own lane; `dop run <workflow.yaml>` works through the board.
<!-- --8<-- [end:quickstart] -->

## Reference

- [Architecture](docs/reference/architecture.md): layers, core components, and the plugin sockets with their entry-point groups.
- [Workflow](docs/reference/workflow.md): modules, flows, placeholders, outputs, edges and loops, validation.
- [Tasks](docs/reference/tasks.md): board providers, status map, intake, start rules, units, transitions, criteria, comments.
- [Scheduler](docs/reference/scheduler.md): waves, lanes, concurrency, account limits and quota waits, landing and the resolve flow, lane release.
- [Policy](docs/reference/policy.md): accounts, routes, how a node's model and effort follow from its tier, experiments, enforcement.
- [Shell completion](docs/reference/shell-completion.md): setup, what completes and its limits.
- [Runs](docs/reference/runs.md): run ids, the run directory and journal, `dop run --log`, `dop status`, `dop tail`, `dop session`, `dop report`, `dop audit`, `dop feedback`, `dop compare`, `dop expectations`.

## Architecture

- [ADR-0001: Architecture & premises](docs/adr/0001-architecture.md): the premises every design decision is checked against
- [ADR-0002: Process-accompanying PDCA loop](docs/adr/0002-pdca-loop.md)
- [ADR-0003: Optional outputs never steer](docs/adr/0003-optional-outputs.md)
- [ADR-0004: Evidence, not enforcement](docs/adr/0004-evidence-not-enforcement.md) (proposed)
- [ADR-0005: One wave run fans out a pool step per unit](docs/adr/0005-wave-model.md)
- [ADR-0006: CEL is the one language for dopflow's rules](docs/adr/0006-rule-language.md) (proposed)
- [ADR-0007: Audit classes, retention, integrity and telemetry export](docs/adr/0007-audit-and-telemetry.md)
- [ADR-0008: One commit per writing node and merge landing](docs/adr/0008-node-commits-and-merge-landing.md) (proposed)
- [ADR-0009: External PM agent above waves with file-backed memory](docs/adr/0009-pm-agent.md)
- [ADR-0010: A switch step runs one flow per value of an enum output](docs/adr/0010-switch-step.md)
- [ADR-0011: Runtime state lives outside the repository under the XDG state directory](docs/adr/0011-external-runtime-state.md) (proposed)
- [ADR-0012: A session learns dopflow's commands from the command and an engine-written contract](docs/adr/0012-session-commands.md) (proposed)
- [ADR-0013: A parallel step runs several read-only agent modules at the same time](docs/adr/0013-parallel-step.md) (proposed)
