# Agent board writes

A dopflow workflow keeps agents independent of the board provider (P5 in [ADR-0001](../adr/0001-architecture.md)).
An agent never calls a board-specific CLI such as `backlog` or reads provider settings such as `BACKLOG_CWD`.
Instead, dopflow provides two ADR-0001-conformant patterns for agent-initiated board writes:

- **Pattern A (declarative output + `file-tasks` step):** the agent delivers a required list of task drafts through `dop output`, and a deterministic `type: file-tasks` step writes them to the `TaskProvider` after the session (and any review gate) succeeds.
- **Pattern B (live engine-mediated channel, `dop board`):** the agent calls `"$DOP_BIN" board …` over a local engine broker for live, journaled writes during a session ([ADR-0001](../adr/0001-architecture.md) P5).

Pattern A is the default for creating follow-up or fix tasks after a session and its gates pass.
Pattern B covers live mid-session board writes (`create`, `comment`, `note`, `label`) when the session needs immediate updates or provider-assigned task IDs.

```mermaid
flowchart TB
    subgraph A["Pattern A: declarative output + file-tasks"]
        AG1["agent session"] -->|"dop output followup.tasks"| OUT["validated TaskSpec list"]
        OUT --> REV["review / gate"]
        REV -->|"ok"| FT{{"type: file-tasks"}}
        FT -->|"create_task (journaled)"| TP1[("TaskProvider")]
    end
    subgraph B["Pattern B: live dop board channel"]
        AG2["agent session"] <-->|"dop board via $DOP_SOCKET"| BRK["engine broker"]
        BRK -->|"serialised, journaled"| TP2[("TaskProvider")]
    end
```

## Pattern A: declarative output + `file-tasks`

In Pattern A, the agent produces data and the engine performs the board write.
The producing module declares a required output (for example `followup.tasks`), and a later `type: file-tasks` step turns those drafts into board tasks ([Filing tasks](../reference/workflow.md#filing-tasks)).

### Why it holds ADR-0001

- **P1 (opaque session):** the session sees no board adapter and invokes no board CLI; drafts cross the boundary only as a declared output.
- **P2 (deterministic, auditable, cross-session):** the engine writes to the board in a deterministic step, journals one `task_created` event per task, and skips already-created drafts on resume.
- **P3 (objective signals):** `followup.tasks` is a required output with the `task-drafts` schema, so a missing or malformed list fails the node; only an explicit `[]` means no tasks to file.
- **P4 (opt-in):** every board write is visible in `workflow.yaml` and in `dop diagram`.
- **P5 (adapter isolation):** the agent emits generic `TaskSpec` drafts ([Creating tasks](../reference/tasks.md#creating-tasks)), and the configured `TaskProvider` maps them to `yaml`, `backlog-md` or any other board.

### Worked workflow snippet

This workflow lets `implement` propose follow-up tasks while staying inside its own scope, gates the work with `review`, and files the drafts only after the review passes:

```yaml
version: 1
name: followup-example
entry: build

tasks:
  provider: backlog-md

modules:
  implement:
    type: agent
    access: worktree-write
    prompt: prompts/implement.md
    outputs: [followup.tasks]

  review:
    type: agent
    access: read-only
    session: fresh
    prompt: prompts/review.md
    outputs: [review.findings]

  report-followups:
    type: exec
    access: read-only
    cmd: "echo {{followup.created}}"

flows:
  build:
    - use: implement
    - use: review
      on_findings: { goto: implement, session: resume, max: 2 }
    - id: file-followups
      type: file-tasks
      from: followup.tasks
      into: followup.created
      labels: ["followup", "from:{{task.id}}"]
    - use: report-followups
      when: "followup.created"
```

Key properties of this wiring:

- `followup.tasks` is declared as a required output on `implement` (never `{name: followup.tasks, optional: true}`), because `file-tasks` refuses an optional `from`.
- `dop validate` assigns `followup.tasks` the `TaskSpec` list schema (`"shape": "task-drafts"` in `declared.json`), so `"$DOP_BIN" output followup.tasks …` rejects invalid drafts immediately inside the session.
- `file-followups` runs only after `review` passes, so rejected or failed attempts leave the board untouched.
- If `implement` runs again on `on_findings`, the latest attempt's `followup.tasks` wins.
- An empty list `[]` creates nothing and sets `followup.created` to `[]`, so `report-followups` is skipped by `when: "followup.created"`.
- In a wave workflow, a downstream `type: pool` step can fan out over `items: "followup.created"` as `examples/build.yaml` does for `fix.created` ([Pool items](../reference/workflow.md#pool-items)).

### Prompt instructions for Pattern A

Include a section like this in `prompts/implement.md` so the agent stays provider-agnostic and delivers schema-valid drafts:

````markdown
## Follow-up tasks

Do not call board CLI tools directly.
If you discover out-of-scope work that deserves a separate task, deliver a JSON array of task drafts to `followup.tasks`; deliver `[]` when there are none.

Each draft is an object with these fields (`title` is required; unknown fields fail validation):

- `title`: short, imperative task title (required, non-blank)
- `description`: context and scope (default `""`)
- `criteria`: list of verifiable acceptance-criterion strings (default `[]`)
- `status`: `"todo"` (needs human review first, default) or `"ready"` (ready for intake)
- `labels`: list of extra labels (default `[]`; the workflow adds its own labels)
- `dependencies`: list of existing task IDs or 0-based indexes of earlier drafts in this array (default `[]`)
- `parent_id`: parent task ID, or omit (default `null`)
- `kind`: task kind (default `"task"`)
- `tier`: routing tier, or omit (default `null`)

Deliver the output with `dop output` (validated immediately):

```bash
"$DOP_BIN" output followup.tasks - <<'JSON'
[
  {
    "title": "Add rate limiting to webhook endpoint",
    "description": "Found while implementing TASK-0100: endpoint accepts unbounded requests.",
    "criteria": ["Requests above the configured threshold return HTTP 429"],
    "status": "todo",
    "labels": ["security"]
  }
]
JSON
```

When there are no follow-up tasks, deliver an empty list:

```bash
"$DOP_BIN" output followup.tasks '[]'
```
````

If an agent skips `dop output`, dopflow falls back to the last fenced `json` block in the session text only when no output files exist in `$DOP_OUTPUT_DIR` ([Outputs](../reference/workflow.md#outputs)).
Preferring `dop output` gives immediate schema feedback while the session can still correct a typo.

## Pattern B: live engine-mediated channel (`dop board`)

Pattern B implements [ADR-0001](../adr/0001-architecture.md) P5 (`dop board`, [Agent board channel](../reference/tasks.md#agent-board-channel)).
The engine runs a local broker on a private Unix domain socket exposed to each agent session as `$DOP_SOCKET`.
The session looks up what the board already holds before it creates a task or asks a question:

```bash
"$DOP_BIN" board search auth schema   # ID, status, labels and title of the matching tasks
"$DOP_BIN" board show TASK-42         # labels, description, criteria, rulings and signed notes of one
```

Both are reads: they journal nothing and work from a `read-only` node ([Agent board channel](../reference/tasks.md#agent-board-channel)).

During the session, the agent calls `"$DOP_BIN" board …` (`create`, `comment`, `note`, `label`) instead of a provider-specific CLI:

```bash
"$DOP_BIN" board comment "Blocked on schema migration in service-auth"
"$DOP_BIN" board note "Recorded benchmark baseline before refactor"
"$DOP_BIN" board label --add blocked
id=$("$DOP_BIN" board create --title "Migrate auth schema" --status todo)
```

The engine validates each request, serialises writes from parallel lanes, applies it live through the `TaskProvider`, records a `board_write` event in the run journal so a resumed session does not repeat it, and returns the provider's result (such as the real created task ID) to the session.
Outside a running engine, `dop board` fails with a clear error.

### Why it holds ADR-0001

- **P5 (adapter isolation):** the agent speaks only to `dop board`, never to `backlog` or another board API, and runner adapters carry no board code.
- **P2 (auditable and cross-session):** the engine mediates, serialises, and journals every write across parallel lanes and resumes.
- **P1 (opaque session):** the engine still does not inspect tool calls or agent context; it exposes a narrow CLI channel alongside `dop output`.

## Choosing Pattern A vs Pattern B

| Concern | Pattern A (`file-tasks`) | Pattern B (`dop board`) |
|---|---|---|
| Board operations | Create new tasks from `TaskSpec` drafts | Search, show, create, comment, note, and label |
| When the board mutates | After the session and any review gate pass | Live during the session |
| Failed or rejected attempt | Leaves the board untouched | Earlier writes already landed on the board |
| Visibility in `workflow.yaml` / `dop diagram` | Explicit `file-tasks` step (P4) | Implicit inside the agent session |
| Agent sees created task IDs in-session | No (downstream steps read `into`) | Yes, returned immediately by `dop board create` |
| Resume safety | Journaled per draft (`task_created`) | Journaled per broker request (`board_write`) |

Choose **Pattern A** when:

- a session discovers follow-up or fix tasks that should be filed only after the session (and optionally a review or test gate) succeeds;
- a wave triages review findings into fix tasks and feeds `into` directly to a `pool` step (`items: fix.created`);
- you want every board write to be statically visible in `workflow.yaml` and `dop diagram`.

Choose **Pattern B** when:

- a single session needs to update existing board tasks (comments, notes, labels) interactively;
- the agent needs the real provider-assigned task ID mid-session to reference it in code, commits, or subsequent tool calls.

Avoid calling board-specific CLIs directly from a session in either case: doing so bypasses the journal (P2), hides writes from `workflow.yaml` (P4), and couples prompts and runners to one provider (P5).
