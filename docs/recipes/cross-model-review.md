# Cross-model review and per-run overrides

A workflow stays free of account names, while `policy.yaml` pairs each implementer account with a different reviewer account through `after:` branches and guards against quota lockouts with `fallback:` ([Policy](../reference/policy.md#conditional-branches-after-and-fallback-accounts-fallback)).
For a single run, `--route` overrides the pairing on the command line without editing `policy.yaml` or the workflow.

```mermaid
flowchart LR
    A["implement account (or task label impl-model:...)"] --> B{"review.after match?"}
    B -- yes --> C["branch accounts"]
    B -- no --> D["default review accounts"]
    C --> E{"any with quota left?"}
    D --> E
    E -- yes --> F["run review on one of them, waiting for a slot while they are busy"]
    E -- no --> G["branch / route fallback + route_fallback warning"]
```

## Pairing accounts in `policy.yaml`

Keep a reviewer-only account (here `agy-claude`) out of `task:*` routes and list it only under `review.after`:

```yaml
version: 1
routes:
  task:mechanical: [agy-gemini, claude-sub]
  task:standard: [claude-sub, agy-gemini]
  task:reasoning: [claude-sub, agy-gemini]
  review:
    accounts: [claude-sub, agy-gemini]
    prefer: order
    after:
      agy-gemini:
        accounts: [agy-claude, claude-sub]
        fallback: [agy-gemini]
      claude-sub:
        accounts: [agy-gemini]
        fallback: [claude-sub]
```

- When `implement` runs on `agy-gemini`, `review` and a following `security-review` both take `review.after.agy-gemini` (`agy-claude`, then `claude-sub`).
- When `implement` runs on `claude-sub`, `review` takes `review.after.claude-sub` (`agy-gemini`).
- `fallback:` accounts are only used when every account in `accounts:` is blocked on quota, regardless of `prefer`; while one of them only lacks a free slot, the review waits for it.
  With `on_busy: fallback`, accounts at `max_concurrent` give way to `fallback:` too ([Policy](../reference/policy.md#busy-accounts-on_busy)).
- Each fallback logs a warning and journals a `route_fallback` event that `dop run`, `dop status` and `dop report` surface as a run warning ([Runs](../reference/runs.md)).

## Pull-request flows (`impl-model:<value>`)

In a `pr-land` flow where `fetch-pr` replaces `implement`, no prior agent node runs in the pass before `review`.
Label the task with `impl-model:<value>`, where `<value>` is either a configured account name (`impl-model:agy-gemini`) or a model name declared under an account's `models:` map (`impl-model:gemini-4-neon-medium`).
`PolicyRouter` resolves the label to its account and applies the matching `after:` branch on both fresh runs and `dop resume`.
Tasks without the label use the default `review` accounts.

## Overriding one run on the command line

To force a fixed implementer/reviewer split for a single run without changing `policy.yaml`, combine `*` with the specific review route:

```bash
dop run dopflow.yaml --route '*=claude-sub' --route review=agy-gemini
```

- `--route '*=claude-sub'` routes every node (`task:*`, repairs, commit messages) to `claude-sub`.
- `--route review=agy-gemini` wins over `*` for `review` and bypasses `after:` and `fallback:` for that invocation.
- To allow `claude-sub` as an emergency reviewer if `agy-gemini` hits its quota limit during that run, list it second in order:

```bash
dop run dopflow.yaml --route '*=claude-sub' --route review=agy-gemini,claude-sub:order
```

- If your `policy.yaml` defines tier-specific review keys such as `review:standard`, override those keys as well (`--route review:standard=agy-gemini`).
- Pass the same `--route` flags to `dop plan` to preview the override before starting, and to `dop resume` to keep it across a resume.

## Checking the setup

Validate model coverage across `accounts:`, `after:` and `fallback:` and inspect the effective routes before running:

```bash
dop validate dopflow.yaml --policy ~/.config/dop/policy.yaml
dop plan dopflow.yaml --policy ~/.config/dop/policy.yaml
```

`dop plan` lists each `after:` branch as `review (after <account>)` with `; fallback: <accounts>` in the `Routes` table and previews the paired reviewer in `Planned Nodes`.
