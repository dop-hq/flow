# Spike: Direct output placeholders (`{{<key>}}`)

- **Status:** Spike (design findings and recommendation; no code changed)
- **Date:** 2026-12-11
- **Premises checked:** [ADR-0001](../adr/0001-architecture.md) (P1–P6, four-question test), [ADR-0003](../adr/0003-optional-outputs.md)
- **Blocks:** `TASK-0092` (every declared output readable in `when` and edges)

## Problem and current state

The engine's template and `when:` context (`src/dopflow/engine/context.py`) exposes a hard-coded table of seven keys directly as `{{<key>}}` and bare `<key>` in expressions:

```python
CONTEXT_OUTPUTS: dict[str, Any] = {
    "verify.has_new_reds": False,
    "diff.touches_tests": False,
    "failure.node": "",
    "failure.error": "",
    "commit.message": "",
    "review.findings": [],
    "review.has_fix_tasks": False,  # deprecated alias: review.has_fix_leaves
}
```

Every other declared output (such as `security.findings`, `repair.findings`, `implement.summary`, or a custom `diagnosis.verdict`) is missing from the top-level context: `{{security.findings}}` silently renders as `""`, and `when: "diagnosis.verdict == 'escalate'"` evaluates `None == 'escalate'`.

Closer inspection of the codebase shows five concrete problems with this arrangement:

1. **`CONTEXT_OUTPUTS` mixes three distinct things.**
   - *Engine-synthesized ephemeral signals:* `failure.node` and `failure.error` are not declared module outputs; `_take_edge` injects them into `outputs` on `on_fail` and clears them once the target finishes.
   - *Engine-computed workspace facts:* `diff.touches_tests` lives alongside `diff.files` and `diff.lines` inside `_LazyDiff`, populated from `WorkspaceProvider.diff_stats` (falling back to a declared output only when the provider lacks `diff_stats`).
   - *Module-declared workflow outputs:* `review.findings`, `commit.message`, `verify.has_new_reds`, and `review.has_fix_tasks`. Hard-coding module output names from specific workflows in the core engine violates the spirit of **P5** (the engine moves generic data; domain names belong in the workflow).

2. **`ctx["outputs"]` is already present but unusable for dotted keys.**
   `_task_context` sets `"outputs": outputs`, where `outputs` is a flat dict keyed by dotted strings (`{"security.findings": [...]}`). Because `_lookup` splits paths on `"."`, `{{outputs.security.findings}}` looks up `ctx["outputs"]["security"]["findings"]` and always returns `None`. By contrast, `tasks.comments` uses `_nested(attempt_outputs)` under `output.<key>` (`src/dopflow/engine/landing.py`).

3. **`history.<key>` cannot drive `when:` or edge conditions.**
   `journal.history(task.id)` stores each declared output as a list of attempt dicts (`[{"attempt": 1, "node": "build/review", "value": ...}]`, or `{"attempt": 1, "node": ..., "absent": True}` for omitted optional outputs). `_lookup` traverses only dicts and object attributes, not list indices, so `history.<key>` cannot be indexed to its latest value in `when:`. Even bare truthiness is misleading: a non-empty list is truthy whether `value` is `False`, `""`, or `absent: True`.

4. **`journal.history(task.id)` is not replay-scoped during resume.**
   During a resumed run, `StepEngine` re-walks the workflow from step 0 and reconstructs `outputs` step-by-step from replayed `ExecutionRecord.outputs`. `journal.history(task.id)`, however, reads all events already present in `events.jsonl` — including attempts that happened *after* the current replay cursor before the crash. Any `when:` expression reading `history.<key>` during replay therefore observes future attempts, whereas `outputs` is strictly causal.

5. **Static checks and authors disagree on which form works.**
   `schema.py:reads_output` assumes both `<key>` and `history.<key>` work for every declared output, while `validation.py:_reads` has to import `CONTEXT_OUTPUTS` to reject direct references like `{{security.findings}}` in `on_findings` loops. Workflow authors cannot tell from `workflow.yaml` alone whether `{{<key>}}` renders or silently vanishes.

## Design questions

1. Which outputs should be renderable directly as `{{<key>}}` (and readable in `when:` / `edge.when:`), and under what namespace?
2. What happens when a declared output has not been produced yet at runtime — empty string or error (**P3**)?
3. How does the choice interact with prompts, `exec` commands, `when:` / edges, resumed runs, optional outputs (**ADR-0003**), and `dop validate`?

## Options

### Option 1: Keep the fixed set (`CONTEXT_OUTPUTS`)

Only the hard-coded keys in `CONTEXT_OUTPUTS` are exposed directly as `{{<key>}}` and in `when:`; every other declared output is reached only as `{{history.<key>}}`.

- **Prompts and `exec` commands:** The split remains. `{{review.findings}}` and `{{commit.message}}` work directly; `{{security.findings}}`, `{{repair.findings}}`, and any new output silently render as `""` unless prefixed with `history.` (which renders a JSON list of `{attempt, node, value}` wrappers rather than the value itself).
- **`when:` and edge conditions:** Cannot branch on any workflow-defined output outside `CONTEXT_OUTPUTS`. Directly blocks `TASK-0092` (e.g., `diagnosis.verdict == 'escalate'`, `tests.failed`). Every new branching output requires editing core engine code.
- **Resume:** Unchanged. Replay reconstructs `outputs`, and `_task_context` copies only `CONTEXT_OUTPUTS` into `ctx`.
- **Validation:** `validation.py` stays coupled to `CONTEXT_OUTPUTS` to know which direct placeholders actually render.
- **Premises:** Ongoing tension with **P5** (engine hard-codes workflow-specific output names such as `verify.has_new_reds` and `review.has_fix_tasks`) and undermines **P3** (workflows cannot branch on their own declared, schema-valid outputs).

### Option 2: Every declared output directly as `{{<key>}}` (latest value), with `history.<key>` for all attempts

Remove module outputs from `CONTEXT_OUTPUTS`. Keep engine-owned namespaces (`failure.*`, `_LazyDiff` for `diff.*`, `task.*`, `run.*`, `runs.*`, `base.*`, `lane.*`, `attempt.*`, `history.*`, `snapshots.*`, `milestone`, plus `output.*` in attempt comments and `transition.*` in transitions) separate from declared outputs. Expose every declared output delivered so far in the run directly at top level via `_nested(outputs)` (latest attempt wins), while `history.<key>` continues to hold the full per-attempt list. Seed `ctx` from `_nested(outputs)` first (excluding `task.park`, which `tasks.transitions.parked.comment` exposes via `transition.reason`/`transition.kind`, and passing any `diff.*` outputs only as the fallback seed to `_LazyDiff`) and set engine-owned sections afterwards so engine context always takes precedence over delivered outputs. Reserve engine top-level prefixes so declared outputs cannot shadow engine context.

- **Prompts and `exec` commands:**
  - Uniform rule: any module declaring `outputs: [<key>]` makes `{{<key>}}` render the latest delivered value (JSON for lists/dicts, plain string for scalars, shell-quoted in `exec` `cmd`) and `{{history.<key>}}` render all attempts.
  - Existing working placeholders (`{{review.findings}}`, `{{commit.message}}`, `{{failure.node}}`, `{{failure.error}}`, `{{diff.touches_tests}}`) keep working unchanged.
  - Without `CONTEXT_OUTPUTS` defaults, an unproduced declared output (such as `{{review.findings}}` on attempt 1 of `implement`, before `review` has run) renders as `""` rather than `"[]"`, matching `{{history.security.findings}}` and `{{failure.error}}`.
  - If an optional output is delivered on attempt 1 and omitted (`absent`) on attempt 2, clearing the absent key from live `outputs` prevents attempt 1's stale value from appearing as "latest" (keeping ADR-0003's distinction between omitted and empty).
- **`when:` and edge conditions:**
  - Every required declared output is directly readable by its key (`when: "diagnosis.verdict == 'escalate'"`, `when: "tests.failed"`, `when: "verify.has_new_reds"`).
  - Optional outputs remain statically forbidden in `when:`, `items:`, `edge.when:`, and `on_findings` (ADR-0003; `schema.py:_check_optional_outputs_never_steer` already checks `<key>` and `history.<key>`).
  - Missing-output semantics in `when:` must be decided explicitly (see **Missing outputs and P3** below).
- **Resume:**
  - Journals already store every declared output in `NodeCompletedEvent.outputs` and `NodeFailedEvent.outputs` as flat `"a.b": value` dicts, so **no journal format change is needed**.
  - Replay walks the workflow from step 0 and updates `outputs` strictly from each replayed attempt's `ExecutionRecord.outputs`, so direct `<key>` lookups during replay are strictly causal (unlike `journal.history(task.id)`).
  - One small replay gap closes: `ExecutionRecord` (`src/dopflow/journal.py`) needs to carry `absent: list[str]` from `NodeCompletedEvent` / `NodeFailedEvent` so clearing an absent optional output on attempt 2 behaves identically on replay and live runs.
- **Validation:**
  - `validation.py` drops its `CONTEXT_OUTPUTS` import; `<key>` and `history.<key>` both count as readers for every declared output, matching `schema.py:reads_output`.
  - `WorkflowSpec` reserves engine top-level prefixes (`task`, `unit`, `leaf`, `run`, `runs`, `base`, `lane`, `attempt`, `diff`, `failure`, `history`, `snapshots`, `milestone`, `output`, `outputs`, `transition`) with explicit exceptions for engine-defined outputs (`task.park`, and `diff.files`/`diff.lines`/`diff.touches_tests` when a workspace provider has no `diff_stats`). It also rejects shape conflicts between declared outputs (e.g. declaring both `foo` and `foo.bar`) and invalid output key syntax.
  - Note: `examples/build.yaml` declares `task.manifest` and `unit.handback` (both currently unread) and reads `verify.has_new_reds` and `review.has_fix_tasks` without declaring them on its example modules; under Option 2 those example modules rename the reserved prefixes (e.g. `implement.manifest`, `unit_flow.handback`) and declare the outputs their `when:` clauses read.
  - `dop validate` can validate every identifier in `when:` and `edge.when:` against the known built-in namespaces and declared outputs, and (for `TASK-0092`) check comparisons against declared enum values (`step.items` is deferred because `StepEngine._run_flow` does not yet evaluate `step.items` against the prompt context, and `examples/build.yaml` uses `items: "wave.units"` and `items: "review.fix_units"`).
- **Trade-off (future namespace growth):** Because user outputs share the top-level namespace with engine sections, adding a brand-new top-level engine namespace in a future version (for example `pr.*`) could collide with a workflow that already declared `pr.url`. This is manageable while new engine data stays under existing namespaces (`run.*`, `task.*`, `lane.*`, `base.*`, `attempt.*`, `diff.*`), as dopflow already does, or is documented as a `0.x` minor-version breaking change if a new top-level namespace is ever added.

### Option 3: Dedicated namespace `{{outputs.<key>}}` (latest value), with `history.<key>` for all attempts

Keep all engine facts at top level (`task.*`, `run.*`, `base.*`, `lane.*`, `attempt.*`, `diff.*`, `failure.*`), fix `ctx["outputs"]` by nesting it with `_nested(outputs)`, and remove all module outputs from top level (`CONTEXT_OUTPUTS` disappears). Latest declared outputs are always read as `{{outputs.<key>}}` and `outputs.<key>` in `when:`; all attempts stay at `{{history.<key>}}`.

- **Prompts and `exec` commands:**
  - Every declared output uses `{{outputs.review.findings}}`, `{{outputs.security.findings}}`, `{{outputs.commit.message}}`.
  - Zero collision risk with any current or future engine namespace: `task.manifest`, single-segment outputs, and future engine namespaces like `pr.*` never collide.
  - Clear visual separation between engine facts (`task.tier`, `diff.touches_tests`, `failure.error`) and node outputs (`outputs.diagnosis.verdict`).
  - **Ergonomic hazard:** `tasks.comments` already uses `{{output.<key>}}` (singular, scoped to the single attempt), right next to `{{outputs.<key>}}` (plural, latest in the run). A one-letter difference (`output.` vs `outputs.`) is easy to mistype — especially in `tasks.comments`, where writing `{{outputs.implement.summary}}` instead of `{{output.implement.summary}}` would silently read a previous attempt's summary if not cleared.
  - **Migration cost:** Breaks every existing prompt, `exec` `cmd`, `when:`, and test that reads `{{review.findings}}`, `{{commit.message}}`, `verify.has_new_reds`, or `review.has_fix_tasks` — requiring a deprecation window that keeps `CONTEXT_OUTPUTS` alive as deprecated aliases until a later minor release.
- **`when:` and edge conditions:** Every required declared output is readable as `outputs.<key>` (`when: "outputs.diagnosis.verdict == 'escalate'"`). More verbose than Option 2; faces the same P3 question for unproduced outputs.
- **Resume:** Same as Option 2 (no journal change; `ExecutionRecord` carries `absent`).
- **Validation:** `validation.py` checks `outputs.<key>` and `history.<key>` (plus deprecated direct aliases during any transition); no reserved-prefix list is needed for declared outputs (only shape conflicts like `a` vs `a.b`).

### Option 4: Explicit `inputs:` allowlist per module (`ModuleSpec.inputs`)

Activate the unused `inputs: list[str]` field on `ModuleSpec` (`src/dopflow/schema.py:145`): a module declares which outputs it reads, and only those keys are exposed directly as `{{<key>}}` in that module's prompt/command context.

- **Prompts and `exec` commands:** Prompts can render any declared output directly, but only if the consuming module also lists it in `inputs:`. Every feedback loop has to declare the output in three places: producer `outputs:`, consumer `inputs:`, and consumer prompt `{{<key>}}`.
- **`when:` and edge conditions:** `when:` and `edge.when:` live on steps, not modules, so `ModuleSpec.inputs` does not solve branching at all — a separate rule (Option 2 or Option 3) is still needed for `when:` and edges.
- **Resume:** Same as Option 2.
- **Validation:** Enables explicit data-dependency edges in `dop diagram` and catches undeclared reads without scanning prompts first, though `dop validate` must still scan prompt text to verify that `on_findings` prompts actually render the key they listed in `inputs:`. Still requires reserved engine prefixes if `inputs` are injected at top level.

### Comparison summary

| Criterion | Option 1: Keep fixed set | Option 2: Direct `{{<key>}}` + reserved prefixes | Option 3: `{{outputs.<key>}}` | Option 4: Explicit `inputs:` |
| --- | --- | --- | --- | --- |
| Satisfies **P5** (no module names in engine) | No | Yes | Yes | Partially (needs `when:` rule) |
| Unblocks `TASK-0092` (`when:` on any output) | No | Yes | Yes | No (needs Option 2 or 3 for `when:`) |
| Backwards compatible with existing prompts / `when:` | Yes | Yes (minor: unproduced `review.findings` is `""` not `"[]"`) | No (breaks `review.findings`, `commit.message`, etc.) | No (requires `inputs:` on existing modules) |
| Collision with engine namespaces | Avoided by whitelist | Prevented statically via reserved prefixes | Impossible (disjoint namespace) | Same as Option 2 if top-level |
| `output.` vs `outputs.` confusion | None | None (drop unused flat `ctx["outputs"]`) | High (singular attempt vs plural run) | None |
| Workflow boilerplate | Low | Low (declare once in `outputs:`) | Low (extra prefix at read site) | High (declare in `outputs:`, `inputs:`, and template) |
| Journal / resume migration | None | None (add `absent` to `ExecutionRecord`) | None (add `absent` to `ExecutionRecord`) | None |

## Missing outputs and P3: empty string or error?

The answer differs cleanly between **undeclared keys**, **templates**, and **control flow**, because **P3** governs control flow specifically:

> **P3. Control flow branches only on objective signals.** Exit codes and declared, schema-valid outputs. A declared output that is missing or invalid fails the node; only an explicit empty value means "nothing found".

### 1. Undeclared keys (typos and unknown names)

A reference to a name that is neither a built-in context key nor a declared output of any module in the workflow is a workflow bug, not a runtime state.

- In **`when:` and `edge.when:`**: **static validation error** in `dop validate` (and `WorkflowSpec`). Expressions contain no prose, so unknown identifiers have no legitimate false positives. Pool `step.items` is deferred until `StepEngine._run_flow` evaluates `items:` against the prompt context (`examples/build.yaml` currently uses `wave.units` and `review.fix_units`).
- In **`exec` `cmd` and prompts (`{{...}}`)**: **static validation warning** (or error for `exec` `cmd`, warning for prompts). Prompts occasionally discuss template syntax in prose (though single-pass rendering never re-renders `{{task.description}}`), so a warning on unknown prompt placeholders catches typos like `{{securty.findings}}` without breaking legitimate prompts that mention literal `{{...}}` examples.

### 2. Declared outputs not yet produced at runtime — templates

In a prompt, `exec` `cmd`, or board comment template, a declared output that no node has produced yet (or an optional output omitted on the latest attempt) **must render as the empty string `""`**, not an error:

- Feedback-loop targets (`implement.md`, `repair-base.md`, `resolve-conflicts.md`) always execute on attempt 1 *before* the downstream review or gate that loops back to them. Failing on an unproduced `{{review.findings}}` or `{{security.findings}}` would break every loop prompt.
- Templates are not control flow, so rendering `""` for an unproduced declared output does not violate **P3**.
- Dropping `CONTEXT_OUTPUTS` defaults means `{{review.findings}}` renders as `""` on attempt 1 instead of `"[]"`, making it consistent with `{{history.security.findings}}` and `{{failure.error}}`. Existing prompts that say *"If the list below is non-empty"* still read accurately (and can be tightened in a small prompt cleanup).

### 3. Declared outputs not yet produced at runtime — `when:` and `edge.when:`

In `when:` and `edge.when:`, silently evaluating an unproduced declared output to `None` violates **P3**:

- `when: "diagnosis.verdict != 'ok'"` evaluates `None != 'ok'` -> **`True`**.
- `when: "not verify.has_new_reds"` evaluates `not bool(None)` -> **`True`**.

In both cases control flow takes a branch based on a value no session ever produced — the exact failure mode **P3** and **ADR-0003** ("Optional outputs that may steer, with a default when missing. Rejected") exist to prevent.

Therefore, **reading a declared output in `when:` or `edge.when:` before any node on the current execution path has produced it should be a runtime error** (failing the flow with an error naming the step/edge and the missing output key; lookups into optional engine/task fields such as `task.meta.*` keep their existing `None` semantics so existing `in` checks on task fields are unaffected):

- **Conditional producers remain expressive.** `eval_when` already short-circuits `and` and `or` (`src/dopflow/engine/context.py:105-134`). If step `diagnose` runs only under `when: "'hard' in task.labels"`, a downstream step writes `when: "'hard' in task.labels and diagnosis.verdict == 'escalate'"` (or groups `diagnose` and `escalate` into a subflow gated by `when: "'hard' in task.labels"`). When the guard is false, `diagnosis.verdict` is never evaluated.
- **Failed producers on `on_fail` behave safely.** If an `exec` step crashes without emitting `verify.has_new_reds` and its `on_fail` edge checks `when: "verify.has_new_reds"`, failing with *"edge on_fail.when reads 'verify.has_new_reds', which no node has produced"* keeps the failure explicit instead of letting `not verify.has_new_reds` silently turn a crash into a retry.
- **Statically unreachable producers can be caught early.** `dop validate` can additionally warn (or fail) when a `when:` reads an output declared only by steps that cannot precede it in the flow graph.
- **No ADR is required** under this rule, because it upholds **P3** directly.

*(Alternative: treat an unproduced declared output in `when:` as `None` / falsy, or make every comparison with `None` false. That softens **P3** by letting control flow act on absent signals — see **Proposed ADR (conditional)** below if that alternative is ever preferred.)*

## Recommendation

Adopt **Option 2**: expose every declared output directly as `{{<key>}}` in templates and `<key>` in `when:` / `edge.when:` (latest value wins), keep `history.<key>` for all attempts, remove `CONTEXT_OUTPUTS` (splitting out engine-owned `failure.*` and `diff.*`), reserve engine top-level prefixes statically, render unproduced declared outputs as `""` in templates, and fail at runtime when `when:` or `edge.when:` evaluates an unproduced declared output.

Why Option 2 over Option 3 (`{{outputs.<key>}}`):

- **Removes the P5 violation without breaking workflows.** Existing prompts (`{{review.findings}}`, `{{commit.message}}`) and `when:` expressions (`verify.has_new_reds`, `review.has_fix_tasks`) keep working without a deprecation period that keeps `CONTEXT_OUTPUTS` alive.
- **Avoids the `output.` / `outputs.` trap.** `tasks.comments` already uses `{{output.<key>}}` for attempt-scoped outputs; adding a plural `{{outputs.<key>}}` with different scoping invites silent typos. Dropping the unused flat `ctx["outputs"]` eliminates the ambiguity altogether.
- **Matches the existing schema and `TASK-0092`.** `schema.py:reads_output` and `TASK-0092` already treat `<key>` and `history.<key>` as the two forms.
- **Collision risk is bounded and statically checked.** Engine top-level namespaces are small and stable (`task`, `run`, `runs`, `base`, `lane`, `attempt`, `diff`, `failure`, `history`, `snapshots`, `milestone`, `output`, `outputs`, `transition`, plus deprecated `unit` and `leaf`), and reserving them in `WorkflowSpec` catches every collision at `load_workflow` time.

### Premise check (ADR-0001 four-question test)

1. *Does it act on a tool call, on the agent's context, or on how the agent works?* No — it only changes how dopflow renders declared outputs between sessions (**P1** intact).
2. *Does it need another adapter's internals?* No — it removes hard-coded workflow output names from the core engine, strengthening **P5**.
3. *Does it branch on text an LLM wrote rather than on an exit code or a declared output?* No — `when:` branches only on required, declared, schema-valid outputs and errors if an evaluated output was never produced (**P3** and **ADR-0003** intact).
4. *Does it change the user's environment without a setting that asked for it?* No (**P4** intact).

No premise is broken, so **no new ADR is needed** for the recommended design.

### Proposed ADR (conditional — only if lenient `when:` is chosen instead)

If a person decides that `when:` should silently treat an unproduced declared output as `None` (or falsy) so conditional consumers need no guard (e.g., `when: "diagnosis.verdict == 'escalate'"` after a skipped `diagnose` step), that amends **P3** and requires an ADR before implementation:

- **Proposed file:** `docs/adr/0004-unproduced-outputs-in-when.md`
- **Amends:** `ADR-0001`, P3
- **Decision to record:** Define the exact three-valued or falsy semantics of an unproduced declared output in `when:` (specifically how `!=` and `not` behave so an absent value cannot trigger a negated branch by accident) and explain why the exception applies to skipped upstream steps while missing required outputs on a running node still fail the node.

## Proposed follow-up tasks

`TASK-0092` already sits on the board waiting on this spike; the tasks below split the work cleanly so `TASK-0092` can either be replaced by Tasks 1–3 or kept as Task 1 with Tasks 2–4 added beside it.

### 1. Expose every declared output directly in templates and `when:`

- **Title:** Expose every declared output directly as `{{<key>}}` and in `when:`
- **Description:**
  Remove the hard-coded `CONTEXT_OUTPUTS` whitelist (`src/dopflow/engine/context.py`) and the unused flat `ctx["outputs"]` entry. Separate engine-owned context (`failure.node`, `failure.error`, and `_LazyDiff` for `diff.files` / `diff.lines` / `diff.touches_tests`) from workflow-declared outputs. Seed `ctx` from `_nested(outputs)` first (excluding `task.park`, which `tasks.transitions.parked.comment` exposes via `transition.reason` and `transition.kind`, and feeding any `diff.*` outputs only as the fallback seed to `_LazyDiff`), then set engine-owned sections afterwards so engine sections always take precedence and a delivered `task.park` never overwrites `task.id`, `task.title`, etc. during the `parked` transition comment. Every declared output is thereby readable directly as `{{<key>}}` in prompts and `exec` commands and as `<key>` in `when:` and `edge.when:` (latest delivered attempt wins), while `history.<key>` keeps all attempts. Preserve the `DEPRECATED_OUTPUTS` alias (`review.has_fix_leaves` <-> `review.has_fix_tasks`) without `CONTEXT_OUTPUTS`. Clear `absent` optional output keys from live `outputs` when a later attempt omits them, and store `absent` on `ExecutionRecord` (`src/dopflow/journal.py`) so resumed replay produces the exact same `outputs` state as a live run. In `WorkflowSpec`, reject declared output keys whose first segment is a reserved engine namespace (`task`, `unit`, `leaf`, `run`, `runs`, `base`, `lane`, `attempt`, `diff`, `failure`, `history`, `snapshots`, `milestone`, `output`, `outputs`, `transition` — allowing engine-defined `task.park` and fallback `diff.files` / `diff.lines` / `diff.touches_tests`), reject conflicting prefix shapes (`a` and `a.b`), and reject malformed output names. In `eval_when`, accept the workflow's set of declared output keys and raise a flow failure when an evaluated expression looks up a declared output that no earlier node on the current path has produced (preserving short-circuit `and`/`or` for conditional producers and leaving built-in/task field lookups unchanged); in `render_template`, render an unproduced declared output as `""`. Update `src/dopflow/validation.py` to drop `CONTEXT_OUTPUTS`, update `examples/build.yaml` (`task.manifest`, `unit.handback`, and output declarations for `verify.has_new_reds` / `review.has_fix_tasks`), and update `docs/reference/workflow.md`.
- **Acceptance criteria:**
  1. Any declared output of an earlier node (not just the former seven `CONTEXT_OUTPUTS` keys) renders directly as `{{<key>}}` in prompts and `exec` commands and is readable as `<key>` in `when:` and `edge.when:`, with the latest delivered attempt winning; `history.<key>` still holds all attempts.
  2. `CONTEXT_OUTPUTS` is removed; `failure.node`, `failure.error`, `diff.*`, and the deprecated `review.has_fix_leaves` alias still work as before, and engine sections always take precedence over delivered outputs (including `task.*` remaining intact in `tasks.transitions.parked.comment` after a node delivers `task.park`).
  3. An unproduced declared output renders as `""` in templates, and fails the flow with a clear error naming step/edge and key when evaluated in `when:` or `edge.when:` (while short-circuit `and`/`or` does not evaluate the right-hand side when the left-hand side decides the result).
  4. An optional output delivered on attempt 1 and omitted (`absent`) on attempt 2 clears from direct `{{<key>}}` both live and across crash-resume replay.
  5. `load_workflow` rejects declared outputs using reserved engine top-level prefixes (except `task.park` and `diff.*` fallback keys) and conflicting nested shapes (`foo` alongside `foo.bar`); `dop validate` treats `<key>` and `history.<key>` identically for every declared output; `dopflow.yaml` and `examples/build.yaml` validate cleanly.

### 2. Support enum output declarations and validate `when:` comparisons (`TASK-0092` AC #2)

- **Title:** Allow enum constraints on declared outputs and validate `when:` comparisons
- **Depends on:** Task 1
- **Description:**
  Extend `OutputDecl` (`src/dopflow/schema.py`) with an optional `enum: list[str]` (non-empty) so a module can declare the closed set of allowed string values for an output (e.g., `{name: diagnosis.verdict, enum: [fix, escalate, abort]}`). Carry the enum into `output_schema` (`declared.json`) and enforce it in `validate_value` (`src/dopflow/outputs.py`), failing the node on any value outside the enum (P3). In `dop validate`, inspect `==` and `!=` comparisons in `when:` and `edge.when:` against a declared enum output and reject any string literal outside the declared enum, naming flow, step, output key, bad value, and allowed values. Document the field in `docs/reference/workflow.md`.
- **Acceptance criteria:**
  1. A module can declare `outputs: [{name: <key>, enum: [...]}]`; `declared.json` includes the enum in the output's JSON schema, and `validate_value` (via `dop output`, files, or fenced JSON) fails the node if the delivered value is not in the enum.
  2. `dop validate` fails when a `when:` or `edge.when:` compares an enum output (`==` or `!=`) to a literal outside its declared enum, naming flow, step, key, literal, and allowed values.
  3. Valid comparisons and non-enum outputs validate without error; `docs/reference/workflow.md` documents `enum`.

### 3. Validate unknown names in `when:`, `exec` commands, and prompts

- **Title:** `dop validate`: catch unknown context references in `when:`, commands, and prompts
- **Depends on:** Task 1
- **Description:**
  With every declared output directly addressable and reserved engine prefixes fixed, `dop validate` knows the complete set of valid context roots. Add static checks in `src/dopflow/validation.py`: fail validation when a `when:` or `edge.when:` expression references an identifier that is neither a built-in context key (`task`, `run`, `runs`, `base`, `lane`, `attempt`, `diff`, `failure`, `history`, `snapshots`, `milestone`, plus deprecated `unit`, `leaf`) nor a declared output (or `history.<key>`) — leaving pool `step.items` unchecked until `StepEngine._run_flow` evaluates `items:` against the prompt context, so `examples/build.yaml`'s `wave.units` and `review.fix_units` keep passing `tests/test_schema.py::test_every_example_workflow_validates`; warn on unknown `{{...}}` placeholders in `exec` commands, prompts, `tasks.comments`, and `tasks.transitions` (a warning rather than an error for prompts so literal `{{...}}` examples in prose do not block validation); and warn when a `when:` expression reads a declared output whose declaring modules appear only strictly after the step with no loop back. Also count `tasks.comments` and `tasks.transitions` templates as output readers for the unread-output warning.
- **Acceptance criteria:**
  1. `dop validate` fails when `when:` or `edge.when:` references an unknown identifier (such as a typoed output name), naming flow, step, and identifier; `step.items` is not checked by this rule yet, and `examples/build.yaml` still validates with zero errors.
  2. `dop validate` warns without failing when a prompt or `exec` `cmd` contains an unknown `{{...}}` placeholder, and does not warn on valid built-in placeholders or declared outputs.
  3. `dop validate` warns when a `when:` reads a declared output that no earlier step (or looping edge) can produce; `dopflow.yaml` validates with zero errors and zero warnings.

### 4. Simplify `dopflow.yaml` prompts to direct output placeholders where latest-only fits

- **Title:** Review `prompts/*.md` for direct output placeholders after removing `CONTEXT_OUTPUTS`
- **Depends on:** Task 1
- **Description:**
  Review every prompt in `prompts/` once all declared outputs render directly as `{{<key>}}`. Keep `{{history.<key>}}` where cross-attempt history is intentionally needed (such as `prompts/review.md`, `prompts/security-review.md`, `prompts/commit-message.md`, and `prompts/implement.md` for security findings if multi-round stagnation comparison is wanted), switch prompts that want only the latest attempt (such as `prompts/repair-base.md` for `{{repair.findings}}`) to direct placeholders, and adjust the wording in `prompts/implement.md` above `{{review.findings}}` so it reads cleanly when attempt 1 renders an empty string rather than `[]`.
- **Acceptance criteria:**
  1. Each prompt under `prompts/` deliberately uses `{{<key>}}` (latest value) or `{{history.<key>}}` (all attempts) matching its instructions, with no stale wording assuming `[]` on attempt 1.
  2. `dop validate dopflow.yaml` passes with zero errors and zero warnings, and the full test suite passes.
