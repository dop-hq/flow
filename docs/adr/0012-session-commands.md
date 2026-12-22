# ADR-0012: A session learns dopflow's commands from the command and an engine-written contract

| | |
|---|---|
| **Status** | Proposed |
| **Date** | 2026-12-21 |
| **Relates to** | [ADR-0001](0001-architecture.md), P1, P3, P4, P5; [ADR-0003](0003-optional-outputs.md); [ADR-0005](0005-wave-model.md) |
| **Task** | TASK-0253 |

## Context

A session calls dopflow in three ways: `"$DOP_BIN" output <key> <json>` delivers a declared output, `"$DOP_BIN" board …` writes to the board, and the output `task.park` parks the task.
A pool's split step delivers `unit.packages` the same way.
Today each workflow explains those calls by hand in each prompt, in the author's words.
The text repeats across prompts and drifts from the engine's schemas.

It fails in practice.
Real multi-day runs failed 12 of 214 calls, 10 of them on `plan.brief`: the prompt showed a plain-text here-document, and the command expects JSON.
In dopflow's own runs, 47 of 115 `dop output` calls in claude sessions failed before `--text` existed (36 of them `commit.message` as plain text), and none of 21 since; agy failed 1 of 128 before and none of 7 since.
The agents recovered each time, at the cost of a turn.

The spike `docs/spikes/session-commands.md` tried four ways to teach a session the calls, on one small node with claude and agy, and measured failed calls, tokens added to a session and the work each way needs from a runner adapter.

| Way | Failed calls (claude, agy) | Added to the first request (claude, agy) | Turns and cost |
|---|---|---|---|
| Prompt written by the author (today) | 1 of 13, 0 of 10 | +112, +74 tokens | 3.5 turns, $0.026 |
| Prompt written by the engine | 1 of 14, 0 of 11 | +196, +138 tokens | 3.0 turns, $0.025 |
| Skill | 0 of 11, 0 of 10 | +57, +91 tokens | 6.2 turns, $0.029 |
| MCP server | 0 of 14, 0 of 14 | +41, +224 tokens | 5.7 turns, $0.028 |
| The command itself (prompt names no call) | 0 of 8, 0 of 12 | 0, 0 tokens | 6.8 turns, $0.046 |
| Nothing but the key names | 4 of 17, 4 of 18 | 0, 0 tokens | 7.8 turns, $0.052 |

The legacy-style prompt (plain text into `plan.brief`) failed its first call in 4 of 4 sessions, two per harness, and in 0 of 4 against a command that takes plain text for a string output.

## Decision

1. **The command itself is the safety net, and ships first.**
   - `dop output` takes a value that is not JSON as plain text, and delivers it as a JSON string, when the output is a string or has no type.
     A value that starts and ends with a double quote and is not valid JSON is refused instead, since delivering it would keep the quotes in the text.
   - Every refusal of `dop output` ends with a correct call for that key, built from its schema in `declared.json`, in the stdin form (`- <<'EOF'`).
     - `dop output --help` inside a session (`DOP_OUTPUT_DIR` set) lists the node's keys from `declared.json`: required or optional, schema and the correct call.
     Outside a session it prints the usual help.
   - A prompt written before this change keeps working.
2. **The engine writes the output contract, and the workflow places it.**
   - The template value `{{dop.outputs}}` renders, for each output the node declares, whether it is required or optional, its type, an example and the correct call: the `--text` stdin form for a string, the stdin JSON form for any other value.
     Inline JSON in single quotes broke on shell quoting in the spike, so the text shows the stdin form.
   - It renders `task.park` only when the node declares it, with the `{reason, kind}` shape and what a park does, and the board lines the task provider supports.
   - A prompt that does not name `{{dop.outputs}}` stays as written.
     ADR-0003 rejected text added to a prompt behind the workflow author's back, and the same reasoning holds here.
   - The text comes from the schemas `declared.json` carries (`output_schema`), the ones that validate the value, so it cannot drift from them.
   - An output entry may declare `type: string` (default: any JSON value, as today).
     `declared.json` carries it, so the contract and `dop output` agree on what a text output is.
3. **Outputs, board writes and parking.**
   - Outputs: `dop output` with the behaviour of 1, taught by the text of 2.
   - Board writes: `dop board` stays as it is.
     Its calls come from the text of 2, according to what the task provider can do, and `dop board --help` lists them with one example each.
   - Parking: `task.park` stays a declared output ([ADR-0001](0001-architecture.md) P3).
     No separate `dop park` command exists, because a second route to the same declared output would split what a park is.
     The spike's four failed park calls were three guessed shapes in the bare prompt and one inline-JSON quoting break; the listed example and the stdin form remove both.
4. **The unit split.**
   - `unit.packages` is a declared output with a typed shape (`UnitPlan`), so 1 and 2 teach it like any other: the text shows the `UnitPlan` shape, an example, and the rules `check_plan` enforces, all rendered from the same model.
   - `examples/prompts/unit-split.md` keeps its guidance on which tasks to join, which is the workflow's choice, and takes the shape and the call from `{{dop.outputs}}` instead of spelling out the JSON.
   - `dop output unit.packages` runs the engine's `check_plan` against the unit's tasks, which the engine writes into `declared.json` of the split module, so a plan that names an unknown task, a task twice or a dependency out of order is refused inside the session.
     The engine checks the plan again when the unit run starts and stays the judge.
5. **dopflow ships no skill and no MCP server for session commands.**
   - Neither was better than a prompt that shows the call beyond noise (two sessions per cell; the one `hand` failure is a quoting class that Decision 1 removes), both added two to three turns per session on claude, and on agy both need a change to the user's environment (see the premise check).
   - A workflow may still give its sessions skills or MCP servers through the runner's own means and the declared session input of TASK-0136; the contract of 1 and 2 does not depend on them.
   - Session-scoped MCP stays an idea with a trigger: agy taking a configuration by flag or variable, outside the worktree, or a failure class that 1 and 2 leave open.

### Premise check

- **P1 (a session is opaque).** The command and the text act at the boundary: the text is the prompt, a declared input of the session, and the command is what the session calls to hand outputs out.
  A skill or an MCP server would change the session's tools and context, which is how the agent works (question 1 of the test).
  They could enter only as a declared session input that the adapter maps onto the runner's own means, as TASK-0136 does for a skill list, and `dop plan` would have to show a runner that cannot apply it.
  The chosen ways need none of that.
- **P4 (opt-in).** The command is dopflow's own CLI and the text is the workflow's prompt, so neither changes the user's environment.
  A skill and an MCP server do on agy: each is a file in the worktree (`.agents/skills/`, `.agents/mcp_config.json`) that `scripts/commit.sh` would commit with the lane's work unless the provider excludes it, or an entry in the user's `~/.gemini/config`.
  `--settings` rejects `mcpServers`, `GEMINI_CONFIG_DIR` is not read, and a workspace `.mcp.json` is ignored.
  The spike ran the MCP server on agy under a private `HOME`; that moves everything the session finds under `HOME`, so it is not a default.
  On claude both can be session-only (`--plugin-dir`, `--mcp-config`), so only agy blocks them as a default.
- **P5 (each adapter knows only its own domain).** The contract is generic: keys, schemas and the call forms are the core's, and the board lines follow the capabilities the `TaskProvider` declares, without naming a board.
  How a runner loads a skill or an MCP server is the runner adapter's business, and no adapter changes in this decision.
  An MCP server would add a second implementation of the output contract beside `dop output`, with each tool's schema a copy of the one in `declared.json`.
- **P3 (objective signals).** Unchanged: the engine reads the output files and validates them with the same `validate_value`, whatever taught the session the call.
  Taking plain text for a string output changes how a value reaches the file, not what the engine accepts.
- **P2 and P6** are not touched: no step order, routing, journal or handover changes.

Placement by the test for a new feature: the generated text and the command's behaviour hold for every workflow and adapter, so the mechanism is **core**; whether a prompt carries the text is the **workflow's** choice, with no default injection; a session-scoped skill or MCP server would be a runner adapter capability, and a user's environment is **policy**.

## Considered options

- **Prompt written by the author (today).**
  Kept as a legal choice, and it keeps working.
  Rejected as the way dopflow recommends: it repeats, and a schema change makes it wrong without any check noticing.
- **Prompt written by the engine, implicit on every node.**
  Rejected: ADR-0003 refused a fixed text added to every prompt.
  The workflow places the text where it wants it.
- **Skill shipped with dopflow.**
  Rejected for now.
  It loaded in every session of the trial and failed no call, but it added 1.8 discovery calls and 2.7 turns on claude, and a static skill cannot name this node's keys, so it carries the typed shapes by hand, which is the drift this decision removes.
  Claude can load it session-only with `--plugin-dir`; agy cannot.
- **MCP server for the session.**
  Rejected for now.
  Typed tools failed no call, and claude loads their definitions behind one `ToolSearch` turn (+41 tokens), but the prompt-based ways failed no more, claude needs `--mcp-config` and an allow rule, and agy has no configuration that is session-scoped and outside the worktree.
  It is not TASK-0114, which serves runs to an operator's session.
- **A `dop park` command with plain arguments.**
  Rejected: see Decision 3.
- **The command only, with prompts naming no call.**
  Rejected as the whole answer: with a bare prompt a session discovers the calls through `--help` (3.3 calls on claude, 2.7 on agy, $0.046 against $0.026), which the text avoids.
  The command is the net under every prompt, not the manual.
- **Native structured output of the runner** (TASK-0015).
  Not compared here; it replaces the delivery of outputs, not the teaching of the board and park calls.

## Consequences

- No code changes with this ADR; the follow-up tasks carry them.
  Each one updates the page of `docs/reference/` that describes the behaviour it changes, and `CHANGELOG.md` where a behaviour changes.
- TASK-0308 ships Decision 1: plain text for a string output, a correct call in every refusal, `dop output --help` that lists the node's keys.
  It goes first: it changes no prompt and no adapter, and removes the failure class seen in practice.
- TASK-0309 ships Decision 2 and the `unit-split.md` part of Decision 4: `{{dop.outputs}}`, `type: string` on an output entry, and this repo's prompts on the placeholder.
- TASK-0310 ships the plan check of Decision 4 inside the session.
- TASK-0311 records session-scoped MCP as an idea with its trigger.
- A prompt that today says "a JSON string" for a text output stays correct, since a JSON string is still accepted.
- Amends ADR-0005 in no point: the split step's contract and its refusals stay as they are, and only where the plan is checked widens.
