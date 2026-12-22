# ADR-0002: Process-accompanying PDCA loop

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-08 |
| **Depends on** | [ADR-0001](0001-architecture.md) |

**Amendments**

| Changes | By | What changed |
|---|---|---|
| Decisions 2 to 4 | 2026-12-11 | The commands that would carry the loop left this ADR; TASK-0193 holds them as an idea. |
| Decision 4 | TASK-0281, 2026-12-18 | The decisions on proposals are kept in the expectation files, [reference/runs.md](../reference/runs.md#dop-expectations), and in no separate ledger. |
| Decision 3 | TASK-0287, 2026-12-18 | `dop expectations` measures each metric an expectation names for the wave, from the journal, the collector's summary and plugin figures, so the evaluation reads the figures and no skill names a single experiment. |

## Context

A deterministic workflow engine prevents uncontrolled failures inside a run, but a static workflow still degrades or stagnates over time unless real run outcomes feed back into workflow, prompt, policy and routing improvements.

To keep improvements grounded in evidence rather than intuition, dopflow separates two loops:

1. **Inner loop (within a run):** bounded `on_fail` / `on_findings` edges per task and step, governed by `workflow.yaml`.
2. **Outer loop (across runs, PDCA):** evidence-based improvement of the workflow, the policy and the prompts themselves.

## Decision

```mermaid
flowchart LR
    P["PLAN: hypothesis and experiment in policy.yaml / workflow.yaml"]
    D["DO: runs journal what they did"]
    F["HUMAN SIGNAL: a person's verdict on a run's task"]
    C["CHECK: deterministic aggregation"]
    A["ACT: read-only proposals, a person decides, the decision is recorded"]

    P --> D
    D --> C
    F --> C
    C --> A
    A -- "accepted change or new experiment" --> P
```

1. **Plan: every process change states how it will be judged.**
   An experiment in `policy.yaml` declares its hypothesis, the samples it needs per arm and the metrics that decide it, beside the deterministic assignment of arms (`hash(task.id)`).
2. **Do: evidence costs no extra effort.**
   Every run journals per node its duration, tokens, cost, attempts, review findings, outcome and experiment arm.
   Automated checks miss defects found in manual testing or pull-request review, so a person's verdict on a run's task (ok, defect, rework, reverted, with a cause) attaches to that run.
3. **Check: deterministic aggregation first, at no LLM cost.**
   Aggregation across runs is plain code over journals and verdicts: it flags experiments that have their samples, recurring hotspots (high-rework nodes, frequent quota parks) and drift in duration, tokens and defect rate.
4. **Act: a person decides, and dopflow never changes its own process.**
   dopflow never modifies `workflow.yaml`, `policy.yaml` or prompts by itself.
   An optional, read-only LLM step reads only the compact aggregate, the verdicts' causes and the expectation files, and proposes changes in four ranked kinds:
   1. **Mechanize** (highest leverage): turn a recurring review or human finding into a deterministic check.
   2. **Graduate or tune policy:** promote a winning experiment arm or adjust accounts and tiers.
   3. **Adjust the workflow:** add or remove a node, tighten a `when:` condition, tune a loop's `max`.
   4. **Refine a prompt:** a targeted fix for a repeated agent mistake.

   Every decision on a proposal is recorded in its expectation file ([reference/runs.md](../reference/runs.md#dop-expectations)): a proposal that is built is a file whose `status` moves from `open` to `kept`, `reverted` or `adjusted`, and a rejected one is a file with `status: rejected` and a one-line `reason`, so a rejected idea is not proposed again.
