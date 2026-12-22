# Spike: which Automotive SPICE evidence dopflow can supply

- **Status:** Spike (findings and ranked gaps; no code changed)
- **Date:** 2026-12-11
- **Premises checked:** [ADR-0001](../adr/0001-architecture.md) (P1–P6, four-question test)
- **Related:** [TASK-0164](../../.backlog/tasks/task-0164%20-%20A-resume-compares-its-workflow-policy-prompts-and-dopflow-code-with-the-interrupted-runs-and-warns-or-stops-as-the-workflow-configures.md) (SUP.8 at resume), milestone `m-4` (audit-log plugins, TASK-0118 to TASK-0123)

## Question and frame

A customer project develops software with dopflow and is assessed against Automotive SPICE. Which base practices (BPs) and output information items can dopflow supply evidence for, and which facts does its journal already record?

dopflow is an evidence supplier here. It is not the assessed process, and it is not a qualified tool in the sense of ISO 26262-8 (out of scope). The assessed project owns its process, its requirements, its board and its repository. dopflow contributes records of what its runs did between sessions (ADR-0001, "The line").

Rating scale used below:

| Rating | Meaning |
|---|---|
| **Recorded** | The journal or a dopflow-written artifact already holds the fact an assessor asks for. |
| **Partly** | Some of the fact is recorded; the gap column names what is missing. |
| **Not recorded** | dopflow could record it within its premises, but does not. |
| **Out of reach** | The fact is content or a decision of the project, the board (TaskProvider, P5), the runner (P1) or the organization. dopflow can at most carry a pointer to it. |

## Sources

- **Read:** *Automotive SPICE Process Reference Model / Process Assessment Model, Version 4.0*, VDA QMC Working Group 13, 2023-11-29, status Released. Source: <https://vda-qmc.de/wp-content/uploads/2023/12/Automotive-SPICE-PAM-v40.pdf> (153 pages, sha256 `d254c8f4c84c…`). The PDF page index equals the printed page number. Citations below read "§section, p. N". BPs are in chapter 4. PA 2.1/2.2 are in §5.3 (pp. 101–105). Information item characteristics are in Annex B (pp. 122–141).
- **Checked, not used for citations:** *Automotive SPICE PAM 4.1*, VDA QMC, 2026-08-24, <https://vda-qmc.de/wp-content/uploads/2026/09/Automotive-SPICE-PAM-v41.pdf>. The VDA QMC publications page lists 4.0 as legacy, so an assessment in 2027 likely uses 4.1. For every process in scope, 4.1 keeps the same BP IDs, the same count of BPs and the same BP titles apart from editorial changes, mostly added articles (e.g. "Verify the integrated software." is unchanged; "Control modifications." becomes "Control the modifications."). BP bodies, notes, output information tables, PA 2.2 and Annex B were **not** compared in detail between 4.0 and 4.1.
- **Not read:** the VDA *Automotive SPICE Guidelines*. They are print-only and sold through the VDA webshop: the 2nd edition of November 2023 for PAM 4.0, and the 3rd edition of July 2026 for PAM 4.1. The Guidelines hold the rating rules and recommendations that decide how an assessor weighs tool-generated evidence. Those rules are therefore **unverified** here.
- No blog or training material was used for BP wording.

## What the journal records

`events.jsonl` (`src/dopflow/journal.py`) holds one event per fact. The fields that matter for evidence are these:

| Event | Fields relevant as evidence |
|---|---|
| `run_started` | `run_id`; `task` as read (`id`, `title`, `description`, `criteria`, `definition_of_done`, `notes`); `workflow_file` and `policy_file` (`path`, `sha256`, copy under `artifacts/`); `dopflow_version`, `dopflow_commit`, `dopflow_dirty`; `base_commit`, `base_name`; `resumed` |
| `node_started` | `node_id`, `flow`, `step_id`, `module`, `node_type`, `attempt`; route (`account`, `harness`, `model`, `effort`, `experiment`, `arm`); `prompt_path` (the rendered prompt, kept under `artifacts/`); `log_path`; enforcement (`access`, `sandbox`, `credentials_withheld`, `checkout`) |
| `session_bound` | `session_id` of the runner session |
| `node_completed` / `node_failed` | declared `outputs` (schema-valid, P3), `absent`, `end_kind`, `error`, usage and cost, `duration_ms`, actual `model`; `head` / `base_head` **only when the node moved them** |
| `edge_taken` | `edge` (`on_fail` / `on_findings`), `target`, `count` |
| `loop_ended` | `reason` (`no_blocking`, `stagnation`, `max`), `outcome`, `open_findings`, `residual` |
| `snapshot_taken` | `ref` of the workspace at the end of an attempt, **only for modules a `{{snapshots.<module>}}` placeholder asks for** |
| `board_transition` | `task_event` (`start`, `success`, `landed`, `failure`, `exhausted`, `parked`), `status`, labels added and removed, `ok`, `error` |
| `attempt_comment`, `run_summary_note`, `residual_note_posted`, `open_human_criteria` | what dopflow posted to the board, and which criteria only a person can verify |
| `run_completed`, `run_closed`, `lane_release`, `workflow_changed`, `deprecated_term` | end state and `park`; close reason; lane kept or released; workflow file changed since parse |

The following facts sit outside the events:

- **Exec log.** An exec node's log file (`log_path`) holds the rendered command, both output streams and `exit <code>`. `node_failed.error` holds the tail of the output or `exit N`. No event carries the command or the exit code.
- **Commit trailers.** The workflow's commit module adds `Task:` and `Dopflow-Run:` trailers (`dopflow.yaml`, CONTRIBUTING.md).
- **`dop audit <rev>`** (`src/dopflow/audit.py`) goes from a commit to its run and task, and falls back to the journal's `head` / `base_head` when a commit has no trailer.
- **`dop report`** (`src/dopflow/report.py`) builds outcome, cost, time, review rounds, loop state, `criteria_checked` (from the `review.criteria` output) and commit from the journal alone.
- **`dop status`** shows the live scheduler or the latest reconstructed run.
- **Local only.** Journals stay on the machine that ran them.
- **No identities.** No event names a person: not the operator who started, resumed or closed a run, and not the one who answered a park.

## Coverage by base practice

The tables list every BP in scope. "Items" names the output information items the PAM's table maps to the BP's outcomes. A dash in the evidence column means dopflow contributes nothing.

### SUP.8 Configuration Management (§4.8.2, pp. 81–83)

Items: 18-53 CI selection criteria, 01-52 CI list, 16-03 CM system, 13-08 baseline, 14-01 change history, 15-56 configuration status, 13-51 consistency evidence, 06-52 backup and recovery information.

| BP | Paraphrase | Page | Items | Rating | dopflow evidence | Gap |
|---|---|---|---|---|---|---|
| BP1 | Define CI selection criteria and identify CIs | 81 | 18-53, 01-52 | Partly | `run_started.workflow_file`, `policy_file` (hash and copy), `dopflow_version` / `dopflow_commit` name the items a run ran under | Selection is the project's decision (out of reach). Prompt **source** files are not fingerprinted, only the rendered prompt per attempt (TASK-0164 AC #1). |
| BP2 | Define CI properties (status model, location, access) | 81 | 01-52 | Out of reach | — | The status model belongs to git and the board (P5). |
| BP3 | Establish CM mechanisms, incl. control of parallel modification | 82 | 16-03, 14-01 | Recorded (when the workflow lands through a gated land flow) | One lane (branch and worktree) per task is core. Gated landing is workflow configuration: this repository's `dopflow.yaml` sets `scheduler.land: land` (rebase, resolve, gate, merge); a customer workflow may differ. `node_completed.head` / `base_head`, `lane_release`. Note 7 names "branch and merge management". | The CM system itself is git; dopflow shows that the project applies it. |
| BP4 | Control modifications using the CM mechanisms | 82 | 16-03, 14-01 | Partly | Every change goes lane → gates → land. Trailers and `dop audit` tie each commit to a run. `workflow_changed` covers a change between parse and start. | A resume under a changed workflow, policy, prompt or dopflow commit is silent (TASK-0164). |
| BP5 | Establish baselines for internal use and delivery | 82 | 13-08 | Not recorded | `base_commit` at start and the landed `base_head` identify states | dopflow creates no baseline and names none. A tag is the WorkspaceProvider's job and is opt-in (P4, P5). |
| BP6 | Record, summarize and communicate CI and baseline status | 82 | 15-56 | Partly | `dop status`, `dop report`; `run_summary_note` and `board_transition` on the board | The CI status overall is git's and the board's; dopflow reports only its runs. |
| BP7 | Ensure CI information and baselines are complete and consistent | 82 | 13-51, 13-08 | Partly | Hashes and copies of workflow and policy; `dopflow_dirty`; `workflow_changed` | No resume comparison (TASK-0164). No record of which tree a gate verified (see SWE.4–6). |
| BP8 | Verify availability of backup and recovery mechanisms | 82 | 06-52 | Out of reach | Crash-resume and `refs/dop/` park and snapshot refs recover **runs** | Backup of the CM system belongs to the organization. The journal itself has no backup or publication yet (`m-4`). |

### SUP.9 Problem Resolution Management (§4.8.3, pp. 83–85)

Items: 13-07 problem, 15-55 problem analysis evidence, 15-12 problem status.

| BP | Paraphrase | Page | Items | Rating | dopflow evidence | Gap |
|---|---|---|---|---|---|---|
| BP1 | Uniquely identify, describe and record each problem, with a status | 84 | 13-07 | Partly | `node_failed` (`end_kind`, `error`, log), `run_completed.error` / `park`, findings (`id`, `file`, `line`, `severity`, `body`) in declared outputs | These are run-level records. The problem record lives on the board (P5). `Finding.id` is optional, so findings have no stable identity across rounds and runs. No submitter is recorded. |
| BP2 | Determine cause and impact; categorize | 84 | 13-07, 15-55 | Partly | Finding `severity` is a categorization; a diagnosis node's declared output can carry a cause | The analysis is content (out of reach), and no author is recorded. |
| BP3 | Authorize urgent resolution action | 84 | 13-07 | Out of reach | — | This is a person's decision. |
| BP4 | Raise alert notifications for high-impact problems | 84 | 13-07 | Partly | `board_transition` on `failure` / `exhausted` / `parked`; `attempt_comment` | Alerts beyond the board depend on the notifier plugins. |
| BP5 | Initiate resolution, or raise a change request | 84 | 13-07 | Partly | `edge_taken` (`on_fail` / `on_findings` → repair or fix, with `count`); `residual_note_posted` for findings no loop acted on | Only problems found inside a run are covered. |
| BP6 | Track problems to closure, accepted by stakeholders | 84 | 13-07, 15-12 | Partly | `loop_ended` (`reason`, `outcome`, `open_findings`) closes each finding loop in a bounded way (P3) | No stakeholder acceptance and no actor are recorded. |
| BP7 | Analyze trends and report problem status | 84 | 15-12 | Partly | `dop report` (severity counts, rounds, loop state) per run and across runs; the `evaluate-runs` skill | Trends across runs are a skill's output, not a journaled record. |

### SUP.10 Change Request Management (§4.8.4, pp. 85–87)

Items: 18-57 change analysis criteria, 13-16 change request, 13-51 consistency evidence. In a dopflow project the board task is the change request.

| BP | Paraphrase | Page | Items | Rating | dopflow evidence | Gap |
|---|---|---|---|---|---|---|
| BP1 | Identify and record CRs with initiator, reason and status | 85 | 13-16 | Out of reach | `run_started.task` freezes the CR text a run worked from | The record lives on the board. `TaskAsRead` lacks status, labels and initiator. |
| BP2 | Analyze CRs and assess impact and dependencies | 86 | 18-57, 13-16 | Out of reach | — | This is content. |
| BP3 | Prioritize and approve CRs before implementation | 86 | 13-16 | Partly | The scheduler admits only tasks whose canonical status (mapped from the board status by the provider's status rule) and labels pass the workflow's intake (`rules.py`, `intake`); `board_transition start` records the start | Nothing records who approved, or the task's status at pick-up. |
| BP4 | Bidirectional traceability CR ↔ affected work products (and ↔ problem) | 86 | 13-51 | **Recorded** | `Task:` and `Dopflow-Run:` trailers. `dop audit <rev>` (commit → run → task) and the report's commit (task → commit). Annex B 13-51 accepts "tool links … naming conventions" (p. 136). | Depends on the project's commit module adding the trailers. Problem ↔ CR links are on the board. |
| BP5 | Confirm implementation before closure | 86 | 13-16 | Partly | Gates passed; `review.criteria` met per criterion; `open_human_criteria`; `board_transition success` / `landed` | Confirmation by "relevant stakeholders" is a person's act, and no actor is recorded. |
| BP6 | Track CRs to closure and communicate status | 86 | 13-16 | **Recorded** | `board_transition` (status, labels, `ok`), `attempt_comment`, `run_summary_note`. Note 7 names "tool-supported workflows" (p. 86). | 13-16 asks for "person who changed a status" and a "rationale" (p. 135): no actor is recorded. |

### SUP.1 Quality Assurance (§4.8.1, pp. 79–81)

Items: 16-50 organizational structure, 18-52 escalation path, 18-07 quality criteria, 13-52 communication evidence, 13-18 quality conformance evidence, 13-19 review evidence, 14-02 corrective action.

The agent reviews in a dopflow workflow are part of development, not independent QA. They are evidence for 13-19 under PA 2.2 GP 2.2.4 and for the "semantic coherence" half of 13-51. They do not count under SUP.1. dopflow's direct value for SUP.1 is as a **data source** for an independent QA function that checks process adherence.

| BP | Paraphrase | Page | Items | Rating | dopflow evidence | Gap |
|---|---|---|---|---|---|---|
| BP1 | Ensure QA is independent and objective | 79 | 16-50 | Out of reach | At most: the journal shows that a review attempt ran on another harness, model, account or session than the implementer | Independence is organizational. |
| BP2 | Define quality criteria for work products and processes | 79 | 18-07 | Out of reach | The workflow file (hashed) and the review prompts are criteria the project wrote | — |
| BP3 | Evaluate work products against the criteria and document results | 79 | 18-07, 13-18, 13-19 | Partly | Review loops: findings per round, `loop_ended`, `review.criteria` | This is development-side review (see above). The reviewed commit is not recorded. |
| BP4 | Evaluate processes against criteria (adherence) | 80 | 13-18, 13-19 | Partly | The journal is a complete record of the activities each run performed. Annex B 13-18 asks for "what … process produce[d] the information, when, source" (p. 135), which the journal has. | dopflow ships no adherence check (e.g. "every landed commit passed gate X"). |
| BP5 | Regularly report QA performance, non-conformances and trends | 80 | 13-52 | Partly | `dop report` across runs | — |
| BP6 | Ensure resolution of non-conformances | 80 | 14-02 | Out of reach | — | Board and PIM.3. |
| BP7 | Escalate non-conformances | 80 | 18-52 | Partly | An exhausted loop hands the task to a person through a configured transition (P3); `park` | The escalation path is the project's. |

### SWE.1–SWE.3 (§4.4.1–4.4.3, pp. 45–51)

The content BPs are out of reach: requirements, architecture and detailed design live on the board and in the repository (P5). These are SWE.1.BP1–BP4 (p. 45–46), SWE.2.BP1–BP3 (pp. 47–48) and SWE.3.BP1–BP2 (pp. 49–50). dopflow does not analyze them.

| BP | Paraphrase | Page | Items | Rating | dopflow evidence | Gap |
|---|---|---|---|---|---|---|
| SWE.1.BP5 | Consistency and bidirectional traceability SW req ↔ system req / architecture | 46 | 13-51 | Out of reach | — | Links between requirements live on the board. |
| SWE.2.BP4 | Consistency and traceability SW architecture ↔ SW requirements | 48 | 13-51 | Out of reach | — | Same as SWE.1.BP5. |
| SWE.3.BP3 | Develop software units per design and coding principles | 50 | 11-05 | Partly | Provenance: which node, harness and model made each change (`node_started`); `prompt_path`; commit trailers | The unit content is out of reach. |
| SWE.3.BP4 | Consistency and traceability units ↔ detailed design ↔ architecture ↔ requirements | 50 | 13-51 | Partly | task ↔ commit (as in SUP.10.BP4) | Only if tasks carry requirement or design IDs; dopflow sees no finer link. |
| SWE.1.BP6, SWE.2.BP5, SWE.3.BP5 | Communicate agreed requirements, architecture, design and units | 46, 48, 50 | 13-52 | Partly | Board comments and transitions dopflow posts (13-52 lists "e-mails, also automatically generated ones" and "tool-supported workflows", p. 136) | "Agreed" is a person's act. |

Note on traceability (identical note in SWE.1–SWE.6): "Traceability alone, e.g., the existence of links, does not necessarily mean that the information is consistent with each other" (e.g. p. 46). The trailers give the link half of 13-51. Review rounds with `review.criteria` can support the coherence half ("performed by peers, e.g., spot checks", p. 136), if the assessor accepts an agent review as such. The unread Guidelines decide that.

### SWE.4–SWE.6 verification (§4.4.4–4.4.6, pp. 51–58)

Items: 08-60 verification measure, 08-58 verification measure selection set, 03-50 verification measure data, 15-52 verification results, 13-51, 13-52. The three processes share one BP pattern, so they share one table.

| BP | Paraphrase | Pages | Items | Rating | dopflow evidence | Gap |
|---|---|---|---|---|---|---|
| SWE.4.BP1, SWE.5.BP1/BP2, SWE.6.BP1 | Specify verification measures with pass/fail and entry/exit criteria and infrastructure | 51, 53–54, 56 | 08-60 | Out of reach | — | The test cases are the project's (decision 2: external tools stay external). |
| SWE.4.BP2, SWE.5.BP3, SWE.6.BP2 | Document selection incl. regression criteria, with coverage per release scope | 51, 54, 57 | 08-58 | Partly | The workflow file (hashed and copied per run) states which gates every change runs, which is a regression rule: every change re-runs gate X. 08-58: "criteria for re-verification in the case of changes (regression)" (p. 131). | Coverage per release scope is out of reach. |
| SWE.4.BP3, SWE.5.BP4/BP5, SWE.6.BP3 | Perform verification; record results incl. pass/fail and measure data | 51, 54, 57 | 15-52, 03-50 | Partly | Gate exec node `node_completed` / `node_failed`, `duration_ms`. The log holds the rendered command, output and `exit <code>`, which is 03-50's "logs, tool generated outputs" (p. 123). SWE.5.BP4: when the workflow's land flow rebases and re-runs gates (as this repository's does), the journal records those nodes and the merge's `base_head`. | (a) **No record of the tree that was verified**: `head` is journaled only when a node moves it, and snapshots only on demand. (b) There is one verdict per gate, with no per-measure passed / not passed / not executed (15-52, p. 138). (c) Command and exit code are only in the log, not in an event. (d) There is no "tester" field beyond harness and model. |
| SWE.4.BP4, SWE.5.BP6, SWE.6.BP4 | Traceability measures ↔ units / architecture / requirements; results ↔ measures | 52, 54, 57 | 13-51 | Not recorded | — | Results ↔ measures needs per-measure results with measure IDs. Measures ↔ requirements is out of reach. |
| SWE.4.BP5, SWE.5.BP7, SWE.6.BP5 | Summarize and communicate results | 52, 55, 57 | 13-52 | Partly | `dop report`, `run_summary_note` on the board | The summary names gate outcomes, not measures. |

### MAN.3 Project Management (§4.9.1, pp. 89–91)

The planning BPs are out of reach: BP1–BP3, BP6, BP7 and BP9 (pp. 89–90). dopflow supplies **actuals**.

| BP | Paraphrase | Page | Items | Rating | dopflow evidence | Gap |
|---|---|---|---|---|---|---|
| BP4 | Define and monitor work packages and dependencies | 89 | 14-10 | Partly | Per-task state from the journal; `dop status` lanes and waiting tasks | Work packages and dependencies are on the board. |
| BP5 | Define and monitor estimates and resources | 90 | 14-10 | Partly | Tokens, cost (measured or estimated), duration and account per node and run | No estimates to compare against. |
| BP8 | Define and monitor schedule | 90 | 08-56 | Partly | Timestamps of every event | The schedule is the project's. |
| BP10 | Review and report project progress | 90 | 15-06 | Partly | `dop report` and `dop status` (15-06 "actual expenditure", p. 137; 13-14 progress status, p. 134) | Plan-vs-actual needs the plan. |

## Capability level 2

**PA 2.1 Process performance management (§5.3.1, pp. 101–103).**

- **GP 2.1.5 (monitor and adjust performance).** dopflow's cost, time, review-round and loop measurements feed it. Bounded loops and their configured handover are a recorded "adjust" (13-14).
- **GP 2.1.3 and GP 2.1.4 (resources).** `node_started` records the harness, model and account per attempt, and `run_started` the dopflow version and commit. That is a usage record of "tools and corresponding licenses" (13-55, p. 136).
- Objectives, planning and people (GP 2.1.1, 2.1.2, 2.1.6) are out of reach.

**PA 2.2 Work product management (§5.3.2, pp. 104–105).** Items: 17-05, 18-59, 18-07, 13-19, 13-08, 16-00 repository.

- **GP 2.2.1 and GP 2.2.2 (requirements for work products and their storage).** These are the project's.
- **GP 2.2.3 (identify, store, control; versioning and baselining; revision status available).** git and the lanes control code. The journal and its `artifacts/` are themselves work products of the process. Three properties weaken them as evidence:
  - they stay on one machine;
  - they carry no integrity protection;
  - they have no defined retention.
  Milestone `m-4` (TASK-0118 to TASK-0123) addresses publication.
- **GP 2.2.4 (review and adjust work products).** The review loops map well onto 13-19 (p. 135):

  | 13-19 asks for | Recorded |
  |---|---|
  | Reviewers | harness and model per attempt |
  | Status | `loop_ended` |
  | Review criteria | the rendered prompt via `prompt_path` |
  | Time spent | `duration_ms` |
  | Non-conformances | findings |
  | **What was reviewed** | missing: no commit or tree identity |
  | **Stable criteria identity** | missing: no fingerprint of the prompt source |

## Ranked gaps

Ranked by assessment value: how many BPs and items a gap unblocks, and how often assessors ask for it.

1. **Identity of the verified and reviewed configuration.** Every attempt of a gate or review node journals the workspace HEAD it ran on, plus a marker or digest for uncommitted changes. `_heads()` already reads the workspace HEAD before and after every node when the workspace provider offers `head`; `_moved_heads()` journals it only when it changed. This binds 15-52, 03-50 and 13-19 to a configuration state, and is the classic question "which build did this test run on?". Unblocks SWE.4–6 BP3, SUP.8.BP7 and PA 2.2 GP 2.2.4. It fits all premises.
2. **Actor identity, and the CR's status and initiator at pick-up.**
   - `run_started`, `run_closed`, a park's answer and TASK-0164's acceptance journal who acted: OS user or git identity, opt-in or configurable.
   - `TaskAsRead` gains the provider's status, labels and initiator.
   - Unblocks SUP.10.BP3/BP5/BP6 (13-16 "person who changed a status", p. 135), SUP.9.BP1/BP6 (13-07 "submitter") and 13-19 "reviewers who attended".
   - The task fields need a TaskProvider protocol extension (P5, decision 6).
3. **Configuration fingerprints and the resume comparison (TASK-0164).** Per-node fingerprints of module definition and prompt source, compared at resume, with a recorded decision. Unblocks SUP.8.BP1/BP4/BP7 and 13-51. It is already planned.
4. **Per-measure verification results as a declared output.** A gate declares a schema-valid output, e.g. a list of `{measure, verdict: passed|failed|not_executed}` produced by the external tool's own report. The tool report (JUnit XML) is kept as a hashed artifact, like the workflow file. Unblocks SWE.4–6 BP3/BP4/BP5 (15-52, 13-51 results ↔ measures). dopflow must not parse test tools itself (decision 2). A declared output keeps the parsing in the project's exec command, and P3 holds.
5. **Journal retention and integrity.** Publish the journal off the machine (`m-4`). Add tamper evidence: a hash chain over events, or the published copy's commit. Define retention. Without these, every row above rests on a file one person can edit. Unblocks SUP.8.BP8 and PA 2.2 GP 2.2.3, and raises the weight of all other evidence.

Smaller items:
- `node_started` / `node_failed` of exec nodes journal the rendered command and the exit code, which today exist only in the log.
- A landed `base_head` could be offered to the WorkspaceProvider as a baseline candidate (opt-in tag, SUP.8.BP5).
- An adherence check over journals could serve SUP.1.BP4, e.g. "every landed commit passed gates X and Y in its run".

## Premise strains

- **P1 (session is opaque).** dopflow can prove that a review session ran, on what input and with what declared verdict. It cannot prove what the agent examined inside the session. The evidence stays at session level. Reading session logs to strengthen it would cross P1. Whether an assessor accepts an LLM review as review evidence (13-19) or as peer coherence evidence (13-51) is the assessor's call and is not settled by the PAM text.
- **P4 (opt-in).** Each of these changes the user's environment and must be configured:
  - creating baselines or tags in the user's repository;
  - publishing journals off the machine;
  - recording a person's identity.
- **P5 and decision 6.** Initiator, approval and board status come only through the TaskProvider. Adding them extends the versioned plugin protocol (a contract change).
- **Decision 2 (external tools stay external).** Per-test results must arrive as a declared output or artifact the project produces. dopflow must not parse pytest or JUnit itself.
- **P3.** No strain: a per-measure result output is a declared, schema-valid output, and routing stays on exit codes and declared outputs.

No gap above requires breaking a premise. Gaps 2 and 5 need the opt-in setting and the protocol change named above.
