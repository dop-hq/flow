# Benchmark: comparing workflow variants

A benchmark runs the same tasks under two workflow variants, A and B, and scores B against A. Each variant is its own workflow YAML with a distinct `name:`. Examples: a different review model, `min_severity: low`, a land flow with or without resolve, or another harness. The journal records the name in `run_started.workflow`, and `collect.py` lists it per run and in `summary.workflows`.

## Setup

- **Use the same tasks at the same base commit.**
  - Run each variant from a clean lane: `dop run <variant>.yaml --only <task-id> --no-land`. Run both variants of a task from the same main commit.
  - Landing would move main between the two variants.
  - A task that one variant already finished must go back to Ready before the other variant runs it. That reset is a board edit, so ask the user first.
- **Change one thing per variant pair.** Two changes at once make the result impossible to attribute.
- **Pick tasks of different sizes.** Include small and large tasks, because cost scales with diff size. Report $ per 100 added lines next to the absolute cost.
- **Repeat where you can.** With one run per task and variant, a difference smaller than about 30 % in cost or time is within run-to-run noise. Say so instead of claiming a win.

## Collect

Collect each variant separately, then compare the two summaries:

```
uv run python .claude/skills/evaluate-wave/scripts/collect.py --runs <A run ids> --workflow <A>.yaml --out a.json
uv run python .claude/skills/evaluate-wave/scripts/collect.py --runs <B run ids> --workflow <B>.yaml --out b.json
```

Pass each variant's own YAML as `--workflow`. Access levels come from it, and the read-only lane check depends on them.

## Report

Write one row per task, pairing A and B:
- cost
- time
- review rounds
- findings by severity
- open findings at the end
- criteria checked
- issues found after the run
- tokens and the cache share (`tokens`), plus harness, model and account (`routes`): needed whenever variants differ in model, session mode or prompt size

Below the table, give the totals, and a verdict per metric: better, same, worse, or within noise. Score the variant's hypothesis first; the metric it was built to move is the headline. Then list what got worse: a cheaper variant that misses more issues is a trade, not a win.
