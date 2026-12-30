# Live pull request section

The `pr-live` notifier (package `dopflow-pr-live`) keeps one marked section of a wave run in the body of the wave's pull request, so a reviewer reads the run where they already look.
It is a notifier ([Notifiers](policy.md#notifiers)): the core holds no pull request or forge type, and the notifier talks to the forge command only.
It opens no pull request, pushes nothing and marks nothing ready; the workflow does that ([Scheduler](scheduler.md#integration-branch-and-wave-pull-request)).

```mermaid
flowchart LR
    EV["round start, unit end, verify result, round end"] --> N["pr-live"]
    N --> VIEW["forge: pr view land branch"]
    VIEW -->|"no PR yet"| SKIP["keep the state, post nothing"]
    VIEW -->|"forge failure"| J["raise: journaled as notifier_failed"]
    VIEW -->|"PR found"| EDIT["forge: pr edit --body-file"]
    N -->|"unsuccessful round end"| RED["draft again, label, one comment"]
```

## Wiring

Install the package and name the notifier in `policy.yaml`:

```bash
uv pip install "dopflow-pr-live @ git+https://github.com/dop-hq/flow#subdirectory=packages/dopflow-pr-live"   # or: uv sync --extra pr-live
```

```yaml
notifiers: [pr-live]
```

The workflow's initial body carries the markers, and `scheduler.land_branch` names the branch the PR is opened from; the notifier finds the PR by that branch (default `wave/<run id>`), so a resumed wave updates the same PR and opens none.

## Markers

The section sits between this fixed pair:

```markdown
<!-- dopflow:live:begin -->
<!-- dopflow:live:end -->
```

The notifier rewrites the text between them and leaves every byte outside the pair as it is.
A body without a well-formed pair (a marker missing, or the end before the begin) gets the section, markers included, appended at its end.
A body that already holds the section as it would write it is not edited.

## When it updates

| Event | Update |
| --- | --- |
| `RoundStarted` | section created; every unit `pending` (a resumed round keeps the units it knows) |
| `UnitEnded` | the unit as landed, parked, failed or interrupted, with its reason and review rounds |
| `VerifyResults` | the last verify result of that unit; a red one changes the section only, since a unit that parks or fails its review is normal in a wave |
| `RoundEnded` | the state of the round; an unsuccessful end marks the PR red |

It never updates per node.
The state of the round is kept in `<runs dir>/<run id>/pr-live.json`, so a resume continues where the earlier process stopped.
`<runs dir>` is the folder `dop` writes the run's journals to, which the engine hands the notifier as `DOP_RUNS_DIR` ([Notifiers](policy.md#notifiers)).

## What the section says

- the run id and the run folder (`<runs dir>/<run id>`), the path a person finds the journals under;
- the state of the round (running, ended ok, ended not ok);
- the last verify result, with its criteria and open findings;
- one row per unit: landed, parked or failed, review rounds, and the reason a unit parked or failed.

The section names paths of the machine that runs the wave, and with them normally the account name.
The run folder is one, and a reason can hold others, such as a lane that is gone or a prompt file that cannot be read.
Whoever can read the pull request reads them, which on a public repository is everyone.

## Unsuccessful round

Only a `RoundEnded` that is not ok (the wave itself failed or was aborted) marks the PR red. A red `VerifyResults` of one unit never does. The notifier does three things through the forge command:

1. a ready PR goes back to draft (`pr ready --undo`);
2. the label is added (`pr edit --add-label`);
3. one comment names the reason and the log path (the wave run's folder).

The label and the comment are posted once per round, however many red round ends follow.
A `RoundEnded` that is ok removes the label again; marking the PR ready stays with the workflow.

## Without a pull request

While the land branch has no PR, such as before the workflow opens it, the notifier keeps the round's state, posts nothing and reports no failure.
The first event after the PR exists writes everything collected until then.
A round that ends without success while there is no PR is not marked red.

The notifier takes exactly one answer of `pr view <branch>` as "no PR yet": exit code 1 with `no pull requests found for branch "<branch>"` as all of its error output, which is how `gh` words it.
A forge command of its own that has no PR for the branch answers the same way.

## Forge failures

When a forge command fails in any other way, such as on authentication or the network, the notifier raises `LivePrUnavailable` naming the command and its first error line.
The engine journals a raising notifier as `notifier_failed` ([Runs](runs.md)) and the run goes on.

## Options

policy.yaml carries no plugin options, so the notifier reads the environment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `DOP_FORGE_CMD` | `gh` | forge command, split like a shell line; the same variable `scripts/wave-pr.py` reads |
| `DOP_LIVE_PR_BRANCH` | `wave/{round_id}` | the land branch, with `{round_id}` for the wave run's id; keep it equal to the rendered `scheduler.land_branch` |
| `DOP_LIVE_PR_LABEL` | `wave:red` | the label of a red round |

The forge command runs in the directory `dop` runs from and is called as `pr view <branch> --json body,isDraft`, `pr edit <branch> --body-file <file>` (or `--add-label`, `--remove-label`), `pr ready <branch> --undo` and `pr comment <branch> --body-file <file>`, the interface of `gh`.
The notifier runs on the engine's thread, so each update blocks the lanes for the length of one to three forge calls; the milestones are few.
