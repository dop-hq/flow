# Spike: how much of the engine could SpiffWorkflow or DBOS carry

- **Task:** [TASK-0131](../../.backlog/tasks/task-0131%20-%20Spike-how-much-of-engine.py-could-SpiffWorkflow-or-DBOS-carry.md)
- **Date:** 2026-12-11, measured at commit `25c7801`
- **Candidates:** SpiffWorkflow 3.2.0 (control flow, BPMN), DBOS Transact 3.7.0 (durable execution over SQLite)
- **Ruled out beforehand:** Temporal, Prefect/Dagster/Airflow and LangGraph, for the reasons in
  [doc-0001](../../.backlog/docs/doc-0001%20-%20Transcript-decision.py-routing-policies-and-decision-nodes-2026-12-10.md) (section *Candidates*)
- **Result:** keep the own engine; adopt neither candidate (see [Recommendation](#recommendation))

The prototypes ran in a scratch directory outside the repository (`/tmp/dopflow-spike`, one
virtualenv per candidate, dopflow installed into each from this checkout). They are not committed;
this document quotes the parts that matter and their output.

## 1. The engine's responsibilities

The engine is the package `src/dopflow/engine/` (split from `engine.py` by job): 3447 lines,
imports, docstrings and comments included. Every line is allocated to one responsibility; a
module's imports go with its main job. The allocation is a line-range table in the spike's
`split.py`; function spans come from `ast`. Lines are approximate to a few dozen per row, because
some functions do two jobs and were split by reading them.

**Generic mechanics** is what any workflow engine does: walk a graph, branch, bound loops, record
progress, resume. **Domain** is what only dopflow does: sessions, quotas, lanes, the board,
findings.

| Responsibility | Where | Side | Lines |
|---|---|---|---:|
| Graph walk: steps in order, `when:` skip, `subflow`, `pool` step as a flow call, `goto … then`, named locks | `core._run_flow`, `nodes._execute_module`/`_dispatch_module`/`_run_node` (dispatch only) | generic | 251 |
| Bounded edges: `on_fail`/`on_findings` counts and `max`, `goto`/`call`/`then` targets, failure context | `edges._take_edge`, `truncate_tail` | generic | 165 |
| Journal replay and resume: find a resumable run, replay cursors, skip journaled attempts | `core.run` (start), `nodes._execute_module` (replay check) | generic | 93 |
| Run lifecycle: run start and end events, duration, outcome, early-exit exceptions, package re-exports | `core.run`, `errors._FlowFailure`, `__init__` | generic | 234 |
| Expressions: `{{…}}` templates and the `when:` evaluator | `context._lookup`, `render_template`, `eval_when` | generic | 86 |
| **Generic total** | | | **829 (24%)** |
| Agent sessions: prompt, harness call, session binding, resume-failed fallback, handover prompt, sandbox and credential checks | `agent._run_agent` | domain | 313 |
| Quota routing and stickiness: pick a route, wait for a sticky account, continue/takeover/park after a limit, experiment flow of a pool | `routing.py`, `agent._run_agent` (sticky and limit parts), `core._run_flow` (experiment) | domain | 331 |
| Exec nodes: shell-quoted command, sandbox wrap, interactive terminal, logs, exit code | `nodes._run_exec`, `_run_exec_command`, helpers | domain | 284 |
| Workspaces and lanes: acquire and release, disposable checkouts, snapshots and park refs, moved heads | `nodes._snapshot`, `_carry_snapshots`, `_dispatch_module`, `landing._release_lane` | domain | 152 |
| Board lifecycle: intake, transitions, criteria, attempt comments, residual and summary notes | `landing.py`, `core.run` (end) | domain | 306 |
| Findings loops: severity floor, stagnation, loop end with pass or fail | `edges._findings_loop_goes_on`, `_blocking`, `core._run_flow` (on_findings) | domain | 145 |
| Task context and prompts: task, lane, diff and attempt context, `requires`, prompt files | `context.py` | domain | 380 |
| Declared outputs: read from stdout, session text or output files; schema check (P3) | `node_outputs.py` | domain | 100 |
| Run files: prompts, workflow and policy copies, code checkout, output directories | `run_files.py`, `core.run` | domain | 149 |
| `dop plan` and the resume plan: route, enforcement and stickiness per node | `plan.py` | domain | 339 |
| Provider and policy wiring of `StepEngine` | `core.StepEngine.__init__` | domain | 67 |
| Parking: a run parked on an account limit, a task parked by `task.park` | `errors.py`, `core.run` | domain | 52 |
| **Domain total** | | | **2618 (76%)** |

Next to the engine, outside the package: `journal.py` (1437 lines, of which about 100 are the
generic append-only file and 110 the replay log and `find_resumable_run`; the rest are domain events
and the state that `dop report`, `dop status`, `dop audit` and `dop tail` read), `scheduler.py` (522,
lanes over tasks with a quota cap), `schema.py` (734), `validation.py` (113) and `diagram.py` (101).

What a library could take at most is the generic quarter, about 830 lines. Of it, the
expression language (86) stays in either case, because it is dopflow's `when:` syntax, and part of
the lifecycle (run events that the reports read) stays too. The realistic ceiling is the graph walk,
the edge counting and the replay: about 500 lines, 15% of the engine.

## 2. The example flow

Both prototypes run the same `workflow.yaml`, which `dop validate` accepts and `dop diagram`
renders unchanged:

```yaml
flows:
  unit:
    - use: unit-work
  build:
    - use: prepare
    - id: lanes
      type: pool
      items: "task.units"        # u1, u2, u3
      concurrency: 2
      run: unit
    - use: docs
      when: "'docs' in task.labels"
    - use: implement
    - use: gate
      on_fail: { goto: implement, max: 2 }
    - use: finish
```

A node stub appends `name:attempt[item]` to `effects.log`. The gate fails until `implement` ran
three times, so the `on_fail` loop is taken twice; with `GATE_PASS_AT=99` the loop runs out.
`KILL_AT=node:attempt` (or `node:attempt[item]`) sends SIGKILL to the process at the start of that
node, so the process dies without a chance to clean up. A resume is correct when `effects.log`
holds every node once and the edge count survives the kill.

The prototypes implement `type: pool` as documented in [workflow.md](../reference/workflow.md#flows-and-steps)
(a flow per item, at most `concurrency` at once). The engine itself runs a pool step's flow once
(`core._run_flow`, the `pool` branch) and leaves the fan-out to the scheduler, which runs one lane
per task; see [Found on the way](#found-on-the-way).

## 3. SpiffWorkflow

### Prototype

`workflow.yaml` stays the source. A compiler of about 90 lines turns each flow into a
`bpmn:process`: a module step becomes a plain `bpmn:task` (Spiff leaves it to the host, as a manual
task), `when:` an exclusive gateway with a bypass, `type: pool` a parallel multi-instance
`callActivity` over the item list, and `on_fail: {goto, max}` an exclusive gateway with a counted
back edge and an `exhausted` end:

```python
if s.on_fail is not None and s.on_fail.goto:
    els.append(f'<bpmn:exclusiveGateway id="{gw}" default="{out}_flow"/>')
    els.append(f'<bpmn:scriptTask id="{back}"><bpmn:script>edges["{key}"] = edges.get("{key}", 0) + 1</bpmn:script></bpmn:scriptTask>')
    els.append(f'<bpmn:scriptTask id="{out}"><bpmn:script>outcome = "exhausted: {key} on_fail max={mx}"</bpmn:script></bpmn:scriptTask>')
    seq(node, gw)
    seq(gw, nxt, "dop_ok")
    seq(gw, back, f'not dop_ok and edges.get("{key}", 0) < {mx}')
    seq(back, entry[goto_index])
```

Spiff evaluates gateway conditions with Python `eval` over the task data. The prototype routes
`when:` conditions through dopflow's own evaluator instead, so a workflow cannot smuggle Python into
a branch:

```python
class DopScriptEngine(PythonScriptEngine):
    def evaluate(self, task, expression, external_context=None):
        if expression.startswith(WHEN):
            return eval_when(expression[len(WHEN):], task.data)
        return super().evaluate(task, expression, external_context)
```

The host loop runs every ready node (all instances of the pool at once, under an
`asyncio.Semaphore` the size of the pool's `concurrency`, because BPMN has no concurrency limit),
completes it, and writes the serialized workflow after every completed node with an atomic rename:

```python
async def run(t) -> None:
    async with limit:
        ok, outputs = await asyncio.to_thread(run_node, name, attempt, item)
    t.data.update(outputs, dop_ok=ok)
    t.run()
    save(wf)  # each finished node, while its siblings still run: they stay READY in the save

while not wf.is_completed():
    ready = [t for t in wf.get_tasks(state=TaskState.READY) if t.task_spec.manual]
    await asyncio.gather(*(run(t) for t in ready))
    wf.do_engine_steps()
    save(wf)
```

### Output

Killed at the gate's third attempt, then resumed:

```text
--- run 1 (killed)
fresh run
  ran prepare:1
  ran unit-work:1[u1]
  ran unit-work:1[u2]
  ran unit-work:1[u3]
  ran implement:1
  ran gate:1 -> FAIL
  ran implement:2
  ran gate:2 -> FAIL
  ran implement:3
  !! SIGKILL at start of gate:3
exit 137
--- run 2 (resume)
resumed from state-spiff/workflow.json (30196 bytes)
  ran gate:3 -> ok
  ran finish:1
ended: ok; edges taken: {'gate': 2}
effects: prepare:1 unit-work:1[u1] unit-work:1[u2] unit-work:1[u3] implement:1 gate:1 implement:2 gate:2 implement:3 gate:3 finish:1
```

Killed inside the pool, at the third item, while the second still ran:

```text
fresh run
  ran prepare:1
  ran unit-work:1[u2]
  ran unit-work:1[u1]
  !! SIGKILL at start of unit-work:1[u3]
resumed from sp-pool/workflow.json (24709 bytes)
  ran unit-work:1[u3]
  ran implement:1
  ...
ended: ok; edges taken: {'gate': 2}
```

With `labels=docs` and a gate that never passes, the `when:` branch runs `docs` and the loop ends
at its bound:

```text
  ran docs:1
  ran implement:1
  ran gate:1 -> FAIL
  ran implement:2
  ran gate:2 -> FAIL
  ran implement:3
  ran gate:3 -> FAIL
ended: exhausted: gate on_fail max=2; edges taken: {'gate': 2}
```

Observations:

- A first version saved only after each batch of ready nodes; the kill in the pool then re-ran
  `u1`, which had finished. Spiff does not decide the checkpoint: the host does. A Spiff workflow
  object has no locking, so the host completes concurrent nodes on one event loop.
- A call activity without an `ioSpecification` merges all of the child's data back into the
  parent: after the pool, `item` (= `u3`) was visible to `implement`. Every pool and subflow needs
  explicit data inputs and outputs to keep dopflow's rule that a node sees declared outputs only.
- The state is a snapshot of the whole task tree, rewritten on every save (30 KB after 11 nodes,
  growing with every loop round). It is not a history; the journal stays the record.
- The generated BPMN carries no diagram interchange (`bpmndi`) section, so a BPMN viewer needs an
  auto-layout step before it can draw it.

### Answers

- **Which engine parts it replaces.** The graph walk (`core._run_flow`, about 250 lines), the edge
  counting and `goto` targets of `edges._take_edge` (about 120 of 165), and the replay cursors of
  completed nodes (about 50 of 93). The ceiling is about 420 lines. It does not replace the
  continuation of an interrupted agent node with its session id (P6): the host writes the session
  id into the task data and saves mid-node, which is the same work the journal does today. Findings
  loops with stagnation, `session: resume`, `call … then` into a module, locks, the land flow and
  parking stay host code or need more compiler cases. The prototype's compiler (90 lines) and host
  loop (60 lines) cover only `use`, `when`, `pool` and `on_fail: goto`; a full compiler and host
  would come close to the lines they replace.
- **Is workflow.yaml still the source.** Yes, in the prototype: YAML compiles to BPMN on every run
  (BPMN as an intermediate form, like bytecode). Making BPMN the source would trade the readable,
  validated YAML for XML edited in a BPMN modeler, and would move `requires`, `access`, `outputs`
  and findings settings into Spiff extension elements.
- **`dop validate` and `dop diagram`.** Both keep working unchanged, because they read the YAML. The
  BPMN adds a second, standard drawing, but not a 1:1 one: gateways, counter scripts and exhausted
  ends appear as their own shapes, and it has no layout.
- **What it installs or runs on the user's machine (P4).** `spiffworkflow` and `lxml`: 2 packages,
  14 MB, pure Python plus the lxml wheel. No process, no service, no database; it writes only what
  the host writes (here a JSON file in the run directory).
- **Premises it strains.**
  - P3 (branch only on objective signals): Spiff's default script engine branches on any Python
    expression over the task data. It holds only with a script engine that admits dopflow's `when:`
    language and the compiler's own counters, as in the prototype.
  - P6 (continuity): it holds only if the host records the session reference inside a running node
    and saves mid-node; Spiff's state alone cannot.
  - ADR-0001 *Context* (crash-safe through an append-only journal): Spiff's state is a mutable
    snapshot, so a run would have two records that must agree (the snapshot decides where to go on,
    the journal what happened), and a rule for when they disagree.
  - P1, P2, P4 and P5 hold: Spiff never sees a session, decides nothing dopflow does not declare,
    installs no service and knows no adapter.

## 4. DBOS Transact

### Prototype

`workflow.yaml` stays the source. A small interpreter of it is the DBOS workflow function, each
node is a DBOS step, and a pool is a DBOS queue of child workflows. DBOS records every step's result
in SQLite. After a kill, `DBOS.launch()` recovers the pending workflow and re-executes the
interpreter, which gets each finished step's recorded result instead of running it again. DBOS
requires the workflow function to be deterministic, so the workflow text is an input of the
workflow (recorded once), never re-read from disk during recovery:

```python
@DBOS.step()
def node(name: str, attempt: int, item: str | None) -> tuple[bool, dict]:
    return run_node(name, attempt, item)

@DBOS.workflow()
def run(source: str, labels: list[str]) -> dict:
    ...
    while idx < len(steps):
        s = steps[idx]
        if not eval_when(s.when, ctx):
            idx += 1
            continue
        if s.type == "pool":
            pool = DBOS.retrieve_queue("pool")
            handles = [pool.enqueue(unit, source, s.run, item) for item in items]
            ...
        attempts[s.use] = attempts.get(s.use, 0) + 1
        ok, outputs = node(s.use, attempts[s.use], None)
        if not ok:
            if edges.get(s.step_id, 0) >= edge.max:
                return {"outcome": f"exhausted: {s.step_id} on_fail max={edge.max}", "edges": edges}
            edges[s.step_id] = edges.get(s.step_id, 0) + 1
            idx = index[edge.goto]
            continue
        idx += 1

DBOS.launch()  # recovers this executor's PENDING workflows in the background
DBOS.register_queue("pool", worker_concurrency=2, polling_interval_sec=0.1)
```

A queue can be registered only after `DBOS.launch()` (it is stored in the system database), so its
`concurrency` is set at process start, not per pool step; a workflow with two pools of different
`concurrency` needs two queues.

### Output

Killed at the gate's third attempt, then resumed (DBOS log lines left out):

```text
--- run 1 (killed)
fresh run
  ran prepare:1
  ran unit-work:1[u2]
  ran unit-work:1[u1]
  ran unit-work:1[u3]
  ran implement:1
  ran gate:1 -> FAIL
  ran implement:2
  ran gate:2 -> FAIL
  ran implement:3
  !! SIGKILL at start of gate:3
exit 137
--- run 2 (resume)
Recovering 1 workflows from application version 24d9683bcedbe50b5118c078ad236a4f
resuming run-1: status ENQUEUED
  ran gate:3 -> ok
  ran finish:1
ended: ok; edges taken: {'gate': 2}
effects: prepare:1 unit-work:1[u2] unit-work:1[u1] unit-work:1[u3] implement:1 gate:1 implement:2 gate:2 implement:3 gate:3 finish:1
recorded steps of run-1: 14
```

Killed inside the pool, at the third item; the two finished child workflows are not run again:

```text
fresh run
  ran prepare:1
  ran unit-work:1[u1]
  ran unit-work:1[u2]
  !! SIGKILL at start of unit-work:1[u3]
resuming run-1: status ENQUEUED
  ran unit-work:1[u3]
  ran implement:1
  ...
```

With `labels=docs` and a gate that never passes:

```text
  ran docs:1
  ran implement:1
  ran gate:1 -> FAIL
  ran implement:2
  ran gate:2 -> FAIL
  ran implement:3
  ran gate:3 -> FAIL
ended: exhausted: gate on_fail max=2; edges taken: {'gate': 2}
```

Killed at `gate:3` again, then resumed with **one comment added to the interpreter's source**
(standing in for a dopflow upgrade between the crash and the resume):

```text
Application version: e102b9baea7dd4230802203f3b6083e1
No workflows to recover from application version e102b9baea7dd4230802203f3b6083e1
DBOS launched!
resuming run-1: status PENDING
(no further output; stopped by `timeout` after 20 s, exit 124)
```

DBOS computes the application version as an MD5 of the source of every workflow function plus the
DBOS version, and recovers only workflows of the running version. A changed interpreter, or a new
DBOS release, leaves every interrupted run pending, and a process that waits for it waits forever.
Pinning `application_version` in the configuration (the prototype tried `APP_VERSION=dop-1`)
recovers the run again, but then DBOS replays recorded step results into code that may have changed,
which is exactly the determinism its version hash protects.

### Answers

- **Which engine parts it replaces.** The replay check of completed nodes and the detection of a
  resumable run (`core.run` start, `nodes._execute_module`; about 90 lines), and in `journal.py`
  the replay log and `find_resumable_run` (about 110). The ceiling is about 200 lines. The graph
  walk and the edges stay: the interpreter is the same loop as `core._run_flow`, now under DBOS's
  determinism rules. The continuation of an interrupted agent node stays too: a DBOS step is atomic
  and cannot record anything while it runs (a step cannot call a step), so the session id an agent
  binds mid-session must go to dopflow's journal anyway.
- **Is workflow.yaml still the source.** Yes, if an interpreter is the DBOS workflow, as in the
  prototype. DBOS's own model (a workflow is a decorated Python function) would make every workflow
  Python code, which ends declarative validation.
- **`dop validate` and `dop diagram`.** Both keep working unchanged with the interpreter, because
  they read the YAML. DBOS adds no diagram.
- **What it installs or runs on the user's machine (P4).** `dbos` and 10 more packages (SQLAlchemy,
  psycopg with its binary, greenlet, croniter, click, python-dateutil, PyYAML, typing-extensions,
  tzdata): 41 MB and a `dbos` command. A run creates a SQLite system database (13 tables, 72 schema
  migrations applied on first launch, 240 KB after the example), starts a queue manager and a notification
  poller as background threads, and logs a link to the hosted DBOS Conductor console on every
  launch. Without a `conductor_key` it opens no network connection. Its own log calls the SQLite
  system database "for development and testing" and recommends PostgreSQL for production.
- **Premises it strains.**
  - P6 (continuity): the session reference of a running node is out of DBOS's reach (atomic steps),
    and a resume after a dopflow or DBOS upgrade does not happen unless the version is pinned.
    dopflow resumes today across upgrades by node key and attempt, and records the workflow text and
    code commit of each run.
  - P4 (opt-in): a second store with its own schema migrations and background threads on every
    user's machine, for a job the append-only journal already does, and a log line that advertises
    a hosted service.
  - ADR-0001 *Context* (crash-safe through an append-only journal): the journal stays, since every
    report reads it, so resume state would live in two stores.
  - P1, P2, P3 and P5 hold: the interpreter keeps dopflow's decisions, branches and adapters as they
    are; DBOS only records step results.

## 5. Comparison

| | SpiffWorkflow | DBOS |
|---|---|---|
| Example flow with `when:`, pool and bounded `on_fail` | runs | runs |
| Resume after SIGKILL | yes, from the snapshot the host saved | yes, by replaying recorded step results |
| Engine lines it could replace (ceiling) | about 420 (walk, edge counting, replay) | about 200 (replay, resumable-run detection) |
| Lines it adds | compiler and host loop, about 150 for a subset of the YAML | interpreter under determinism rules, queue setup |
| Interrupted agent node with its session (P6) | host saves mid-node | stays in dopflow's journal |
| Resume across a dopflow upgrade | yes (data, not code) | no, unless the version is pinned |
| Pool concurrency | host semaphore; BPMN has none | queue registered at process start |
| workflow.yaml stays the source | yes, compiled to BPMN | yes, interpreted |
| `dop validate`, `dop diagram` | unchanged; BPMN as an extra, unlaid-out drawing | unchanged |
| Installs (P4) | 2 packages, 14 MB | 11 packages, 41 MB, SQLite system database, background threads |
| Second record next to the journal | yes (snapshot) | yes (system database) |

## Recommendation

**Keep the own engine; adopt neither candidate, and adopt no part of either.** No ADR is needed.

The generic mechanics a library could carry are about a quarter of the engine (829 of 3447 lines),
and the part either candidate actually takes is smaller: about 420 lines for SpiffWorkflow, about
200 for DBOS. Both pay for it with a second record of the run next to the journal, which every
report, `dop audit` and `dop resume`'s plan keep reading; neither carries the continuation of an
interrupted session, which is the reason dopflow resumes at all (P6). SpiffWorkflow's price is a
compiler and host loop about as large as what it replaces, plus a restricted script engine to keep
P3. DBOS's price is a dependency tree and a database on every user's machine (P4), and its recovery
does not survive an upgrade of the code that runs it.

The three quarters that are domain (sessions, routing, lanes, board, findings, plan) stay in
dopflow either way, and so does the engine's shape. What would shrink the generic quarter more than
either library is internal: `_run_flow`, `_take_edge` and `_execute_module` pass the same eleven
arguments (`task`, `ws`, `journal` and the run state `replay`, `cursors`, `outputs`,
`force_resume_nodes`, `edge_counts`, `live_sessions`, `live_routes`, `fresh`) on every call; a run-state object would
remove a large share of the walk's 251 lines without a dependency.

When to look again: if dopflow needs parallel branches inside one task's flow (a BPMN parallel
gateway), or a standard BPMN export for people outside the project, SpiffWorkflow is the candidate,
with the YAML compiled to BPMN as above. Adopting it would need an ADR that states the BPMN as a
compiled form of `workflow.yaml` (never the source), which of the snapshot and the journal decides
on resume, and the script engine restriction that keeps P3. DBOS fits only if dopflow ever runs as
a long-lived service over PostgreSQL; that would amend P4 and the journal decision of ADR-0001.

## Found on the way

- `type: pool` does not do what [workflow.md](../reference/workflow.md#flows-and-steps) says. The reference
  says a pool "runs a flow per item, at most `concurrency` at once"; `core._run_flow` runs the pool's
  flow once (choosing an experiment's flow when one matches) and ignores `items`. The fan-out is the
  scheduler's: one lane per task, and the pool step's `concurrency` sets how many lanes run at once
  (`WorkflowSpec.lane_concurrency`). The reference or the engine needs a fix; this spike leaves both
  unchanged.
