# Review findings on an Entire trail

A notifier posts a run's `review.findings` to an Entire trail with `entire trail finding add`, so a team that uses trails gets dopflow's review without Entire's own review.
The notifier is `examples/recipes/entire_findings.py`; copy it into a plugin ([Writing a plugin](writing-a-plugin.md)) and register it under `dopflow.notifiers`.
`tests/test_recipe_entire_findings.py` runs it against recorded events and findings in `tests/data/`, with a fake runner and no network.

## The notifier and the step

Each finding becomes one command:

```bash
entire trail finding add --branch entire/trail-7 --file src/a.py --line 12 --severity high --body "Unchecked input"
```

- `--branch` always names the trail branch, so the command needs no attached worktree and no exclusive merge gate.
- `--line` is left out for a finding of a file as a whole.
- A finding with `actionable: false` is not posted.

`EntireFindingsNotifier` posts the findings of each `RunLanded` event; `DOP_ENTIRE_BRANCH` names the branch and a missing one raises.
`notify` queues the commands and one worker thread runs them, so no lane waits for Entire.
A command that fails is logged, and the next `notify` raises its error, which dopflow journals as `notifier_failed`.

```yaml
# policy.yaml
version: 1
notifiers: [entire-findings]
```

The same file is a command line for an `exec` step: `python entire_findings.py --branch <trail branch> '<findings json>'` posts the findings it is given.

## Two placements

```mermaid
flowchart LR
    subgraph A["Review before landing"]
        A1["implement"] --> A2["review (gates the lane)"] --> A3["land"] --> A4["RunLanded: findings at the landed commit"]
    end
    subgraph B["Review after landing"]
        B1["pool lands units"] --> B2["round review over the wave lane"] --> B3["post step"] --> B4["triage: fix tasks"]
    end
```

### Review before landing

The review node sits in the unit flow and gates the lane: its `on_findings` edge sends blocking findings back to the implementer.
When the lane lands, `RunLanded` carries the findings still open, re-anchored to the landed commit ([Notifiers](../reference/policy.md#notifiers)), and the notifier posts them, so the trail shows lines of the commit that exists.

Cost: the review runs on every attempt and delays landing; a finding whose hunk the landing rewrote arrives without `line`; one trail post per unit run.

### Review after landing

A wave step after the pool reviews the landed range, the base to the wave lane, and gates nothing.
A wave run sends its notifiers only `RoundStarted` and `RoundEnded`, never `RunLanded` for a round node, so an `exec` step right after the review posts its findings itself.
The engine renders `{{review.findings}}` in a command shell-quoted, so the step passes it as one argument.
The triage step after it turns the same findings into fix tasks ([workflow.md](../reference/workflow.md)).

```yaml
modules:
  post-findings:
    type: exec
    access: read-only
    cmd: "python entire_findings.py --branch entire/trail-7 {{review.findings}}"

flows:
  build:
    - use: integration-review
    - use: post-findings
    - use: fix-triage
```

Cost: findings reach the trail after the code is on the lane, so a defect lands before anyone sees it; the fixed range keeps line numbers valid without re-anchoring, and a fix task closes each finding in a later run.
The step makes the posting part of the workflow: a failing `entire` command fails the step, and with it the wave run.
