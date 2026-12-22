# ADR-0009: External PM agent above waves with file-backed memory

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-15 |
| **Relates to** | [ADR-0001](0001-architecture.md) (P1–P6); [ADR-0002](0002-pdca-loop.md); [ADR-0005](0005-wave-model.md); [ADR-0007](0007-audit-and-telemetry.md) |
| **Task** | TASK-0218 |

## Context

`dopflow` executes waves and unit runs deterministically once tasks are ready on the board ([ADR-0005](0005-wave-model.md)).
The work *above* a wave remains manual: sharpening task scope before a run starts, composing the next wave, triaging parked or exhausted runs, evaluating wave outcomes ([ADR-0002](0002-pdca-loop.md)), and capturing product decisions.

An always-on product-management (PM) agent can take over that preparation and triage while the operator stays in charge of product vision, architecture premises, and go/no-go calls.
The operator interacts with this agent from two frontends: Slack (via Socket Mode while away from the desk) and local terminal harnesses (`agy`, `claude`) at the workstation.
Both frontends must share one memory without pulling LLM judgment into `dopflow`'s deterministic control flow.

## Decision

### 1. Boundary: external consumer above the engine, never in the core

The PM agent lives outside `dopflow` core as an opt-in external consumer configured per machine in `policy.yaml` (P4).
It operates *above* waves and never steers an active run's control flow (P2, P3).

```mermaid
flowchart TB
    OP["Operator (Slack / Terminal)"] <-->|"briefings, Go/No-Go"| PM["PM Agent"]
    PM -->|"reads Class A & CLI"| CLI["dop status / report / audit"]
    PM <-->|"reads & updates"| MEM["File-backed memory (PM_STATE.md, log/)"]
    PM <-->|"reads & drafts"| REPO["Repo truth (.backlog/, docs/adr/, ROADMAP.md, DECISIONS.md)"]
    ENG["dopflow engine"] -->|"NotifierEvent (failed, parked, wave done)"| NOTIF["Notifier plugin"]
    NOTIF -->|"wakes"| PM
    HB["Heartbeat timer"] -->|"stalled check"| PM
```

The PM agent receives triggers from three sources:

1. **Event push via `dopflow.notifiers`:** a machine-local notifier in `policy.yaml` forwards `NotifierEvent` records (run failure, `parked`, exhausted loop, wave completion) to the PM daemon.
   Notifier errors never block or fail a run.
2. **Stalled-run heartbeat:** a periodic local check runs `dop status` deterministically and wakes the PM agent only when a run has had no journal event past a threshold or a parked task has aged out.
3. **Direct operator messages:** Slack (Socket Mode, outbound WebSocket only, no public port) or a local terminal session (`agy`, `claude`).

### 2. Evidence boundary: Class A only by default

The PM agent reads `dop status`, `dop report`, `dop audit`, Class A journal files (`events.jsonl`, hashed `artifacts/`, redacted `exec` logs), the board (`.backlog/`), ADRs (`docs/adr/`), and wave evaluations (`docs/evaluations/`).
It stays outside Class C agent session logs (`logs/*.jsonl`) to respect opaque sessions (P1), limit token burn, and keep secrets and raw untrusted tool output out of external model calls ([ADR-0007](0007-audit-and-telemetry.md)).

### 3. Authority stages

The PM agent operates under explicit authority stages, starting at Stage 1:

- **Stage 1 (Read, draft, notify — default):** reads Class A evidence and repo state, sharpens task drafts, proposes wave plans, triages escalations, and sends concise briefings with cited run IDs, nodes, and exit codes or findings.
  Every board or repo change stays a draft or proposal until the operator approves it.
- **Stage 2 (Operator-confirmed commands):** proposes exact `dop` commands (`dop run`, `dop resume`, `dop move`, `dop close`) or board transitions and executes them only after an explicit `Go` from the operator.
- **Stage 3 (Bounded autonomy — opt-in):**
  - **Bounded task dispatch (intake replenishment):** when the intake queue is empty or active lanes are in verification/landing with free capacity, the PM agent promotes sharpened, acceptance-criteria-complete `To Do` tasks from the operator-approved active milestone to `Ready` (and optionally starts a wave) within hard deterministic limits: a WIP/batch cap, a per-window dispatch budget, positive quota headroom (never auto-dispatching onto `opt_in` pay-per-token accounts), and a stop-on-red rule that halts dispatch whenever the base or last wave is red or escalated.
    Brand-new ideas or tasks touching an ADR premise or `Non-Goal` still require explicit operator `Go`, and every dispatch is announced to the operator and logged.
  - **Bounded transient retry:** strictly idempotent, rate-limited recovery (such as at most one retry after a confirmed transient infrastructure failure) enforced by deterministic counters outside the LLM, with every action recorded as an auditable event.

Architecture decisions (breaking a premise or accepting a new ADR), product scope and non-goals, releases, and raising dispatch budgets remain operator decisions.

### 4. Shared file-backed memory (Option A: single-machine local state)

Slack and terminal sessions are stateless frontends over one shared file layout, so context transfers seamlessly between mobile Slack and workstation `agy`/`claude` sessions without a vector database.

Three layers keep durable truth separate from working state and avoid Git merge conflicts with feature branches and worktrees:

1. **System of record (Git-tracked in the project repo):**
   - Existing sources: `.backlog/`, `docs/adr/`, `docs/evaluations/`, and live `.dopflow/runs/` via `dop` CLI.
   - `docs/product/ROADMAP.md`: vision, active milestone, and explicit non-goals.
   - `docs/product/DECISIONS.md`: short append-only product decision log (date, decision, reason) so rejected ideas do not resurface.
2. **Working memory (local, outside Git feature branches):**
   - `~/.dopflow-pm/<project>/PM_STATE.md` (or gitignored `.dopflow/pm/PM_STATE.md`): a concise living summary (target under two pages) holding active waves and run IDs, open questions awaiting the operator, current priorities, and agreed next steps.
   - Updated by whichever frontend (Slack or terminal) concludes a meaningful interaction.
3. **Episodic log (local, append-only):**
   - `~/.dopflow-pm/<project>/log/YYYY-MM.md`: distilled entries (date, channel, topic, outcome or decision) rotated out of `PM_STATE.md` so working memory stays bounded and searchable by text tools.

Each trigger (notifier event, heartbeat, or operator message) runs in a fresh, short-lived session seeded with the manual, `PM_STATE.md`, and the current trigger (plus a short sliding window of recent messages for an active Slack thread) rather than one long-lived session that repeatedly auto-compacts.
The close-out step acts as explicit, human-editable compaction by keeping `PM_STATE.md` under two pages and rotating resolved items into `log/YYYY-MM.md`; a deterministic line-count guard in the daemon triggers a dedicated distillation pass if `PM_STATE.md` exceeds its threshold.

The operating manual for the agent lives in [PM agent operating manual](../recipes/pm-agent-manual.md).

### 5. Role separation

The PM agent covers product preparation and delivery triage (Technical PM / Chief of Staff).
Architectural enforcement stays in `dopflow`'s deterministic gates, review nodes, and ADRs rather than inside the PM agent's prompt, avoiding a conflict of interest between shipping scope and defending architecture invariants.

## Considered options

- **Embed the PM agent inside `dopflow` core as a supervisor loop.**
  Rejected: violates P2 (core decides only what is deterministic and auditable) and P3 (control flow branches only on objective signals), and corrupts A/B experiment comparability ([ADR-0002](0002-pdca-loop.md)).
- **Run one long-lived session relying on harness auto-compaction.**
  Rejected: repeated auto-compaction drifts over time, weakens manual instructions, and splits context between Slack and terminal harnesses; short-lived sessions over `PM_STATE.md` keep compaction explicit, inspectable, and shared across frontends.
- **Store memory in Slack thread history or a single harness's session store.**
  Rejected: breaks continuity between Slack and terminal harnesses (`agy`, `claude`) and makes memory opaque and hard for the operator to inspect or correct.
- **Commit `PM_STATE.md` and episodic logs on feature branches.**
  Rejected: creates recurring Git merge conflicts across lanes and worktrees; Option A keeps mutable working state outside code branches on the single workstation, with an optional dedicated Git state repository left open for a future multi-host setup (Option B).
- **Use a vector database (RAG) for PM memory.**
  Rejected for v1: plain Markdown files under a clear hierarchy are inspectable, editable by hand, zero-infrastructure, and sufficient at single-project scale.
- **Allow unbounded autonomous task dispatch or `dop resume` on every failure.**
  Rejected: bypasses `dopflow`'s `max >= 1` loop bound (P3), risks retry storms and scope creep on autopilot, and exposes the workstation to indirect prompt injection from untrusted `exec` logs; Stage 3 dispatch therefore requires an operator-approved milestone, complete acceptance criteria, WIP/budget caps, and stop-on-red.

## Premise check

Checked against [ADR-0001](0001-architecture.md) and the four-question feature test:

- **P1 (session is opaque):** the PM agent reads Class A evidence only and never inspects runner internals or Class C session logs.
- **P2 (deterministic, auditable, cross-session):** `dopflow` core stays unchanged; the PM agent is an external consumer that invokes documented `dop` commands only with operator approval.
- **P3 (objective signals):** no workflow branch depends on PM agent text; bounded loops and transitions remain enforced by `dopflow`.
- **P4 (opt-in):** the notifier, heartbeat, Slack Socket Mode daemon, and local memory directory are all opt-in per machine.
- **P5 (adapter isolation):** Slack or webhook delivery sits behind the existing `dopflow.notifiers` protocol, keeping external messaging SDKs out of the core.
- **P6 (continuity):** run continuity stays in `dopflow`'s journal; PM continuity across Slack and terminal harnesses lives in plain local files.
