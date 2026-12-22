# ADR-0004: dopflow supplies evidence for a process standard and never enforces one

| | |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-12-11 |
| **Relates to** | [ADR-0001](0001-architecture.md), P2, P4, P5 |

## Context

A project that develops software with dopflow may be assessed against a process standard such as Automotive SPICE.
Such a standard assesses the project's processes, never a tool: a tool can only supply **evidence** that the assessed process ran as the project says.
`docs/spikes/aspice-evidence.md` maps the Automotive SPICE PAM 4.0 base practices onto the journal and ranks the gaps.

Three readings were on the table: dopflow as evidence supplier for an assessed project, dopflow's own development process, and tool qualification under ISO 26262-8.
This ADR takes the first.

## Decision

Apply these rules to every feature whose purpose is conformity with a process standard.

1. **Record, never enforce.**
   dopflow journals what happened and exports it.
   The project's process lives in its `workflow.yaml`: gates, edges and transitions with criteria already express it (P5).
   A feature adds journal facts or export views, and leaves control flow to the workflow.
2. **Generic terms in the product.**
   Events, fields, commands and exports name dopflow concepts: run, attempt, gate result, review, actor, configuration change.
   The mapping onto a standard's process areas and base practices lives in a page under `docs/`, so a revision of the standard changes that page and no code.
3. **The task is the traced unit.**
   dopflow links task, run, commits, gate results and review findings.
   The links from requirement to task belong to the board; a provider may pass the board's references through in `Task.meta`, and dopflow passes `meta` on without reading a key (P5).
4. **Personal data only on request.**
   An **actor** (who started, resumed, closed or accepted) enters the journal only when `workflow.yaml` turns it on (P4).
   The setting lives in `workflow.yaml` because the completeness of a project's evidence is the project's decision, versioned with it.
5. **Retention belongs to the audit plugins.**
   Journals stay on the machine that ran them; publishing them durably is the job of the audit plugins (milestone m-4).

The test for a conformity feature: it passes when it adds a fact to the journal or a view to an export, names only dopflow concepts, and records a person only behind a setting.

## Considered options

- **A built-in conformity mode** that requires reviews or baselines.
  Rejected: it duplicates what transitions with criteria already do and adds a second place where process rules live.
- **Exports structured by the standard's process areas and base-practice IDs.**
  Rejected: it couples dopflow's code to one revision of one standard; PAM 4.1 already replaced 4.0 while the spike was written.
- **Tool qualification under ISO 26262-8.**
  Out of scope: it is another standard and needs a validation suite, a safety manual and a known-defects list.

## Consequences

- An LLM review is evidence at session level only: dopflow cannot show what the agent examined inside the session (P1).
  Whether an assessor accepts it as review evidence is the assessor's call.
- Verification results per test case reach the journal as a declared output the project's command produces; dopflow parses no test-runner format (P3).
