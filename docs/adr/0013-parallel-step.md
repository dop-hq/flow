# ADR-0013: A parallel step runs several read-only agent modules at the same time

| | |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-12-29 |
| **Relates to** | [ADR-0001](0001-architecture.md), P2, P3, P6; [ADR-0010](0010-switch-step.md) |
| **Task** | FLOW-0449 |

## Context

A flow walks its steps one after the other.
Only whole units run side by side, in a pool.
A lane that has several models review the same state therefore waits for each review in turn, although none reads what another wrote.
Measured on the runs of one project, a review takes about 2 minutes at the median and 27 at most, so four in a row take an estimated 8 minutes per task, and four at once 2 to 3.

The engine assumes one running step per run in several places:

- the steps share the run's latest outputs and its account history, so what a step reads would depend on which neighbour ended first;
- a park on a failed step (`on_fail.park`) supersedes every execution of the task that started after it, finished neighbours included;
- a failed wave run that is resumed runs only the execution again that ended last;
- the run state holds one current node, one lock wait and one quota wait, and a node that starts again drops the records of the nodes that started after it.

An interrupted run and a park on a quota replay correctly with interleaved nodes: each node has executions, a route and a session of its own.

## Decision

1. **A control step `type: parallel`.**
   It takes `id`, `modules`, `into`, and optionally `min`, `when` and `description`, and no other key.

   ```yaml
   - id: reviews
     type: parallel
     modules: [review-opus, review-sonnet, review-neon, review-carbon]
     into: reviews.failed   # the members that failed; an empty list when none did
     min: 1                 # how many members must deliver (default 1)
   ```

   Each module runs as the node `<flow>/<module>`, as it would as a step of its own.
2. **Members are read-only agent modules.**
   `dop validate` rejects a member that is no agent module with `access: read-only`, a module listed twice, two members that declare the same output, and a member that reads an output of another member.
   A member has no edges: what follows from a failure is decided once, for the step.
3. **Every member sees the state the step started on.**
   A member reads the outputs and the account history as they were when the step started, also when a resume runs it later than its neighbours.
   The step delivers the members' outputs, and records their accounts, in the order of `modules`, whichever ended first.
   An output of a failed member that its attempt did not deliver is removed, so no value of an earlier round reads as this round's.
4. **The step ends when every member has ended.**
   A failure stops no neighbour.
   `into` names the output that lists the failed members, each as `{module, node, end_kind, error}`; it is always delivered (P3).
5. **`min` decides whether the step passes.**
   With at least `min` members delivered, the walk goes on.
   With fewer, and no quota among the failures, the flow fails.
   With fewer, and at least one member that failed on the quota of an account, the step waits for the first of those accounts to reset and runs the failed members again: a quota wait is no failure (P3).
   The wait follows `policy.wait_for_reset_up_to_min` as a node's does: within it the run waits, beyond it the run parks and a resume goes on.
   One pass of the step waits for at most `policy.limit_retries` resets, then the flow fails.
   With `min: 0` the step never fails and never waits, and the workflow reads `into`.
6. **The end of the step is journaled.**
   `parallel_ended` holds the attempt of each member, the failed members, and the outcome (`ok`, `failed` or `waits`).
   `node_started` names the parallel step a node runs in.
   On replay, the failed members of a step that waits, or whose failure ended a wave run that is resumed, run again as their next attempt and continue their session.
   A finished member never runs again for a neighbour's sake.
7. **The policy bounds how many run at once.**
   A member takes a slot of its account like any node, and queues while the account is at `max_concurrent`.
   The step has no concurrency setting.
8. **Reading a workflow.**
   `StepRead` carries `modules`, `min` and `into`; `CONTRACT_VERSION` takes a minor bump.

## Check against the premises

- P1: a member is an ordinary session; nothing reaches into it.
- P2: which steps overlap, and when the walk goes on, is step order.
- P3: the step passes on a count of ended nodes, and every repetition is bounded.
- P4: nothing in the user's environment changes, and a workflow without the step runs as before.
- P5: the engine moves only generic outputs; no adapter knows of the step.
- P6: finished members stay finished, and interrupted ones continue their session.

The mechanism is core; whether to use it and `min` are the workflow's choice, and the number of sessions at once is the policy's.

## Considered options

- **`run: <flow>`, whose steps all run at once.**
  Rejected: a flow means an order, with edges, conditions and nested steps, and each would need a rule for what it means at the same time.
- **Members with `on_fail` edges.**
  Rejected: a park on one member would supersede its finished neighbours, and two failures at once would overwrite `failure.node` and `failure.error`.
- **`on_fail` on the step itself.**
  Left out, as on `subflow`, `switch` and `pool`: `min: 0` with a condition on what `into` leads to expresses it.
- **Writing or `exec` members.**
  Rejected: writers would conflict in the lane, and commands that only read can run in one `exec` step.
- **A concurrency key on the step.**
  Rejected: the accounts' `max_concurrent` already bounds the sessions over every run of the machine.
- **Cancelling the rest once `min` members delivered.**
  Rejected: it throws away paid work, and which reviews exist would depend on speed.

## Consequences

- A review round takes as long as its slowest member instead of the sum, as long as the accounts have free slots. Several lanes that review at once compete for them, and the gain shrinks.
- Members use the same quota as before, in less time.
- `dop status` and `dop tail` name every running member, and what each waits for.
- A reader built against an older contract sees a step of type `parallel` without the new fields; drawing it is up to that reader.
