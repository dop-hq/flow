# Product Roadmap

`dopflow` (`dop`) orchestrates coding agents between sessions with deterministic step order, bounded loops, append-only journals, and pluggable adapters ([ADR-0001](../adr/0001-architecture.md)).

## Active Milestone

- Wave autonomy and operator ergonomics

## Focus

- Keep wave execution deterministic, auditable, and crash-safe across isolated lanes.
- Provide concise Class A briefings and external PM workflows above waves ([ADR-0009](../adr/0009-pm-agent.md)).
- Measure cost, duration, and rework across waves to drive PDCA improvements ([ADR-0002](../adr/0002-pdca-loop.md)).

## Non-Goals

- Embedding LLM supervisor loops inside `dopflow` core.
- Inspecting or steering inside an active runner session beyond adapter capabilities (P1).
- Hosted SaaS control plane or mandatory cloud backend.
- Vector database or opaque RAG store for single-machine PM memory.
- Unbounded autonomous retries or auto-dispatching onto `opt_in` pay-per-token accounts.
