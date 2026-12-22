# Spike: one expression language for all dopflow rules

- **Task:** TASK-0017
- **Date:** 2026-12-11
- **Premises checked:** [ADR-0001](../adr/0001-architecture.md) (P1–P6, four-question test), [ADR-0003](../adr/0003-optional-outputs.md)
- **Candidates:** CEL (three Python implementations), JSONLogic, simpleeval, extending the own `eval_when`
- **Result:** CEL, through `cel-expr-python`; recorded in [ADR-0006](../adr/0006-rule-language.md) (proposed)
- **Prototype:** `tests/test_rule_language_spike.py` (all four use cases, 23 tests, part of the test suite)

The library probes ran in a scratch virtualenv outside the repository (`/tmp/exprspike`).
This page quotes their output.
The prototype in the favourite is committed, so `uv run pytest` runs it; `cel-expr-python` is a dev dependency only and the core does not import it.

## The four places a rule is evaluated

| Use case | Today | Reads |
|---|---|---|
| Canonical status | `BuiltinRules.canonical_status`: the provider's status map, then `tasks.blocked_label` | the board's status and labels (the provider calls the rule, P5) |
| Intake | `intake.status` (a list) and `intake.labels` (all required) | the canonical `Task` |
| Transition criteria | none: `tasks.transitions.<event>.to` is a fixed status | the task, the run's outcome, declared outputs |
| Step `when:` and edge conditions | `eval_when` in `src/dopflow/engine/context.py` | the task, `run`, `failure`, `diff`, declared outputs, `history` |

The rules land in `workflow.yaml` files users check in, so the language is the commitment; the library that evaluates it can change if a second implementation of the same language exists.

## Requirements

1. **Safe:** no I/O, no side effects, no access to Python objects, guaranteed to terminate, bounded cost.
   A workflow comes from a repository, and `dop run` must not execute code from it beyond its `exec` commands.
2. **Checkable before a run:** `dop validate` catches a misspelt name, a type mismatch and a non-boolean result, against the task, the run and the declared outputs.
   This is P3 made static: a condition on a missing output fails, and an optional output never steers (ADR-0003).
3. **Clear errors:** a message names the rule and points at the position.
4. **Deterministic:** the same inputs give the same result, so a replayed run takes the same branches.
5. **Readable in YAML:** a rule is one line a user writes without reading a manual first.
6. **Maintained and installable:** a Python implementation under active maintenance, installable wherever dopflow is (Linux, macOS, Windows; Python 3.12 and later).

## Today's `eval_when`

`eval_when` splits on the words `or` and `and`, then on `==`, `!=` or ` in `, and looks names up with `_lookup`.
Its failures are silent; each line below was evaluated on this commit:

| Condition | Context | Result | Why |
|---|---|---|---|
| `task.title == "a or b"` | title `a or b` | `False` | the split on `or` cuts the string literal |
| `"sec" in task.title` | title `security` | `False` | `in` holds only for a list, tuple or set |
| `task.status = "ready"` | status `ready` | `False` | a typo, read as a truthiness test of the whole text |
| `task.statu == None` | any task | `True` | a missing name reads as `None` |

In the `when:` context `task.criteria` is the rendered text of the criteria, not a list, so no condition can test a criterion.
Growing this into a language for four use cases needs a real grammar first.

## Candidates

### CEL (Common Expression Language)

CEL is a language with a specification and a conformance suite, maintained by Google, and used for Kubernetes CRD validation rules and ValidatingAdmissionPolicy, Envoy's RBAC conditions and Google Cloud IAM conditions.
It is not Turing-complete: no loops, no recursion, no assignment; its macros (`all`, `exists`, `exists_one`, `map`, `filter`) iterate only over a list the rule is given.
It has no I/O: the only functions are the standard ones and those the host declares.
It has a static type checker against declared variables, and evaluates without side effects.
Its syntax is C-like (`&&`, `||`, `!`, `==`, `in`, `size(x)`, `x.startsWith("a")`), and a bare name holding a non-bool is no condition.

Three Python implementations exist:

| | `cel-expr-python` 0.1.4 | `cel-python` 0.5.0 | `common-expression-language` 0.10.0 |
|---|---|---|---|
| Maintainer | the CEL maintainers (`cel-expr` organisation), a binding of `cel-cpp` | Cloud Custodian | one person (`hardbyte`), a binding of the Rust `cel-interpreter` |
| Releases | 4, 2026-02-13 to 2026-11-06 | 10, 2021-05-06 to 2026-01-31 | 16, 2024-04-11 to 2026-09-15 |
| Repository | 88 stars, pushed 2026-12-09, Apache-2.0 | 178 stars, pushed 2026-10-26, Apache-2.0 | 43 stars, pushed 2026-11-07, Apache-2.0 |
| Install | binary wheels only: CPython 3.10–3.14 on manylinux x86_64 and aarch64, macOS x86_64 and arm64, Windows amd64; no sdist | pure Python on `lark`, but needs `google-re2` (binary), `pendulum`, `jmespath`, `pyyaml` | binary wheels for many platforms plus an sdist; pulls `typer`, `rich`, `prompt-toolkit`, `pygments` for its CLI |
| Static type check | yes, against declared variables, dotted names included | no | no |
| Misspelt name | `ERROR: <input>:1:5: undeclared reference to 'task.statu'`, with the line and a caret, before evaluation | `CELEvalError ("no such member in mapping: 'statu'", KeyError)` at evaluation | `KeyError 'statu'` at evaluation |
| `task.labels > 3` | `found no matching overload for '_>_' applied to '(list(string), int)'`, before evaluation | `found no matching overload for Token('RULE', 'relation_gt') …` at evaluation | `No such overload: …` with a hint, at evaluation |
| `task.status == 3` | `no matching overload for '_==_' applied to '(string, int)'`, before evaluation | `found no matching overload for Token('RULE', 'relation_eq') …` at evaluation | `false`, silently |
| `task.status = "ready"` | `Syntax error: unexpected token after expression`, with a caret | `CELParseError` with a caret and no message | `Syntax error: token recognition error at: '= '`, with a caret |
| Cost bound | a comprehension budget of about 10,000 iterations per evaluation (`Iteration budget exceeded`) | none observed | none observed |

`cel-expr-python` evaluates a trivial rule in about 1 µs.
An evaluation error that is no exception (a missing map key, a division by zero) comes back as a value of type `error`, and a missing variable as `No value with name "<name>" found in Activation`, which maps onto `UnproducedOutput`.

**Assessment.**
Maturity: the language is mature and widely deployed; `cel-expr-python` is young (0.1.x, ten months) but comes from the language's own maintainers and wraps their production C++ evaluator.
Safety: the strongest of the candidates, by design rather than by a blocklist.
Errors: the best, and only `cel-expr-python` reports them before a run.
Typing: declared variables with list and map types; an output whose schema says nothing reads as `dyn` and is checked at evaluation.
Fit: all four use cases, each in one line (see [Prototype](#prototype-in-the-favourite)).

### JSONLogic

| | `json-logic` 0.6.3 | `panzi-json-logic` 1.0.1 |
|---|---|---|
| Releases | 2015-12-03 to 2017-03-31 | 2021-09-11 to 2021-09-12 |
| Repository | 228 stars, last push 2023-12-19 | 26 stars, last push 2026-11-30 |

A rule is a JSON (here YAML) tree: `{"and": [{"==": [{"var": "task.status"}, "ready"]}, {"in": ["security", {"var": "task.labels"}]}]}`.

**Assessment.**
Maturity: the reference Python package has not been released since 2017; implementations disagree across languages on truthiness and edge cases.
Safety: good; rules are data, and every operator is the library's own.
Errors: none; every failure is a silent `false`, probed: `{"==": [{"var": "task.statu"}, "x"]}` gives `False`, `{">": [{"var": "task.labels"}, 3]}` gives `False`, and only an unknown operator raises (`Unrecognized operation: '='`).
Typing: none.
Fit: it expresses all four use cases, but a two-clause condition takes five to eight lines of YAML, and `when: "run.fresh"` becomes `when: {var: run.fresh}`.

### simpleeval

`simpleeval` 1.0.8: 27 releases from 2014-05-28 to 2026-09-12, one maintainer, 619 stars, a single file without dependencies.
It evaluates a Python expression by walking Python's AST inside the interpreter, guarded by a list of forbidden names and functions.

**Assessment.**
Maturity: long-lived and maintained.
Safety: weakest; four advisories in 2026 alone, all sandbox escapes or gaps in the blocklist: GHSA-44vg-5wv2-h2hg (high, CVE-2026-32640, modules leaking through objects), GHSA-7g86-mgxq-vq42 (the `operator` module), GHSA-v7m3-47hp-2wqw (`set` and `frozenset`), GHSA-r2q2-xmpm-7fvh (`os` functions).
Errors: at evaluation only, as Python exceptions (`NameNotDefined: 'statu' is not defined`, `KeyError 'statu'`, `TypeError`); `task["status"] = "ready"` evaluates to `"ready"`, a truthy string, with only a warning.
Typing: none.
Fit: familiar Python syntax for all four, but `all()` and `any()` exist only if dopflow passes them in, and attribute access to task objects is exactly the surface the advisories are about.

### Extending `eval_when`

A real grammar (for example `ast.parse(mode="eval")` with an allowlist of node types) would fix the four quirks above, needs no dependency, and could be type-checked against the same variables the prototype declares.

**Assessment.**
Maturity: whatever dopflow builds; no second implementation, no specification, no conformance suite.
Safety: an allowlist over Python's AST is safe if kept small; each added feature is a new review.
Errors: as good as dopflow writes them.
Typing: possible, as dopflow's own checker.
Fit: the four use cases need list predicates (every criterion checked, any label with a prefix), string functions, null handling and map access; the own language grows into a CEL subset without CEL's specification, and users learn a dialect found nowhere else.
Every syntax decision in it is a lock-in dopflow alone carries.

### Others dropped early

Jinja2 expressions (a template language, sandbox escapes in its history), JMESPath (a query language, weak at boolean logic, untyped), Rego/OPA (an external policy engine, far beyond rule size), Starlark (a programming language with statements and functions).

## Assessment matrix

| | Maturity | Safety | Error messages | Typing | Fit for the four |
|---|---|---|---|---|---|
| CEL, `cel-expr-python` | language mature, binding young (0.1.x) | by design: no I/O, terminates, iteration budget | position and caret, before the run | static, declared variables | all four, one line each |
| CEL, `cel-python` | 5 years, 0.x | by design | at evaluation; parse errors without text | none | all four |
| CEL, `common-expression-language` | 2 years, one maintainer | by design | at evaluation, good hints | none; mixed-type `==` is `false` | all four |
| JSONLogic | reference package unreleased since 2017 | data only | none, silent `false` | none | all four, verbose YAML |
| simpleeval | 12 years, maintained | blocklist, four escapes in 2026 | at evaluation, Python exceptions | none | all four, Python syntax |
| Own `eval_when`, extended | dopflow's to build | allowlist, dopflow's to keep | dopflow's to write | possible, dopflow's to write | after building lists, strings and nulls |

## Prototype in the favourite

`tests/test_rule_language_spike.py` implements the four use cases with `cel-expr-python`:

- `Rule` compiles one expression against typed variables, rejects a non-bool result type, and evaluates it; a missing variable raises the engine's `UnproducedOutput`, every other failure a `RuleError` naming the rule.
- The variables are typed from what dopflow already knows: `task.<field>` from `Task.model_fields`, each declared output from `output_schema` plus `history.<key>`, `snapshots.<module>` per module, and fixed sets for the board (`board.status`, `board.labels`, `board.mapped`), the `when:` context (`milestone`, `run.id`, `run.fresh`, `run.dir`, `runs.dir`, `failure.*`, `diff.*`, `base.ref`, `base.dir`, `lane.branch`) and transitions (`run.event`, `run.landed`).
- `CelRules` implements the `dopflow.rules.Rules` protocol with CEL for canonical status and intake, delegating units and start to `BuiltinRules`, and plugs into `select_tasks` unchanged.
- `CelTransitions` picks a status per run event by the first rule that holds.
- `WhenCondition` checks a `when:` or edge condition against the workflow's required outputs, and reads the engine's sections from the engine's own `_task_context`.

The same rules in YAML, as the ADR proposes them:

```yaml
tasks:
  status:                                  # first rule that holds; else the status map
    - to: blocked
      when: 'board.mapped == "blocked" || (board.mapped != "done" && "blocked" in board.labels)'
  transitions:
    success:                               # first rule that holds; none leaves the status
      - to: done
        when: 'run.landed && task.criteria.all(c, c.checked)'
      - to: in_review
intake:                                    # every rule holds
  - 'task.status == "ready" && !("wip" in task.labels)'
  - 'task.criteria.all(c, c.verifier != "human")'
flows:
  build:
    - use: security-review
      when: "'security' in task.labels"
    - use: fix
      when: 'review.findings.exists(f, f.severity == "high")'
```

What the tests show:

| Shown | Test |
|---|---|
| status rules reproduce `BuiltinRules(blocked_label=…)` on every status and label combination | `test_canonical_status_rules_reproduce_the_builtin_blocked_label` |
| status rules express what a status map cannot (a label prefix sends a ready task back to `todo`) | `test_canonical_status_rules_express_what_the_status_map_cannot` |
| intake rules reproduce `IntakeConfig` through `select_tasks`, and the skip reason names the failing rule | `test_intake_rules_reproduce_the_builtin_intake_through_select_tasks` |
| intake reads criteria and `meta` | `test_intake_rules_read_criteria_and_meta` |
| transition criteria pick a status by the run's outcome and the task's criteria | `test_transition_criteria_pick_the_first_status_whose_rule_holds` |
| transition criteria read declared outputs typed by their schema | `test_transition_criteria_read_declared_outputs_by_their_schema` |
| every condition in `dopflow.yaml` and `examples/build.yaml` checks unchanged | `test_every_condition_of_the_shipped_workflows_checks_unchanged` |
| `when:` reads the task, `run`, `failure` and findings | `test_when_reads_task_run_and_outputs` |
| an output no node produced yet raises `UnproducedOutput` (P3) | `test_when_on_an_output_no_node_produced_yet_raises_unproduced_output` |
| an undeclared output fails at check time | `test_when_cannot_read_an_undeclared_output` |
| an output a workflow declares optional is no variable, as an output or under `history.` (ADR-0003) | `test_when_cannot_read_an_output_the_workflow_declares_optional` |
| every name the engine's `when:` context offers is a variable, except the deprecated aliases | `test_when_variables_cover_every_name_the_engine_context_offers` |
| `when:` reads `milestone`, `base.ref`, `lane.branch`, `run.dir`, `snapshots.<module>` and criteria as a list | `test_when_reads_milestone_lane_base_snapshots_and_criteria_as_a_list` |
| a misspelt name, a type mismatch, an assignment typo and a non-bool result fail at check time with position | `test_a_misspelt_name_…`, `test_a_type_mismatch_…`, `test_an_assignment_typo_…`, `test_a_rule_that_gives_no_bool_…` |
| no function with I/O exists, and an evaluation stops at the iteration budget | `test_a_rule_has_no_function_with_io`, `test_an_evaluation_stops_at_the_iteration_budget` |

## Migration of today's `when:`

The six conditions the shipped workflows hold (`'security' in task.labels`, `run.fresh`, `diff.touches_tests`, `verify.has_new_reds` twice, `review.has_fix_tasks`) are valid CEL and check unchanged.
A user's condition differs from CEL in seven ways:

| Today | CEL |
|---|---|
| `a and b`, `a or b`, `not a` | `a && b`, `a \|\| b`, `!a` |
| a bare list or string as a truth value (`review.findings`) | `size(review.findings) > 0`, `x != ""` |
| `None` | `null` |
| `"x" in some.text` (always false today) | `some.text.contains("x")` |
| `unit.*`, `leaf.*` (deprecated aliases) and a deprecated output name (`review.has_fix_leaves`) | `task.*` and the new output name (`review.has_fix_tasks`); the old names are no variables |
| `attempt.*` (no `when:` context holds an attempt, so it reads `None`) | an undeclared reference; `attempt.*` stays a template-only name |
| `task.criteria`, `task.dod` as rendered text | lists of `{number, text, checked, verifier}`: `task.criteria.all(c, c.checked)` |

The first four are mechanical rewrites: since `dop validate` knows each output's type, it can print the CEL form of an old condition.
The last three are names or types that change; `dop validate` names the replacement.
Every other name today's `when:` context offers is a variable of the same name (`milestone`, `run.*`, `runs.dir`, `failure.*`, `diff.*`, `base.ref`, `base.dir`, `lane.branch`, `snapshots.<module>`, `history.<key>`).
`test_when_variables_cover_every_name_the_engine_context_offers` builds the engine's own context (without a journal, so without `history`) and fails on any name it offers that is neither a variable nor one of the deprecated aliases.

## Open points for the decision

- **Dependency risk.** `cel-expr-python` is 0.1.x and ships binary wheels only: dopflow would no longer install on musl (Alpine) or 32-bit platforms.
  `cel-python` evaluates the same language there, without the static check.
  One module behind a small interface (`Rule`) keeps the binding swappable.
- **Untyped outputs.** Most declared outputs have no schema (`output_schema` returns `{}`), so they read as `dyn` and are checked at evaluation only; typing grows as outputs declare schemas.
- **Units and start rules** stay in code (`BuiltinRules`); `paths_overlap` could become a declared pure function if they move to rules later.
- **Pool `items:`** is a lookup, not a condition, and stays out of scope.
