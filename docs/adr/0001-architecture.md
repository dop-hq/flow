# ADR-0001: dopflow — architecture and premises

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Package** | `dopflow` · CLI `dop` (*Deterministic Orchestration Pipeline*) |

**Amendments**

| Changes | By | What changed |
|---|---|---|
| P3 | [ADR-0003](0003-optional-outputs.md) | An optional output never steers. |
| Decisions 1 and 3 | TASK-0019 | A review is a role, so there is no `review` node type and no `ReviewAdapter`. |
| Decisions 3 and 6 | 2026-12-10 | Every adapter ships as a distribution of its own, and the plugin protocols are a versioned public API. |
| Decision 3 | TASK-0128, 2026-12-11 | Routing is no plugin protocol. |
| Decision 1 | [ADR-0005](0005-wave-model.md) | The control step `file-tasks` hands a node's task drafts to the `TaskProvider`. |
| The test for a new feature | 2026-12-12 | A feature lives in one of five places, found by questions in a fixed order. |
| Context, Decision 5 | 2026-12-12 | Whether an account runs in automatic routes is the policy's choice (`opt_in`), not a runner adapter's; no harness has a special place. |

## Context

Autonomous coding builds mix deterministic engineering steps (worktree isolation, test runs,
commits, push gates) with LLM steps (planning, implementation, review). Every runner that performs
an LLM step (`claude`, `agy`, …) already is its own loop: it picks tool calls, manages
context, spawns subagents, checks its own work. An orchestrator that reaches into that loop
becomes a harness wrapped around harnesses, and an intrusive one.

dopflow is a Python workflow engine that orchestrates those runners: declarative, statically
validated, crash-safe through an append-only journal, measurable through deterministic A/B
experiments, and rendered 1:1 as a diagram.

## The line

A **session** is one invocation of a runner for one node: a request goes in, a result comes out.
Inside a session belongs to the runner. Between sessions belongs to dopflow: what runs next, where,
on which subscription, which gate passed, what is recorded, how work continues after a stop.

## Premises

These decide what belongs in dopflow. They outrank convenience: a change that breaks one needs a
new ADR, not a workaround.

**P1. A session is opaque.**
dopflow sees a session only through its adapter: prompt, workspace, model, access level and resume
reference in; end kind, declared outputs, usage and session reference out. Whether a runner is a
single agent or an orchestrator of its own is invisible to dopflow, so every LLM node is an `agent`
node. The access level is the node's declared intent; an adapter may map it onto the runner's
native means. To act on a running session (interrupt, send a message, hand it to a person, move a
run to another runner), dopflow calls the **capabilities** the adapter advertises and nothing else.

**P2. dopflow decides only what must be deterministic, auditable or cross-session.**
Step order, gates, routing across accounts and quotas, workspaces and lanes, task lifecycle, the
journal, resume, experiments.

**P3. Control flow branches only on objective signals.**
Exit codes and declared, schema-valid outputs. A declared output that is missing or invalid fails
the node; only an explicit empty value means "nothing found". Every loop is bounded (`max >= 1`);
a loop that runs out of attempts hands the task to a person through a configured transition.

**P4. dopflow is opt-in.**
dopflow changes the user's environment (hooks, sandboxes, credentials, environment variables,
board writes on the user's behalf) only where the user configured it at setup. Enforcement of
access levels is a feature with pluggable providers (`none`, `bwrap`, `landlock`, harness-native),
configured per machine in `policy.yaml`. `dop plan` shows, per node, how its access level is
actually enforced, so an unenforced `read-only` is visible as such.

**P5. Each adapter knows only its own domain.**
Board details live in the `TaskProvider`, workspace details in the `WorkspaceProvider`, runner
details in the runner adapter; the engine moves only generic data between them. Task lifecycle
transitions are declared in configuration with criteria dopflow checks, never hard-coded. Agents
write to the board through dopflow (`dop board …`, `dop output …`), which applies each write live
through the provider, so every agent works the same against any board.

**P6. Continuity across sessions belongs to dopflow.**
A started unit stays on its runner and model by default. When it must move (quota exhausted, lane
parked, runner unavailable), dopflow hands it over using only what it owns: the task, the
workspace, the journal, declared outputs, and recorded session references passed on as opaque
pointers.

### The test for a new feature

1. Does it act on a tool call, on the agent's context, or on how the agent works? Then it belongs
   to the runner (P1).
2. Does it need another adapter's internals? Then it sits in the wrong layer (P5).
3. Does it branch on text an LLM wrote rather than on an exit code or a declared output? (P3)
4. Does it change the user's environment without a setting that asked for it? (P4)

### Where a feature goes

A feature lives in one of five places.
Ask the questions in this order; the first yes places it.

1. **Runner.** It acts inside a session (question 1 above).
   The runner owns it; at most a prompt in the workflow asks for it.
2. **Plugin.** It knows the format, API or CLI of one external system: a board, a VCS, a runner, a sandbox technique, a notification target.
   Test: a second implementation of the same thing is conceivable, such as another board.
   It ships in an adapter distribution behind a protocol, and the core moves only generic data (P5).
   A new protocol waits until a second implementation is in sight; until then the code stays internal, as routing does (Decision 3).
3. **Policy.** It answers where and at whose cost: accounts, models, quotas, routes, credentials, enforcement, anything that changes the user's environment.
   Test: two machines running the same workflow could want it differently.
   It stays off until the policy configures it (P4).
4. **Workflow.** It is one of several valid behaviours for how a run proceeds: steps, gates, thresholds, loop bounds, transitions, which outputs steer, how often a unit lands.
   Test: two projects could want it differently.
   The workflow declares it, and dopflow and its example flows set a default with a reason.
   Compose it from existing building blocks first (`exec` node, declared output, `when`, bounded loop): what they compose is workflow content and adds nothing to the core (Decision 2).
5. **Core.** It holds for every workflow and every adapter: step order, the journal, resume, validation, generic data between adapters, and the invariants that keep runs safe and auditable.
   Test: a workflow that turned it off would break a premise.
   The core carries it, with no setting.

Two rules settle the cases in between:

- The core builds the mechanism; the workflow or the policy makes the choice. A setting backed by core code is a workflow or policy feature.
- Between core and workflow, choose a workflow setting with a default.

The task names the place in its description; without one, the implementer places the feature by these questions.
A review reports a feature placed elsewhere than these questions place it as a high finding.

## Layers

Three places keep three questions apart: **what** runs (the workflow, checked into the repo, free
of accounts and costs), **how** it runs (adapters behind plugin protocols), and **where and at
whose cost** (the local policy on each machine). The
[architecture reference](../reference/architecture.md) shows the components as they are.

## Decisions

1. **Node types:** `exec` and `agent`, composed by control steps (`pool`, `subflow`, `file-tasks`,
   `when`, bounded `on_fail`/`on_findings` loops). A review is a role, not a node type: an `agent`
   or `exec` module that declares `outputs: [review.findings]`.
2. **External tools stay external:** test runners such as `pytest` run as `exec` nodes; dopflow
   does not re-implement them.
3. **Plugin protocols:** `TaskProvider`, `WorkspaceProvider`, `RunnerAdapter` and
   `SandboxProvider`, each found through its `entry_points` group and never imported by name from
   the core. Routing is no plugin protocol: `PolicyRouter` is internal, because no second routing
   algorithm is in sight and the one candidate, a bandit, conflicts with ADR-0002's deterministic
   experiments. TASK-0128 carries the discussion; start there before making routing pluggable.
4. **MVP scope:** retired; the board's milestones hold the scope.
5. **Safety and stickiness:**
   - Every loop and transition declares `max >= 1`.
   - An account the policy marks `opt_in` (one billed per token, say) runs in an automatic route
     only when the run allows its harness, and never in an experiment arm; an explicit
     `--harness` runs it in any case.
   - A started unit keeps its runner and model across resumes (P6).
   - A worktree reset keeps uncommitted work in create-only refs first.
   - Template values in `exec` commands are shell-quoted.
6. **Packaging:** the `dopflow` distribution holds the core, the plugin protocols, the plumbing
   adapters share and the contract test kits for adapters, and no adapter. Each runner adapter,
   task provider and workspace provider is a distribution of its own, installed through an extra
   of `dopflow`; the task provider and the workspace a quickstart needs come with every install.
   The plugin protocols are a public API with a contract version, and the registries refuse an
   adapter built against another major version. A run whose workflow needs an adapter that is not
   installed stops before its first node and names the extra that provides it. A task provider
   imports nothing of dopflow but the protocols (P5).
