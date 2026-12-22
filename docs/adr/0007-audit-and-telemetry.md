# ADR-0007: Audit classes, retention, integrity and telemetry export

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-11 |
| **Relates to** | [ADR-0001](0001-architecture.md), P1, P2, P4, P5; [ADR-0002](0002-pdca-loop.md); [ADR-0004](0004-evidence-not-enforcement.md) |
| **Task** | TASK-0069 |

## Context

Each run writes a growing set of files under `.dopflow/runs/<run-id>/`: the append-only journal (`events.jsonl`), copied workflow and policy files (`artifacts/`), rendered prompts (`artifacts/prompts/`), `exec` node logs (`logs/*.log`), agent session logs (`logs/*.jsonl`), declared outputs, and workspace snapshot refs (`refs/dop/`).
Two audiences read this material with different goals, retention horizons and storage needs.

1. **The pipeline engineer** optimizes a workflow across waves and A/B experiments ([ADR-0002](0002-pdca-loop.md)): cost per task, tokens and cache share, duration outliers, review rounds, rework and defect rates.
   This audience wants aggregated time series, waterfall traces and local deep-dives into session logs when a run misbehaves, and may either run an always-on Grafana stack or start a local Grafana only when inspecting reports.
2. **The process assessor or QA reviewer** (for example under Automotive SPICE, [ADR-0004](0004-evidence-not-enforcement.md) and `docs/spikes/aspice-evidence.md`) inspects a specific commit, task or release range years later.
   This audience wants complete, reproducible, tamper-evident records of what ran, on which configuration, and what every check reported, without reading raw LLM session logs.

One store cannot serve both cleanly: a telemetry backend with 90-day retention is no compliance archive, and a Git audit repository is no time-series database.
Both read from the same source of truth (`events.jsonl` and its hashed `artifacts/`), separated at export time through plugins.

```mermaid
flowchart LR
    Run["Run dir (.dopflow/runs)"] --> Export["Versioned export + redaction"]
    Export -->|"journal (Class A)"| Evidence["Evidence store plugin (audit-repo)"]
    Export -->|"OTLP push"| OTel["Always-on Grafana (Tempo, Mimir, Loki)"]
    Export -->|"dop export (SQLite)"| LocalGrafana["On-demand local Grafana"]
    Evidence --> AuditCLI["dop audit (Assessor / QA)"]
    OTel --> Engineer["Dashboards & traces (Engineer)"]
    LocalGrafana --> Engineer
```

## Decision

### 1. Scope: three material classes aligned with export levels

Every file a run produces belongs to one of three classes, matching the export levels `report`, `journal` and `full` (TASK-0118).

- **Class A — Audit evidence (`journal`, the default export level):**
  - `events.jsonl` with its declared outputs, findings, routes, usage, cost, duration, board transitions, `head` / `base_head`, `exec` command and exit code (TASK-0172), and opt-in `actor` ([ADR-0004](0004-evidence-not-enforcement.md)).
  - Hashed input and verification artifacts under `artifacts/`: `workflow.yaml`, `policy.yaml`, prompt source fingerprints (TASK-0164), and any declared verification report artifact (such as JUnit XML).
  - Redacted `exec` node logs (`logs/*.log`), because `exec` nodes run deterministic build and verification commands whose output is verification measure data (`03-50`).
- **Class B — Reproducibility and diagnostics (local by default, opt-in for export):**
  - Rendered prompts (`artifacts/prompts/`): useful for prompt tuning, but may inline task text or code snippets; prompt source hashes cover configuration identity in Class A.
  - Workspace snapshot refs (`refs/dop/`): temporary recovery and diff refs, never exported.
- **Class C — Raw debug output (local only; exported only when a workflow explicitly requests `full`):**
  - Per-node scratch directories (`tmp/<flow>_<node>-<attempt>/`): the `TMPDIR` of one node, holding whatever its processes wrote there.
  - Agent session logs (`logs/*.jsonl`): sit behind the opaque-session boundary ([ADR-0001](0001-architecture.md) P1) and can hold anything an agent read, including source code and secrets.
  - Wave evaluations in `docs/evaluations/` are derived PDCA reports, not primary audit records.

### 2. Storage: local working store plus two optional external sinks

- **Local (`.dopflow/runs/`):** stays gitignored and per machine as the working and crash-resume store (P4).
- **Evidence store (team and compliance):** published through opt-in audit plugins such as `audit-repo` (TASK-0120) at `journal` level.
  `dop audit` reads the local runs directory first and then configured `AuditSource` plugins in order (TASK-0119), so `run_id` references in `docs/evaluations/` and commit trailers resolve across machines once published.
- **Telemetry store (Grafana):** fed through opt-in exporter plugins.
  Grafana is an analysis view, never the primary compliance archive.

### 3. Retention, pruning and redaction

- **Local retention (`dop prune`):** configured per class in `policy.yaml` (local to the machine, P4), with sensible defaults such as `14d` for Class C (scratch directories, session logs and snapshot refs), `30d` for Class B (rendered prompts), and `90d` for Class A (journals, artifacts and `exec` logs).
  `dop prune` never deletes an active or parked run, and supports `--only-published` so Class A data is kept locally until an evidence plugin confirms publication.
- **External retention:** owned by the destination (for example 5–15 years in a protected audit repository or WORM bucket; 90–365 days in Grafana).
- **Redaction before data leaves the machine:**
  1. Structural exclusion: `report`, `journal` and telemetry exports never include agent session logs or rendered prompt bodies.
  2. Deterministic secret scrubbing in the core export pipeline: redacts known secret patterns (API keys, bearer tokens, private keys, `Authorization` headers, and user-configured patterns) across `error` fields, `exec` logs and, when `full` is requested, prompts and session logs.
  3. Personal data: `actor` enters the journal only when `workflow.yaml` enables it ([ADR-0004](0004-evidence-not-enforcement.md)); telemetry exporters omit or pseudonymize `actor` by default.

### 4. Export contract and Grafana plugins

- **Versioned schema contract:** `events.jsonl` and exported run envelopes carry a SemVer `schema_version` field so exporters, `AuditSource` readers and dashboards evolve without silent breakage.
- **Pluggable exporters (P4, P5, Decision 6):** telemetry exporters are separate distributions discovered via `entry_points` and configured in `policy.yaml`, keeping the core free of Grafana or OpenTelemetry dependencies.
  Export failures never fail or block a run; failed exports are logged and can be replayed with `dop export`.
- **Two Grafana paths, both as plugins:**
  1. **Always-on stack (`dopflow-otel`):** pushes OpenTelemetry (OTLP/HTTP) on run completion (or on demand via `dop export`):
     - **Traces (Tempo):** `run` -> `flow` -> `node` / `attempt` spans with route, experiment arm, sandbox and cache-ratio attributes for outlier inspection.
     - **Metrics (Prometheus / Mimir):** low-cardinality counters and histograms for tokens, cost (`NULL` / omitted when unknown), duration, review rounds, findings and outcomes (never labelled with `run_id` or `task_id`).
     - **Logs (Loki):** structured Class A journal events linked to the run's `trace_id`.
  2. **On-demand local Grafana (`dopflow-sqlite` / `dop export`):** exports local runs (or runs from an `AuditSource`) into a local SQLite database with tables for waves, runs, nodes and findings (unknown cost as `NULL`, never `0`) plus generated Grafana dashboards.
     A user without a running server can start a local Grafana on `127.0.0.1` only when inspecting reports, without needing an OTel collector during runs.

### 5. Inspection views

- **Single run:** `dop status` (live), `dop report <run>` (summary), `dop audit <rev>` (commit -> run -> task -> journal, local or via `AuditSource`), and the Grafana trace waterfall for timing outliers.
- **Wave and A/B benchmark (engineer, [ADR-0002](0002-pdca-loop.md)):** `dop report --since ...` for zero-infrastructure checks, and starter Grafana dashboards covering cost and efficiency (`$`/task, tokens, cache share, first-pass yield), quality and rework (findings by severity, repair rate, human verdicts, top outliers) and A/B experiment comparison (arm A vs. arm B).
- **Release and assessment (assessor, [ADR-0004](0004-evidence-not-enforcement.md)):** `dop audit <rev1>..<rev2>` (TASK-0173) producing a self-contained evidence bundle (JSON and plain text) without requiring Grafana access.

### 6. Integrity: opt-in hash chain plus external publication

- **Opt-in journal hash chain (`workflow.yaml`):** when enabled by a project that needs tamper-evident records (such as an Automotive SPICE project), each line in `events.jsonl` carries `prev_hash` and `event_hash` (SHA-256 over the canonical event JSON and previous hash), and references every hashed artifact under `artifacts/`.
  `dop audit --verify` validates the chain and artifact digests.
  The setting uses generic terminology in `workflow.yaml` (never naming a standard, per [ADR-0004](0004-evidence-not-enforcement.md)) and is off by default so ordinary development runs stay minimal.
- **External immutability:** publishing runs to a separate `audit-repo` (TASK-0120, with Git commit hashes and optional commit signing or protected branches) prevents local rewriting of the entire file.
  Both layers together provide end-to-end tamper evidence.

## Considered options

- **Use Grafana as the sole audit store.**
  Rejected: telemetry backends optimize for time-windowed aggregation and expire data; assessors need immutable, self-contained evidence per release range years later.
- **Prometheus pull instead of OTLP push.**
  Rejected: `dop run` is a CLI batch process, not a long-lived HTTP server; scraping requires a Pushgateway and still leaves traces and logs unsolved.
- **Only OTLP push, without a local file/SQLite export.**
  Rejected: forces solo developers and local workflows to run a Grafana/OTel stack continuously even when they only open Grafana occasionally to inspect wave reports.
- **Always-on hash chain for every run.**
  Rejected: projects without formal compliance requirements do not need hash-chain fields in every local journal event; making it opt-in in `workflow.yaml` matches how `actor` is gated in [ADR-0004](0004-evidence-not-enforcement.md).
- **Include agent session logs in the default export.**
  Rejected: crosses P1 (sessions are opaque) and risks leaking secrets and arbitrary repository files by default.

## Premise check

Checked against [ADR-0001](0001-architecture.md) and [ADR-0004](0004-evidence-not-enforcement.md):

- **P1 (session is opaque):** session logs remain Class C debug material; neither compliance exports nor telemetry parse runner internals.
- **P2 (deterministic, auditable, cross-session):** schema versioning, redaction, pruning and opt-in hash chaining belong in the core audit boundary.
- **P3 (objective signals):** audit classification, retention and export never steer control flow.
- **P4 (opt-in):** external publication, telemetry export, local pruning schedules, actor recording and journal hash chaining are all opt-in.
- **P5 (adapter isolation):** `dopflow-otel`, `dopflow-sqlite` and `audit-repo` live as separate plugin distributions behind `entry_points`.
- **ADR-0004 (generic terms):** no field, key or command names Automotive SPICE or any other standard.

## Consequences

- `TASK-0118` includes redacted `exec` logs in the `journal` level while keeping rendered prompts and agent session logs out of the default export.
- Core gains a versioned event schema, a deterministic secret-redaction filter on exports, an opt-in journal hash chain with `dop audit --verify`, `dop prune` for class-based local retention, and a `dop export` command feeding exporter plugins.
- Telemetry lives in two optional plugins (`dopflow-otel` for always-on stacks and `dopflow-sqlite` for on-demand local Grafana), both sharing the same schema contract and starter dashboards.
