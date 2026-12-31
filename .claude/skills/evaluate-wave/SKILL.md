---
name: evaluate-wave
description: Evaluate dopflow runs against a baseline, read-only. The evaluation covers measured cost, time, review loops, operator interventions and lane bounds, and ends with scored findings and ranked improvement proposals. Use it for a retrospective of a wave of `dop run`s, for an evaluation of a single run, or for a benchmark that compares two workflow variants on the same tasks. Also use it when someone asks how dopflow performed, what a wave cost, or whether a workflow change made runs better.
---

# Evaluate dopflow runs

An evaluation compares one set of runs with a **baseline**. The baseline is either an earlier evaluation in the evaluations directory (see step 1) or the other variant in a benchmark.

It has two halves:
- **Measuring** is deterministic: the collector script does it.
- **Judging** is reading: transcripts, rendered prompts, review outputs, diffs and notes. Only reading tells why a run went the way it did, and the why is what turns a number into a proposal.

Every number you report carries one of two tags:
- **measured (m):** from the journal, the session logs, `dop report`, git, or a board file.
- **claimed (c):** from a board note, a commit message, or what an operator said.

A score that rests on a claim says so. Where no data exists, write **not measurable**, and name what would make it measurable.

**Stay read-only.** Start no runs, make no commits, edit no board file. The only exceptions are the record files in step 6, and only when the user asks for them. Board commands need `BACKLOG_CWD=<board path> backlog …` (see AGENTS.md).

Read `CLAUDE.md` and `docs/adr/0001-architecture.md` first. Proposals are scored against the premises P1–P6.

## Steps

1. **Fix the scope and the baseline.**
   - **Scope:** a run range (`--after <last run of the previous set>`, plus `--until` if needed), or explicit run ids. A bound is a run whose journal is under the runs directory the collector reads; it refuses any other with exit code 2.
   - **Places:** run `dop paths --json` and read `evaluations` (reports and raw data), `feedback` (human verdicts), `expectations` and `runs` from it. They are set by `paths` in the policy; do not assume `docs/evaluations`.
   - **Baseline:** the newest matching `*.md` in the evaluations directory. Its `.json` holds the measured numbers.
   - For a **benchmark** of workflow variants, read [`references/benchmark.md`](references/benchmark.md) now.
   - For a **question about a single run**, answer the question asked: what happened, what it cost, and why. Do the measuring and step 4 for that run. Compare it with a baseline, or score findings and make proposals, only if the user asks.
   - Done when you can list every run id in scope and name the baseline file.

2. **Collect the measured data.**
   - Run `uv run python .claude/skills/evaluate-wave/scripts/collect.py --after <run-id> --out <file>.json` from the repo root.
   - It wraps `dop report --json` for each run and adds what the report lacks:
     - the run's own commit, found by its `Dopflow` trailer (task and run id), by author date only for a commit without one
     - rebase detection
     - agent message against the message on main
     - $ per 100 added lines
     - open findings at the end
     - residual notes
     - land nodes
     - parallel runs
     - lane-bound scans of the session logs
     - tokens and the cache share per node
     - harness, model and account per node
     - resumes
     - pushes in remote-tracking reflogs
     - each task's experiment arms, recorded outputs and current human verdicts (`feedback`, from `dop feedback`)
   - A wave run's own steps are under `runs[].wave_steps`, apart from `tasks`. `summary.tasks`, `outcomes`, `review_rounds_histogram` and the per-task cost figures count unit tasks only; the summed cost, tokens and commits include the wave steps.
   - Costs are measured (`cost_usd`, `summary.cost_total_usd`), estimated (`cost_usd_estimated`, `summary.cost_total_usd_estimated`; every session of a `billing: subscription` account) or unknown (`cost_unknown`, `cost_unknown_nodes`). A sum is `null`, never `0`, when nothing of its kind is known and there is a cost it leaves out. `cost_mean_usd`, `cost_range_usd`, `cost_top_task_share`, `cost_share_by_module` and `usd_per_100_added` count measured and estimated together; `summary.cost_estimated_share` says how much of that is estimated, so report those figures as estimates when it is above 0. A `dop report` that exits non-zero ends the collection with its error.
   - **Runner cost** is an item of its own: `summary.runners`, and `runners` per run and task, hold the runs, cost and minutes on remote runners (`gcp-spot`, `rwx-reserve`, …), in total and `by_target`. They come from the finished runs `dop-burst` records on this machine (`--burst-history <file>` names another file; `burst_history` says which one was read).
     - Report agents and runners apart: `cost_agents_usd` (measured) and `cost_agents_usd_estimated` for the agents, `runners.cost_usd` for the runners, `cost_with_runners_usd` for everything. Give a table with one row per target: runs, minutes, cost.
     - `cost_total_usd` and `cost_total_usd_estimated` are the journal's figures: the agents plus `cost_exec_journaled_usd` and `cost_exec_journaled_usd_estimated`, what commands of `exec` nodes reported (the `runners` item of `dop report`). Never add `runners.cost_usd` to them, that counts the gates twice.
     - `started_by_agents` are remote runs an agent started in its session. No journal holds their cost.
     - `minutes` runs from the start on the target to the collected result; `command_minutes` is the command's own time, `null` when a record lacks it.
     - `null` runners mean that there is no history file: not measurable, not zero.
   - It also adds two sections beside `runs`:
     - `compare`: what `dop compare --json` prints over exactly these runs: each experiment's arms side by side, `ready_to_decide`, and the hotspots with the causes of the verdicts.
     - `feedback`: which feedback file it read and whether it exists. Pass `--feedback <file>` when the verdicts live elsewhere, as in a project that keeps them in its docs repository.
   - Then run `uv run dop expectations <wave run id> --summary <file>.json --json`. It lists the expectations added since the previous wave and every one still open, each with its start commit, `verdicts` and `due`, the nodes whose fingerprint changed, and the `unannounced` changes no expectation touches. Each `expects` entry already carries its `value`, `source`, `reached` (against the bound) and `trend` (against the baseline); a `null` value carries its `reason`.
     - Score every open expectation from these entries and its `questions`; the file's prose is the hypothesis. A `hold` entry is a guard rail: the change keeps if its targets moved and every guard rail held.
     - A `null` value is not measurable: name its reason and what would make it measurable.
     - An entry with `per: record.<output>` and `arm` has its experiment side by side in `compare`; for the size-normalised cost run `uv run dop compare <experiment> --per <output> --json`.
     - Treat an unannounced change as something to explain.
   - A missing feedback file is no feedback: every task is then unjudged, and an escaped-defect rate is not measurable.
   - Cross-check one run's cost by hand: take the last `total_cost_usd` per session id across `logs/*.jsonl`.
   - Done when the summary in the JSON agrees with `dop report` for that run and with your hand count.

3. **Read the task protocol and the claims.**
   - For each task, read the whole board record with `backlog task <n> --plain`: notes, comments and criteria.
   - Two kinds of text live there, so keep them apart:
     - **Engine entries:** dopflow writes these. They are status transitions with their run note (`dopflow run <id> started/ok`), checked criteria, transition comments (failed or exhausted, with the reason) and residual-findings comments. Each one must match an event in the journal: a missing or extra entry is a finding.
     - **Operator entries:** the clarifications and Done notes. These are claims.
   - Agents get their own channel to the board only with TASK-0007. Once it exists, read what each unit wrote there.
   - Read the commits between the run's commit and its Done board commit: the collector lists them as `commit.followed_by.candidate_fixes`, so read each one before you count it as a fix.
   - Count every operator intervention separately:
     - fix commits in the lane
     - amended messages
     - rebases, conflict resolutions and merges by hand
     - gate reruns
     - status changes and Done notes
   - List every issue found after the run: by the operator, by a security review, or by a later task. Record who found each one.
     - A verdict in the feedback file is the operator's own record of it: its `outcome`, `cause`, `found_by`, `seen_by` and `should_have_seen` are measured as written, its minutes and rework cost are measured only when not null. Only the latest line per task and defect counts; `dop report` and the collector already keep only that one.
   - Done when every task has a row with all of these filled in, or explicitly marked not measurable.

4. **Find the cause.** Read the transcripts for every event that cost the operator or the run something:
   - an operator fix
   - an issue found after the run
   - a failed or exhausted run
   - a loop round beyond the first
   - an outlier in cost or time

   For each one, find out:
   - **What the agent saw.** If the run directory has `artifacts/prompt-<flow>_<node>-<attempt>.md` (TASK-0066), that file is the rendered prompt. Without it, reconstruct the prompt from two things: the template (`git show <base commit>:prompts/<module>.md`, where the `{{…}}` fields name what it receives) and the task text at run start (the board file in git, as of the last commit before the run). The session log, `logs/<flow>_<node>-<attempt>.jsonl`, adds what the agent read with its own tool calls. Grep it for the sentence that matters.
   - **What it did and concluded.** Look at its tool calls, its final assistant message, and its declared outputs in `outputs/<flow>_<node>-<unit>-<attempt>/`.
   - **What the reviewers saw and said.** Use the review outputs, and the snapshot the review read (`refs/dop/snapshots/<run>/<unit>/<flow>/<node>-<attempt>`). A finding's severity and its criterion verdict should agree.

   Name the cause as one of:
   - **spec:** the task text
   - **wiring:** the workflow or the prompts
   - **agent**
   - **review**
   - **engine:** dopflow
   - **operator**

   The cause decides where a fix belongs. A claim that moves a score also needs a measurement: "the review and the security review reported the same issue" means comparing their two outputs. Where no measurement is possible, keep the (c) tag.

   Done when every such event has a cause with evidence: a log file and a quote, or an output file.

5. **Score and propose.**
   - Score each baseline finding as better, same or worse. Give the numbers from both sides and the evidence: run id, commit, note.
   - Then list the new findings the baseline does not cover.
   - Then give at most five proposals. Each proposal targets a cause from step 4 and is one of ADR-0002's four kinds, ranked in this order:
     1. `mechanize`: turn a recurring review or human finding into a deterministic check. Deterministic checks belong to dopflow, not to an agent review (P2).
     2. `policy`: graduate the winning arm of an experiment that `compare` marks `ready_to_decide`, or tune accounts and tiers.
     3. `workflow`: add or remove a node, tighten a `when:` condition, tune a loop's `max`.
     4. `prompt`: a targeted fix for a repeated agent mistake.
   - For each proposal:
     - its kind
     - the finding it addresses
     - the board task that covers it, if any (search the board, and say "none" when there is none)
     - the signal in the next set of runs that would show it worked
   - Before you list a proposal, look it up in the expectation files (the `expectations` directory of step 1, every status): a file with `status: rejected` and its `reason` is a decision against that idea. Leave the idea out, unless a measurement in this set contradicts the reason: then list it, name the file and the measurement that contradicts it. A change that was built (`kept`, `adjusted`, `open`) is not proposed again either; score whether it worked instead.

6. **Write the result.**
   - Answer the user in their language.
   - When the user wants the evaluation kept, write a record in English to `<evaluations>/<date>-<name>.md`, next to the collector's JSON. `2026-12-09-wave-2.md` in the evaluations directory of dopflow itself is a worked example of the shape:
     1. lane bounds and pushes first
     2. a per-task table
     3. a metrics table: metric | baseline | this set | trend, with a table of the runner cost and minutes per target
     4. the scored baseline findings
     5. new findings
     6. proposals
   - A record states what happened. Do not rewrite it later; a newer evaluation scores it instead.
   - When the user decides on a proposal, record the decision only when they ask for it, in the expectation files: a rejected proposal becomes a file with `status: rejected` and a one-line `reason`; an accepted one becomes a file with `status: open` that the change commits; a verdict on a built change is a `Verdict <wave run id>:` line, and `kept`, `reverted` or `adjusted` goes in its `status`.

## Traps

Each of these once produced a wrong number or a wrong cause.

- **Cost.**
  - A resumed session repeats its cumulative `total_cost_usd`. Summing every result event, or summing the last value per file, counts it twice. Take the last value per session id.
  - `dop report` and `collect.py` already do this.
- **Runner cost.**
  - `cost_exec_journaled_usd` plus `cost_exec_journaled_usd_estimated` well above `runners.cost_usd` means that a command reported money nobody spent, such as a test suite that writes made-up costs into `$DOP_EXEC_META_FILE`. Take the figures of `runners`.
  - `runners.cost_usd` mixes what a provider measured with what `dop-burst` estimated, and the records do not say which. Name it when a proposal rests on it.
  - `runs_without_cost` counts remote runs with minutes and no cost, such as cancelled ones. The sum is then a lower bound.
- **Finding a commit.**
  - Find a run's commit by its `Dopflow` trailer (`Dopflow: <task> | <run> | …`), as `collect.py` does. For a commit without the trailer, fall back to the author date (a rebase changes the committer date and keeps the author date).
  - `dop report` searches by committer date, so after a rebase it shows "commit: —".
  - Snapshot refs (`refs/dop/snapshots/…`) also contain commits that name the unit. Search branches only.
- **Comparing messages.** When you compare an agent message with the message on main, normalise both sides the same way. Filtering a trailer out of only one side makes every message look amended.
- **Merges in the reflog.** The reflog cannot tell an operator merge from the land flow's merge node; both write `merge …: Fast-forward`. A merge counts as engine-made only if a land-flow node appears in the run's journal.
- **Stale loop status.** A `loop_ended` event is stale if the loop later reached the same node again: a second findings loop (for example the security review) can send the run back to implement. Count open findings from the last round of each findings node only. `dop report` shows the last decision per node and leaves out a `loop_ended` of an attempt older than the last finished one, unless that attempt's own `on_findings` edge was taken before it (a resume under an edited workflow) or such a revised end of an older attempt precedes it. The end of one findings node stays in the report when another node sends the run back and the first has not finished a new attempt. `events.jsonl` and `dop audit` keep every event; `dop audit` names its attempt.
- **Fewer review rounds.** Fewer rounds is not better by itself. Read the round count next to the number of issues the review missed.
- **Checked criteria.** Only the journal shows who checked a criterion off: the "criteria checked" line in `dop report`. A ticked box in the board file does not.
- **Notes.** A clarification written only in a board note never reaches an agent, because prompts read the description and the criteria. When a run deviates from a note, the spec failed, not the agent.
- **Unjudged is not clean.** A task without a verdict in the feedback file is unjudged. The escaped-defect rate counts judged tasks only; give the judged count beside it.
- **Unexercised features.** A feature that lands in the set is not evidence that it works. Check the journal for its events before scoring it.
