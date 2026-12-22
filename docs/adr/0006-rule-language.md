# ADR-0006: CEL is the one language for dopflow's rules

| | |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-12-11 |
| **Relates to** | [ADR-0001](0001-architecture.md), P3, P5; [ADR-0003](0003-optional-outputs.md) |
| **Task** | TASK-0017 |

## Context

dopflow evaluates a condition in four places: which status a board task has (canonical status), which tasks it picks up (intake), which status a task moves to after a run (transition criteria), and whether a step runs or an edge is taken (`when:`).
Only the last is a language today: `eval_when`, a split on the words `and` and `or` and on `==`, `!=` and ` in `.
It fails silently: a string literal containing `or` is cut apart, `in` never matches a substring, `task.status = "ready"` is false and a misspelt name is `None`.
Canonical status and intake are fixed settings (`tasks.blocked_label`, `intake.status`, `intake.labels`), and a transition has no condition at all.

Users write these rules into checked-in workflows, so the language is hard to take back.
The spike `docs/spikes/rule-language.md` compares CEL (three Python implementations), JSONLogic, simpleeval and extending `eval_when` on maturity, safety, error messages, typing and fit, and prototypes the four use cases in CEL (`tests/test_rule_language_spike.py`).

## Decision

1. **One language.**
   Every rule dopflow evaluates from configuration is a CEL expression giving a bool: canonical status rules, intake rules, transition criteria, step `when:` and edge `when:`.
2. **Checked before a run.**
   `dop validate`, and `dop run` before the first node, compile each rule against typed variables and reject a misspelt name, a type mismatch or a result that is no bool, naming the rule with line, column and caret.
   The variables are:
   - `task.<field>` for every field of the canonical `Task`, typed from the model, so `task.criteria` and `task.dod` are lists of `{number, text, checked, verifier}` (a template keeps reading them as rendered text);
   - each required declared output under its key, typed by its schema (`dyn` when the schema says nothing), and `history.<key>`;
   - for `when:`, every name today's `when:` context offers besides `task` and the outputs: `milestone`, `run.id`, `run.fresh`, `run.dir`, `runs.dir`, `failure.node`, `failure.error`, `diff.touches_tests`, `diff.files`, `diff.lines`, `base.ref`, `base.dir`, `lane.branch` and `snapshots.<module>` for every module;
   - `run.event` and `run.landed` for transition criteria;
   - `board.status`, `board.labels` and `board.mapped` (the status the provider's status map gives) for canonical status rules.
   An optional output is no variable, so a rule that reads one fails validation (ADR-0003).
   `attempt.*` is no variable either: the engine builds a `when:` context without an attempt, so it is a template-only name, and a condition on it reads `None` today.
3. **Objective at run time (P3).**
   A rule reading a declared output no node has produced yet raises `UnproducedOutput`, as today.
   Any other evaluation error fails the node that evaluated it, with the rule's name; a rule is never read as `false` because it broke.
4. **Shapes.**
   - `tasks.status`: an ordered list of `{to, when}`; the first rule that holds decides, and none leaves the status map's answer.
   - `intake`: a list of rules a task must all meet; a skipped task's reason names the first rule it fails.
   - `tasks.transitions.<event>`: an ordered list of `{to, when}` with the existing `labels` and `comment`; the first that holds applies, a `to` without `when` always holds, and none writes nothing.
   - `when:` on a step or an edge: one rule.
   The provider still calls the status rule with its board's own status and labels; the rule sees nothing else of the board (P5).
5. **No I/O, bounded cost.**
   dopflow declares no function with I/O, a clock or randomness; a function it adds is pure and deterministic, so a replayed run takes the same branches.
   An evaluation stops at the implementation's iteration budget.
6. **Implementation.**
   `cel-expr-python`, pinned, behind one module of the core, so another CEL implementation (`cel-python`) can replace it without changing a rule.
7. **Migration.**
   Today's `when:` syntax is not kept as a second grammar.
   The conditions in the shipped workflows are valid CEL unchanged; for a user's condition using `and`, `or`, `not`, `None` or a bare non-bool, `dop validate` names the condition and prints its CEL form.
   Three more changes reach a user's condition, and `dop validate` names each:
   - the deprecated context aliases `unit.*` and `leaf.*` and the deprecated output names (`review.has_fix_leaves`) are no variables; the message names `task.*` and the new output name;
   - `attempt.*` is an undeclared reference, where today it reads `None`;
   - `task.criteria` and `task.dod` are lists, where today they are rendered text, so a text test on them (`'#1' in task.criteria`, always false today) becomes a type error.
   The change is breaking and goes into `CHANGELOG.md`; dopflow is 0.x.
   `intake.status`, `intake.labels` and `tasks.blocked_label` keep loading as shorthand for the rules they equal.

## Considered options

- **Extend `eval_when` into a real grammar.**
  Rejected: the four use cases need list predicates, string functions, null handling and map access, so the own language grows into a CEL subset without CEL's specification, conformance suite or second implementation, and users learn a dialect found nowhere else.
- **JSONLogic.**
  Rejected: no error at all (a misspelt name or a type mismatch is a silent `false`), no typing, a reference Python package unreleased since 2017, and a two-clause condition takes five to eight lines of YAML.
- **simpleeval.**
  Rejected: it evaluates Python's AST inside the interpreter behind a blocklist, with four sandbox advisories in 2026; errors come only at evaluation, an assignment typo evaluates to a truthy string, and there is no typing.
- **CEL through `cel-python`.**
  Kept as the fallback: pure Python on `lark`, but it needs the binary `google-re2`, has no static type check, and reports a syntax error with a caret and no message.
- **CEL through `common-expression-language`.**
  Rejected: one maintainer, no static type check, and `task.status == 3` evaluates to `false` instead of an error.

## Consequences

- A typo or type error in any rule fails `dop validate` with its position instead of steering a run silently.
- Canonical status, intake and transitions become expressible without code (a label prefix that holds a task back, `done` only with every criterion checked), and `BuiltinRules` keeps unit and start rules.
- The core gains a binary dependency on a 0.x binding: dopflow installs only where `cel-expr-python` ships a wheel (CPython 3.10–3.14 on glibc Linux x86_64 and aarch64, macOS, Windows amd64), and its API may still change.
- A declared output without a schema is checked only at evaluation; typing a rule fully needs the output to declare its schema.
- The prototype in `tests/test_rule_language_spike.py` is the starting point of the implementation, and its tests move along with it.
