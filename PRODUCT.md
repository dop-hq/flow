# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Static HTML/CSS/JS generated or served by the Python package (`dop`), with no Node build step. The
existing precedent is `dop diagram --format html` (`src/dopflow/diagram.py`). Terminal output uses
`rich` through `typer`.

## Users

- **Solo developer who works with coding agents:** pays for several subscriptions, keeps their own
  repositories with a backlog, lives in the terminal and starts waves of `dop run` that run
  unattended. Does not want to babysit agents; watches lanes now and then, steps in when a run parks
  or exhausts, and evaluates a wave afterwards (cost, time, review loops, interventions).
- **Developers new to agentic coding:** install `dopflow` from PyPI and first have to understand it
  before they wire it to their own board, harnesses and policy; defaults and messages explain
  themselves.
- The author is the first user; the tool is made for the public.
- Small teams are a possible later audience; nothing is built for them yet and nothing should rule
  them out.

## Product Purpose

dopflow (`dop`, *Deterministic Orchestration Pipeline*) drives tasks from a board through a
declarative, checked-in workflow, one isolated lane per task, by starting sessions on external
runners (harnesses such as `claude` and `agy`; exec tools such as pytest) and deciding what
happens between those sessions: step order, gates, bounded loops, routing across subscription pools
and quotas, workspaces, task lifecycle on the board, the journal, resume and A/B experiments.

Success: a wave of tasks lands with measured cost and time, bounded loops, few operator
interventions, and a journal that explains every decision afterwards.

## Positioning

dopflow orchestrates between sessions. The engine runs independently of the agent loop: a session
is opaque to it and reached only through an adapter's declared capabilities. The engine is
deterministic, journal-based, resumable, and provider- and cost-agnostic; it changes the user's
environment only where the user configured it.

This is not an absolute ban on touching the agent loop: users can write (harness) plugins that do,
for example by implementing Claude hooks. The core itself does not depend on it.

Three layers keep the questions apart: **what** runs (the workflow in the repo), **how** it runs
(pluggable adapters), and **where and at whose cost** (the local policy).

## Operating Context

- The operator works in a terminal, often inside tmux, on Linux/WSL. Runs take minutes to hours,
  several lanes at once; the operator checks in rather than staring.
- Today's surfaces: `dop plan`, `dop status` (live lane panel, redrawn every two seconds on a
  terminal), `dop tail` (journal events and agent session steps), `dop report` (per run and per
  wave, with `--json`), `dop diagram --format mermaid|html`.
- State the surfaces read: the run directory (`<runs-dir>/<run-id>/events.jsonl`, `logs/`,
  `artifacts/`), `<runs-dir>/scheduler.json`, the board (Backlog.md via the `backlog-md` provider),
  `dopflow.yaml` and `~/.config/dopflow/policy.yaml`.
- **Interactive terminal console:** `yard-tui` (a generic Textual TUI over CLI pipelines) is the
  console. dopflow supplies JSON output and a `yard-tui` manifest; it builds web surfaces itself, not a
  second TUI.
- Surfaces in scope for design work: a run dashboard (web: lanes, nodes, cost, journal, reports of
  a run or a wave), the workflow diagram page and later an editable flow UI (ADR-0001, after
  Phase 2), the terminal output of `dop status`/`tail`/`report`, and a landing/docs site.

## Capabilities and Constraints

- Architecture premises P1–P6 and the four-question test in
  [ADR-0001](docs/adr/0001-architecture.md) bind every surface: a UI shows what dopflow owns (journal,
  declared outputs, lanes, board transitions) and never reaches into a session beyond the adapter's
  capabilities. A UI that writes (to the board, the workflow, a lane) does so through dopflow's own
  commands.
- Opt-in (P4): a surface changes nothing in the user's environment unless configured; read-only
  views write nothing (as `dop status` and `dop report` do today).
- Terminology is fixed by [CONTEXT.md](CONTEXT.md): board, task, unit, intake, canonical status,
  workflow, flow, module, step, node, pool, edge, run, journal, attempt, session, runner, harness,
  adapter, handover, park. Attempt references read `<run>/<task>/<node>#<attempt>`, with the runner
  (`claude:sonnet`) shown beside, never inside.
- Docs, UI copy and code are in English.
- Version 0.1.0, Apache-2.0, Python 3.12+.
- Open: whether the web surfaces are static files written by `dop` or served live by a `dop`
  command; the shape of the editable flow UI.

## Brand Commitments

- Name `dopflow`, CLI `dop`, expansion *Deterministic Orchestration Pipeline*.
- Voice as in the README and ADRs: precise, present tense, names a behaviour by what it does; no
  marketing superlatives.
- Nothing dopflow ships publicly holds names, paths or internals of a project that uses it.

## Evidence on Hand

- Wave evaluations with measured cost, time and review loops: `2026-12-09-wave-1`
  through `2026-12-10-wave-5` (`.md` and `.json`), kept outside this repository.
- Real workflows: `dopflow.yaml` (dopflow's own build, land, resolve and repair-base flows),
  `examples/build.yaml`, `examples/policy.yaml`, `examples/tasks.yaml`.
- Real run directories under `.dopflow/runs/` for dashboard fixtures.
- Absent, and not to be fabricated: external users, testimonials, benchmarks against other
  orchestrators, a hosted service, pricing.

## Product Principles

1. **Show what dopflow owns.** Journal, outputs, lanes, attempts, cost; a session's inside is shown
   only as its adapter reports it.
2. **Every action is a command.** Anything a surface does, the operator can also type as `dop …`;
   show the command before it runs.
3. **Explain the decision.** Each wait, loop end, handover or skipped task names its reason, as the
   journal records it.
4. **Read-only by default, opt-in to change.** Viewing never changes the environment.
5. **Cost and time are first-class.** Every run and wave reads in money, tokens and minutes.
