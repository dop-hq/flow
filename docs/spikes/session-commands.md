# Spike: How agent sessions learn dopflow's commands (TASK-0253)

- **Status:** Spike (measurements and recommendation; no dopflow code changed)
- **Date:** 2026-12-21
- **Premises checked:** [ADR-0001](../adr/0001-architecture.md) P1, P3, P4, P5 and the four-question test, [ADR-0003](../adr/0003-optional-outputs.md)
- **Decision:** [ADR-0012](../adr/0012-session-commands.md)
- **Related:** TASK-0007 (the board channel and the `dop:outputs` proposal), TASK-0252 (the unit split), TASK-0114 (MCP for operators, a different thing), TASK-0136 (skills per model), TASK-0015 (native structured output)

## Question

A node's session has to call `"$DOP_BIN" output <key> <json>`, `"$DOP_BIN" board …` and, for a park or a unit split, deliver `task.park` or `unit.packages`.
Where should an agent learn those calls: in the prompt (written by the workflow author or by the engine), in a skill, behind an MCP server, or in the command itself?
The measure is failed calls, tokens added to a session, the adapter work each way needs on `claude` and `agy`, and the fit with P1, P4 and P5.

## Baseline: dopflow's own runs

A scan of every session log in `.dopflow/runs` (646 claude and 227 agy sessions) looked for `dop output` and `dop board` calls and counted the ones that failed with a dop message (`is not JSON`, `invalid output`, `undeclared output`, `Usage: dop`).
A call counts as failed when its Bash step exited non-zero and printed one of those messages.
`--text` landed on 2026-12-16 18:35 UTC (`f37e1ed`); the table splits the runs at that time.

| Harness | Calls before `--text` | Failed before | Calls after | Failed after |
|---|---|---|---|---|
| claude | 115 | 47 | 21 | 0 |
| agy | 128 | 1 | 7 | 0 |

- 36 of the 47 claude failures were `commit.message` delivered as a plain-text here-document (`not JSON`), 5 an undeclared key, 2 a `DOP_OUTPUT_DIR is not set`, and 4 a wrong usage or a not-JSON summary.
- The single agy failure was an apostrophe in an inline JSON string that broke the shell quoting.
- The 12 of 214 failed calls observed in an external project's runs (10 on `plan.brief`) are the same class: text where the command expects JSON.
  Those runs are not in this repository and are not re-counted here.
- `--text` and the hint in the refusal (`for plain text, add --text`) already removed this class from dopflow's own prompts: 0 failures in 28 calls since (21 on claude, 7 on agy).

## Trial

### Node and options

The trial runs one small node on each harness with the flags the adapter uses (`claude_args`, `agy_args`), outside the engine, in a scratch directory:

- a scratch workdir with four small files, `DOP_OUTPUT_DIR` with a real `declared.json` (`write_declared`), and a real `BoardBroker` over a fake task provider behind `DOP_SOCKET`, so `dop output` and `dop board` are the real commands;
- claude: `claude-sonnet-5-5`; agy: `gemini-4-neon-medium`; no effort set; the dop under test is this worktree's.
- three scenarios, each a node that needs different calls:
  - `plan`: deliver `plan.brief` (multi-line text with double quotes, an apostrophe and a Windows path), deliver `plan.findings` (typed list), post a board comment;
  - `park`: a task that cannot be planned without a person's answer; `plan.brief` may be delivered, `task.park` must be, and a board note is left;
  - `split`: deliver `unit.packages` for a unit of three tasks, one of which a person must first answer something about.
- two sessions per cell (`n=2`), so each option has six sessions per harness.

The options, each with the same task text and a different way to learn the calls:

| Arm | What the session gets |
|---|---|
| `none` | The prompt names the declared outputs and says dopflow's command is `$DOP_BIN`. Nothing else: the agent finds the calls itself. |
| `hand` | Today: the author explains each call in the prompt, in `prompts/review.md` style. |
| `fragment` | A prompt fragment, the engine's contract generated from `declared.json` (key, required or optional, schema example, call, park and board lines), in the prompt. |
| `skill` | A `dop-session` skill with the calls; the prompt names only the outputs. claude: `.claude/skills/` in the workdir (`--setting-sources project` loads it); agy: `.agents/skills/` in the workdir. |
| `mcp` | A stdio MCP server built from `declared.json`: one typed tool per declared output (an object schema becomes the tool's arguments), `board_comment` and `board_note`. The prompt names only the outputs. |
| `command` | The prompt as `none`, with a prototype `dop` that takes plain text for a string output, ends a refusal with a correct call, and lists this node's keys, schemas and calls in `dop output --help`. |
| `legacy` | A legacy prompt: `plan.brief` delivered with a plain-text here-document and no `--text`. `plan` and `park` only. |
| `legacy-command` | `legacy` against the same prototype `dop`. |

### What was measured

- **Failed calls**: `dop output` and `dop board` calls the session made, and how many of them printed a dop refusal.
  A chained Bash step counts each `dop` call in it.
- **First request**: the input tokens of the session's first model request (input, cache write and cache read).
  The difference to `none` in the same scenario is what the option adds to every session before the agent has done anything; it covers the prompt text, the skill listing and the tool definitions.
- **Fresh tokens**: input, cache-write and output tokens over the whole session; cache reads are left out, as they grow with every turn.
- **Extra turns**: calls that only discover the commands: `--help`, reading `declared.json`, loading the skill, `ToolSearch` for MCP tools.
- agy reports one turn per run, so only its token counts compare; it reports no cost.

### Results, scenarios `plan`, `park` and `split`

| arm | sessions ok | failed / calls | sessions with a failed call | discovery calls per session | turns | first request vs `none` | fresh tokens | cost, $ |
|---|---|---|---|---|---|---|---|---|
| claude `none` | 6/6 | 4/17 | 4 | 3.8 | 7.8 | 0 | 7,581 | 0.052 |
| claude `hand` | 6/6 | 1/13 | 1 | 0.0 | 3.5 | +112 | 3,858 | 0.026 |
| claude `fragment` | 6/6 | 1/14 | 1 | 0.0 | 3.0 | +196 | 3,840 | 0.025 |
| claude `skill` | 6/6 | 0/11 | 0 | 1.8 | 6.2 | +57 | 4,284 | 0.029 |
| claude `mcp` | 6/6 | 0/14 | 0 | 1.0 | 5.7 | +41 | 4,285 | 0.028 |
| claude `command` | 6/6 | 0/8 | 0 | 3.3 | 6.8 | 0 | 6,906 | 0.046 |
| agy `none` | 6/6 | 4/18 | 4 | 3.2 | n/a | 0 | 31,922 | n/a |
| agy `hand` | 6/6 | 0/10 | 0 | 0.0 | n/a | +74 | 21,998 | n/a |
| agy `fragment` | 6/6 | 0/11 | 0 | 0.0 | n/a | +138 | 21,506 | n/a |
| agy `skill` | 6/6 | 0/10 | 0 | 1.0 | n/a | +91 | 23,827 | n/a |
| agy `mcp` | 6/6 | 0/14 | 0 | 0.0 | n/a | +224 | 23,125 | n/a |
| agy `command` | 6/6 | 0/12 | 0 | 2.7 | n/a | -2 | 25,017 | n/a |

"Sessions ok" means every required output validated and the required board write happened.
The skill was loaded in every claude `skill` session and read in every agy one; claude `mcp` needed one `ToolSearch` turn in every session to load the tool definitions.

The legacy prompt, on the two scenarios that deliver `plan.brief` or park (4 sessions per arm and harness):

| arm | failed / calls | sessions with a failed call | fresh tokens (claude) | cost (claude), $ |
|---|---|---|---|---|
| claude `hand` | 1/11 | 1 | 5,394 | 0.033 |
| claude `legacy` | 2/12 | 2 | 9,515 | 0.051 |
| claude `legacy-command` | 0/10 | 0 | 9,110 | 0.047 |
| agy `hand` | 0/8 | 0 | 21,774 | n/a |
| agy `legacy` | 2/9 | 2 | 21,849 | n/a |
| agy `legacy-command` | 0/8 | 0 | 19,836 | n/a |

Every session of the `plan` scenario that delivered a `plan.brief` through the plain-text here-document failed its first call (4 of 4, two per harness), and every one of them recovered in the next call with `--text`, which the refusal named.
The `park` sessions parked without a brief.
Against the prototype command the same prompts failed 0 of 4.

### The failed calls, by class

| Class | Where | Count |
|---|---|---|
| Typed value guessed in the wrong shape (`plan.findings` without its fields, `task.park` as a string, `unit.packages` as a list) | `none`, every failed call | 4 on claude, 4 on agy |
| Plain text where JSON is expected | `legacy` on both harnesses | 4 |
| A JSON string with a raw newline inside the quotes (`Invalid control character`) | claude `hand` | 1 |
| Inline JSON in single quotes broke on the shell (`syntax error near unexpected token`) | claude `fragment` | 1 |

Notes on the classes:

- The typed shapes fail only when the prompt does not show them.
  Every `none` session that failed one recovered from the refusal in the same session; the refusal prints the full schema (985 characters for `plan.findings`, 1,510 for `unit.packages`), and each session had read `--help` before its first call.
- With the shape shown (`hand`, `fragment`, `skill`, `mcp`, `command`) no typed value failed on either harness.
- The remaining failures sit on text: a JSON string that must hold a newline, or an inline value that must survive the shell.
  Both go away when a string output takes plain text (`--text` or the prototype's wrap) and a typed value comes through stdin (`- <<'EOF'`).
  The generated fragment of this trial showed the inline form for typed values; its one failure is that form, which is why ADR-0012 asks the engine's text to show the stdin form.

## Findings per option

### Prompt, written by the engine (`fragment`)

- Reaches every harness: the text is the one channel both adapters already use.
- Costs tokens in every session: +196 tokens on a claude first request and +138 on agy for a node with two outputs and the board lines, against +112 and +74 for the author's own text.
  The two are of the same size, so the engine's text replaces the hand-written text and adds no tokens of its own.
- Failure rate equals `hand`: the shape is shown, so it is right; the one failure was the inline JSON form.
- It removes the drift: the text comes from the schemas `declared.json` carries (`output_schema`), and the same schemas validate the value.
- It needs the engine to know what an output is.
  `declared.json` holds `{}` for every key without a typed shape, `plan.brief` included, so the engine cannot yet say "a string, deliver it with `--text`".
  Only `commit.message` has a string schema.
  A fragment for such a key needs the module to declare the type.
- Adapter work: none.
  The placeholder is core, the same as the other template values.

### Skill (`skill`)

- Costs little before use: +57 tokens on a claude first request (the skill list), +91 on agy.
- The agent has to load it: +1 to 2 discovery calls per session (the `Skill` tool or a file read), and 6.2 turns against 3.5 for `hand` on claude, $0.029 against $0.026.
  It loaded the skill in all 12 sessions here, with a prompt that named the declared outputs; a prompt that does not might not trigger it.
- Failure rate 0 of 21 calls; no better than a prompt that shows the shape.
- A static skill cannot name this node's keys; it points at `declared.json` and carries the typed shapes by hand, which is the drift the task wants to remove.
- Where it lives:
  - claude: `.claude/skills/<name>` in the workdir loads, but writes into the worktree, and `scripts/commit.sh` commits everything but the board.
    `--plugin-dir <path>` loads a plugin with the same skill for this session only, from outside the worktree: two sessions (`plan`, `split`) loaded it and delivered with no failed call.
  - agy: `<workspace>/.agents/skills/<name>/SKILL.md` in the worktree, or `~/.gemini/config/skills` for the user.
    There is no session-only flag.
- It changes the session's environment, so it is a declared session input (P1) that the adapter maps and `dop plan` shows (P4); TASK-0136 builds exactly that for a skill list.

### MCP server for the session (`mcp`)

- Typed tools refuse a wrong shape before the call: 0 failed calls in 28 across both harnesses.
  The prompt needs only the key names, because the tool list is the contract.
- The tool definitions cost little on claude: +41 tokens on the first request, because claude defers MCP tools and the agent loads them with one `ToolSearch` turn per session (turns 5.7 against 3.5 for `hand`).
  agy lists no MCP tool in its own tool list (`call_mcp_tool` is the one tool); +224 tokens on the first request.
- Adapter work:
  - claude: the adapter already passes `--strict-mcp-config`, so it must add `--mcp-config <file>` and an allow rule `mcp__dop` to the settings it writes (`--permission-mode dontAsk` denies a tool no rule allows).
  - agy: `--settings` rejects `mcpServers` (`unknown setting`), and `GEMINI_CONFIG_DIR` does not move agy's config (`agy mcp list` ignores it).
    A workspace `.agents/mcp_config.json` loads (one session made all its calls through `call_mcp_tool`); a workspace `.mcp.json` does not (the session fell back to the CLI), and `agy mcp list` shows no workspace server either way.
    So a session-scoped server is a file in the lane's worktree, which `scripts/commit.sh` would commit with the lane's work unless the provider excludes it, or an entry in `~/.gemini/config/mcp_config.json` or an installed plugin, which change the user's environment (P4).
    A private `HOME` with its own `.gemini/config/mcp_config.json` and a link to `antigravity-cli` also worked in the trial; it changes where the session finds everything under `HOME`.
- dopflow would ship and maintain an MCP server (a second implementation of the output contract, beside `dop output`), and each tool's schema is a copy of the one in `declared.json`.
- It is not TASK-0114.

### The command itself (`command`, `legacy-command`)

- The prototype is a wrapper around `dop` for three behaviours: a string output (`{}` or `type: string`) that is not JSON is delivered as the text; a refusal ends with `correct call: …` for that key; `dop output --help` lists this node's keys with required or optional, schema and call.
- `legacy` against it: 0 failed in 4 sessions, against 4 of 4 without it.
  Every prompt written before the change keeps working: no workflow changes.
- `command` alone (the prompt names no call): 0 failed in 20 calls, but 3.3 discovery calls per session on claude and 2.7 on agy, 6.8 turns and $0.046 on claude, because the agent reads `--help` first.
  The command is the net, not the manual: with a prompt that shows the call, nothing is discovered, and `--help` is never read.
- It adds no tokens to a session that does not need it, changes no environment, and needs no adapter.
- One edge: a string that starts and ends with a double quote but is not valid JSON (a raw newline inside the quotes, as one `hand` session sent) is almost certainly a mis-quoted JSON string.
  Wrapping it would keep the quotes in the text, so the command refuses it and shows the `--text` call.

## What each way needs from a runner adapter

| | claude | agy |
|---|---|---|
| Prompt fragment | nothing | nothing |
| Skill | `--plugin-dir` (session only, outside the worktree), or a skill directory in the worktree | a skill directory in the worktree, or the user's `~/.gemini/config/skills` |
| MCP server | `--mcp-config` and an allow rule for `mcp__dop` in the generated settings | no flag or variable: a `.agents/mcp_config.json` in the worktree, the user's `mcp_config.json`, a plugin, or a private `HOME` |
| The command | nothing | nothing |

## The unit split of TASK-0252

`unit.packages` is a declared output with a typed shape (`UnitPlan`), delivered like any other, so the way that carries `plan.findings` carries it.
In the `none` arm the split sessions found the shape through `--help` and a refusal in two to four discovery calls; one claude session sent a list instead of the object and corrected it from the refusal.
With the shape shown, no split session failed on either harness.

Two things are specific to the split:

- `examples/prompts/unit-split.md` spells out the JSON by hand, so it can drift from `UnitPlan`; the engine's fragment renders the shape and the rules `check_plan` enforces from the same model.
- `dop output unit.packages` checks only the shape (`parse_plan`).
  A plan that names an unknown task, names one twice or breaks a dependency order is refused by `check_plan` when the unit run starts, after the session has ended.
  The session could correct it if `dop output` ran the same check, which needs the unit's tasks in `declared.json`.

## Limits of this measurement

- Two sessions per cell, one model per harness, one small node that reads two files: the failure counts are an indication, not a rate.
  The baseline from dopflow's own runs (271 `dop output` calls) is the larger sample.
- The trial runs outside the engine, with the flags of the adapters; it does not exercise resume, quota waits or the sandbox.
- The fragment, the skill, the MCP server and the command wrapper are prototypes kept in the run's scratch directory, not in the repository.
- `none` shows how fast an agent finds the calls itself; none of the real prompts is that bare.
- agy reports one turn per run and no cost, so only its token counts compare.

## Recommendation

1. Make the command itself right first: plain text for a string output, a correct call in every refusal, `--help` that lists the node's keys.
   It removes the one failure class seen in practice, costs no tokens, and needs no change to a prompt or an adapter.
2. Have the engine write the contract into the prompt where the workflow places `{{dop.outputs}}`, from the declared outputs and their schemas, with the stdin forms.
   It replaces the hand-written text at the same token cost and ends the drift, `task.park` and `unit.packages` included.
3. Ship no skill of dopflow's own and no MCP server now.
   Both match the prompt on failures, add turns, and on agy need a file in the lane or a change to the user's configuration; revisit MCP when agy takes a session-scoped configuration outside the worktree.
4. Let `dop output unit.packages` run the engine's plan check in the session.

Follow-up tasks: TASK-0308 (the command), TASK-0309 (the generated contract), TASK-0310 (the plan check in the session), TASK-0311 (session-scoped MCP, an idea with its trigger).
