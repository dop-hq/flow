# ADR-0010: A switch step runs one flow per value of an enum output

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-19 |
| **Relates to** | [ADR-0001](0001-architecture.md), P2, P3; [ADR-0006](0006-rule-language.md) |
| **Task** | TASK-0296 |

## Context

A workflow branches today only through `when:` on each step.
A flow whose tasks take one of several ways, such as a `unit` flow with build paths `as-written`, `reviewed` and `one-agent`, repeats the same condition on every step of a way (`build.path != 'one-agent'` on seven steps, `build.path == 'one-agent'` on four).
Nothing declares that these steps belong together, that the ways exclude each other, or where they meet again:

- a step whose condition is left out runs silently on the wrong way;
- `goto` reaches only steps of its own flow, so a way that loops back within itself repeats modules under new ids (`lane-gate-one`, `review-one`, `integration-gate-one`) beside the other way's steps;
- the steps after the ways read outputs (`gate.findings`, `review.verdict`) that each way happens to write under the same keys;
- a reader that draws the workflow, such as `dop yard`, has to infer the ways from the conditions: dopflow reads `StepRead.runs_for` from each `when:`, and the view groups steps whose values meet, which keeps `as-written` and `reviewed` in one row and falls back to a single row when a step without the condition stands between the ways.

`type: subflow` already runs another flow in the same run, with the same outputs and workspace, and `dop validate` counts the modules of a subflow as run before the steps after it.
Two subflow steps guarded by opposite conditions express the ways as flows today, but still leave exclusivity, coverage of every value and the meeting point undeclared.

ADR-0006 proposes CEL for every condition; inferring the values a CEL condition lets a step run for needs partial evaluation, which a declared branch does not.

## Decision

1. **A control step `type: switch`.**
   It takes `id`, `by`, `cases`, and optionally `default`, `when` and `description`, and no other key.

   ```yaml
   - id: build
     type: switch
     by: build.path            # a declared output with an enum
     cases:
       as-written: build-planned
       reviewed: build-planned
       one-agent: build-one
     # default: build-planned  # for the values no case names
   ```

   `by` names a declared output; `cases` maps values of that output to flows, and several values may name the same flow; `default` names the flow for every value no case names.
2. **One flow runs, then the caller goes on.**
   The engine reads the value of `by`, runs the flow its case or `default` names as it runs a `subflow` (same run, outputs, workspace and lane, node ids `<flow>/<step>`), and continues with the step after the switch.
   The step after the switch is where the ways meet; what a case flow writes is readable there.
   A `when:` that does not hold skips the whole switch.
   Reading `by` before any node produced it raises `UnproducedOutput`, as a condition does (ADR-0006, decision 3).
3. **Checked before a run (P3).**
   `dop validate` rejects a switch whose `by` is not an output declared with an `enum` by every module that declares it, whose `by` no module that may run before the switch declares, that names a value outside the enum, that leaves a value without a case and has no `default`, or that names a flow that does not exist.
   It warns about a `default` that no value reaches.
   At run time the value is schema-valid (P3), so every run takes exactly one way.
4. **The way a run took is journaled.**
   The engine journals the switch, its `by`, the value and the flow it runs before the flow's first node, so `dop report`, `dop tail` and `dop yard` name the way, and a resumed run continues in the same flow from the journaled value.
5. **Reading a workflow.**
   `StepRead` carries `by`, `cases` and `default`; the flows a switch runs count as reached in `flow_order`, as a subflow's do.
   A reader draws a switch from these fields alone: a split with one way per flow and the values that lead there, and the meeting point at the next step.
6. **`when:` stays for one step that a way skips.**
   A step that only some values of a way run, such as `plan-review` for `reviewed` inside `build-planned`, keeps its `when:`.
7. **Policy experiments are unchanged.**
   An experiment arm's `flow:` in the policy still replaces the flow a pool runs for a task; a workflow that picks its own arm writes an `experiment.<name>` output and switches on it.

## Considered options

- **Keep `when:` on every step and infer the ways in the reader.**
  Rejected: exclusivity and coverage stay undeclared and unchecked, the inference is heuristic (`dop yard` keeps ways in one row whose values meet, and gives up when one unguarded step stands between them), and it breaks once conditions are CEL.
- **Two `subflow` steps under opposite `when:`.**
  Possible today, and the first step of migrating a workflow; rejected as the end state because nothing checks that the conditions exclude each other and cover every value.
- **Nested steps inside the branching step (`cases: {value: [steps…]}`).**
  Rejected: step ids, `goto` targets and node ids would need a namespace inside a flow, and a flow is already the unit that dopflow names, reuses, validates and draws.
- **`goto` across flows, or a general graph of edges.**
  Rejected: loops stay local to a flow today, which keeps rounds, `session: resume` and the drawing simple; ways that need their own loops get their own flow.
- **Naming the key `on:` or `switch:`.**
  `on:` reads as the boolean `true` in YAML 1.1, which PyYAML follows; `by:` reads as what the step switches by.

## Consequences

- A flow with ways shrinks to its shared steps and one switch; each way is a flow of its own whose loops, `goto` targets and step ids need no suffix.
- A missing case or a misspelt value fails `dop validate` instead of running a step on the wrong way.
- `dop yard` draws a switch from its fields and drops the inference from `runs_for`; `StepRead.runs_for` is removed once no reader needs it, since it is still unreleased in plugin contract 3.10.
- `CONTRACT_VERSION` takes a minor bump for the new `StepRead` fields and the journal event.
- The engine, the planner (`dop plan`), resume and the journal learn one more control step, next to `subflow` and `pool`.
- A `unit` flow moves its build paths into flows, first as guarded subflows and then as a switch on `build.path`.
