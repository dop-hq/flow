# ADR-0003: Optional outputs never steer

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Amends** | [ADR-0001](0001-architecture.md), P3 |

## Context

P3 says a declared output that is missing or invalid fails the node. Every declared output so far
is a signal the flow branches on, such as `review.findings`, and for those the rule is right: a
branch must never read a value the session did not deliver.

Some outputs only carry information onward: a one-line `<module>.summary` for the commit message,
a board comment or a handover. If such an output were required, an attempt that did its work could
still fail because the agent forgot a sentence. If it stayed undeclared, it could not leave the
session at all (P1).

## Decision

A module may declare an output as **optional**. A missing optional output does not fail the node.

An optional output never steers: no `when:`, no edge condition and no loop stop condition may read
it. The static validator enforces this: a workflow in which anything that decides control flow
reads an optional output is invalid.

The history records a missing optional output as absent. That keeps "the agent did not say" apart
from an explicit empty value. An optional output that is present but invalid still fails the node,
as P3 requires.

P3 holds for everything the engine branches on: those outputs remain required and schema-valid.

## Considered options

- **Implicit `summary` on every agent node.** Rejected: an agent delivers a summary only if its
  prompt asks for one. dopflow would have to add text to every prompt behind the workflow author's
  back, but prompts belong to the repo (layer 1). It would also add a fixed item to what leaves
  every session (P1). Modules declare `summary` like any other output.
- **Optional outputs that may steer, with a default when missing.** Rejected: a branch would then
  act on a value no session produced, which is what P3 exists to prevent.
