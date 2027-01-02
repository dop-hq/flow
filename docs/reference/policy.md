# Policy

`policy.yaml` is local to a machine and never checked in.
It says where and how a node runs and is billed: accounts, routes, experiments, lock counts, and the enforcement of access levels.
dopflow reads `--policy <path>`, else `$DOP_POLICY`, else `~/.config/dop/policy.yaml`, falling back to `~/.config/dopflow/policy.yaml` when present.
A shared policy file may also carry a `burst:` section for `dop-burst` and a `pm:` section for `dopflow-pm` ([PM agent setup](../recipes/pm-agent-setup.md)), both of which dopflow ignores.
Any other key the format does not declare fails loading, and the error names it with its path, such as `accounts.main.opt-in`.
[examples/policy.yaml](https://github.com/dop-hq/flow/blob/main/examples/policy.yaml) is a complete example.

Commands to see it:

- `dop validate <workflow.yaml> --policy <policy.yaml>` checks the policy file, and warns about each account whose harness is not installed.
- `dop schema policy` prints the JSON Schema of `policy.yaml`, published at `https://dop-hq.github.io/flow/schemas/v1/policy.schema.json`; reference it the same way as the workflow schema ([workflow.md](workflow.md)).
- `dop plan <workflow.yaml>` shows per node the account, harness, model and effort it would get, the experiment arm, the extra settings of its account, the accounts' quota state, the enforcement, and each node's lock and its count.

## Accounts

`accounts` lists billable access to a runner, a subscription or an API key, by name.
`pools:` is the deprecated name of `accounts:`; a policy that holds both fails.
Each account takes:

- `harness`: the runner adapter it runs on, such as `claude` or `agy`.
- `opt_in`: with `true`, an automatic route takes the account only in a run that allows its harness with `--allow-harness` (default `false`; see [Opt-in accounts](#opt-in-accounts)).
- `models`: a map from route kind to tier to model, `models[<kind>][<tier>]`; a model is a name or `{model, effort}` (see [Model and effort](#model-and-effort)).
- `max_concurrent`: how many nodes may run on it at once on this machine, over every `dop` process (at least 1; default unlimited; see [Limits across runs](#limits-across-runs)).
- `stop_at: {five_hour, seven_day}`: the quota utilisation at which the router stops picking it (default 0.92 each; a value above 1 reads as a percentage); `overrides` replaces them for a while (see [Time-limited thresholds](#time-limited-thresholds)), and `--stop-at` for one run (see [Thresholds for one run](#thresholds-for-one-run)).
- `quota_bucket`: the bucket of agy's usage report the router reads the account's live utilisation from (default none).
- `billing`: `api` (the default) or `subscription`; on `subscription`, any dollar figure — runner-reported or price-estimated — is journaled as `cost_usd_estimated` (see [Billing and prices](#billing-and-prices)).
- `prices`: a map from model name to its price in US dollars per million tokens, `{input, output, cache_read}` and optionally `cache_write` and `thinking` (see [Billing and prices](#billing-and-prices)).
- `settings`: settings files its harness merges into each session's settings (default none; see [Extra settings and hooks](#extra-settings-and-hooks)).
- `hooks`: hooks its harness merges into each session's settings, a map from hook event to a list of entries (default none).

Without `quota_bucket`, an account's utilisation is what its sessions report.
Until a session of the scheduler reports a window, the router asks the account's harness adapter.
The `claude` adapter runs `claude -p /usage`, which Claude Code answers without a model call, and reads `Current session` as the 5 h window and `Current week (all models)` as the 7 d window, reset times included.
The probe runs in dop's environment, so with the account's `CLAUDE_CONFIG_DIR`, with the session settings, only `project` setting sources and no MCP server, in an empty directory: no user hook runs.
Its answer stands for 60 seconds (`USAGE_CACHE_SECONDS`); a window a session reports replaces it.
The cache is per Claude Code configuration, not per account: every `claude` account without `quota_bucket` reads dop's environment and shares the answer.
The probe blocks the scheduler for one Claude Code start-up whenever the cached answer has expired.
An answer the adapter does not recognise, a non-zero exit or a timeout after 30 seconds logs one warning per account naming the account and the answer, and leaves the account's utilisation unknown.
The `agy` adapter reads `agy usage` for an account with a `quota_bucket`, and its answer stands for 60 seconds.
A command that does not run, times out after 15 seconds, exits non-zero or answers with no quota line logs one warning per account, and the failure stands for 60 seconds too.
The router then goes by the last window it read for the account, if it read one.
An account is blocked while a window's utilisation is at or above its `stop_at` threshold, until that window resets plus a two-minute margin.
A failed session ends on a limit only when its runner says so itself; an answer that mentions `429`, `quota` or a rate limit does not count.
For `claude` that is a rejected `rate_limit_event` or one of Claude Code's account limit messages (session, weekly, model and spend limits, usage credits, credit balance, gateway budget), not a context limit, server throttling or overload.
For `agy` that is a quota or rate limit named in the result's `error` or on stderr.
An account whose session ended on a limit is blocked until the reported reset plus the margin, or for 15 minutes when no reset is known.

An `opt_in` account is never picked by a route unless the run allows its harness; `dop run --harness <name>` uses it in any case (see [Opt-in accounts](#opt-in-accounts)).

### Time-limited thresholds

`stop_at.overrides` lists thresholds that replace the account's own until a point in time:

```yaml
accounts:
  claude-sub:
    harness: claude
    stop_at:
      five_hour: 0.88
      seven_day: 0.92
      overrides:
        - {five_hour: 0.99, until: 2026-12-27}
```

Each entry names `until` and at least one of `five_hour` and `seven_day`.
`until` is a date, which includes that whole day, or a time such as `2026-12-27T18:00:00`, from which on the entry no longer applies.
A date, and a time without offset, are the local time of the machine dop runs on.
A window an entry does not name keeps the threshold it has otherwise, and of two entries that have not ended the later one in the list wins.

The router reads the time at every choice of an account, so a running scheduler returns to the account's thresholds when an entry ends.
It reads `policy.yaml` only when it starts: a new or changed entry applies from the next `dop run` or `dop resume`.

### Thresholds for one run

`dop run`, `dop resume` and `dop plan` take `--stop-at`, which replaces an account's `stop_at` thresholds for that run without an edit to `policy.yaml`:

```
dop run --stop-at agy-claude=100                  # both windows of agy-claude at 100 %
dop run --stop-at agy-claude=5h:100%,7d:95%       # each window on its own
dop run --stop-at '*=7d:99' --stop-at claude-sub=7d:90
```

- The value is `<account>=<percent>` for both windows, or `<account>=<window>:<percent>[,<window>:<percent>]` with the windows `5h` and `7d`.
- A percent reads as `stop_at` does: a value above 1 is a percentage, a value up to 1 a fraction, and a trailing `%` is allowed.
- The account `*` stands for every account; an account's own entry wins over `*`, window by window.
- A window the option names takes its value for the whole run, over the account's own threshold and over every entry of `stop_at.overrides`.
- A window it does not name keeps the threshold it has otherwise, time-limited entries included.
- Give the option once per account.

The command stops before it starts anything when the value has another form, names an account that is not in `accounts:` or a window other than `5h` and `7d`, gives a percent of 0 or above 100, names an account or a window twice, or the run has no policy.
`dop plan` shows the thresholds the option sets in its accounts table, `dop status` shows them on the run's accounts, and `run_started` journals them in `route_override` ([runs.md](runs.md)).
`dop resume` takes the thresholds of its own command line, not those of the start: give `--stop-at` again to keep them.
`dop run --detach` and `dop resume --detach` pass the option to the scheduler they start.

### Billing and prices

An account's `billing` declares whether its dollar figures are real API spend or an API-equivalent estimate:

- `billing: api` (the default): a dollar cost reported by the runner (such as Claude's `result` event) is journaled as `cost_usd`; when the runner reports no dollar cost, `prices` produces `cost_usd_estimated`.
- `billing: subscription`: any dollar figure — whether reported by the runner or estimated from `prices` — is journaled as `cost_usd_estimated`, and `cost_usd` stays `null`.

A runner that reports tokens but no dollar cost (agy), or a running session whose final `result` event has not arrived yet, leaves a session's cost unknown unless its model has a price:

```yaml
accounts:
  agy-gemini:
    harness: agy
    billing: subscription
    prices:
      gemini-4-neon-medium: { input: 1.25, output: 10.0, cache_read: 0.125 }
      gemini-4-neon-high: { input: 1.25, output: 10.0, cache_read: 0.125, thinking: 10.0 }
  claude-sub:
    harness: claude
    billing: subscription
    prices:
      claude-sonnet-5-5: { input: 3.0, output: 15.0, cache_read: 0.3, cache_write: 3.75 }
```

The estimate is `input × input + output × output + cache reads × cache_read + cache writes × cache_write`, per million tokens, from the token split the runner reports.
Thinking tokens are part of the output and cost the output price; `thinking` prices them apart.
Cache-write tokens cost the `input` price unless `cache_write` sets one of their own.
The price is looked up under the model the session reported, else the model the route requested.
`input`, `output` and `cache_read` are required, every price is a number of at least 0, and an unknown key fails validation.
On a `billing: api` account, a completed session whose runner reports a dollar cost (claude) keeps that measured cost and gets no estimate.
On a `billing: subscription` account, a completed session whose runner reports a dollar cost (claude) keeps the runner's figure from the `result` event as `cost_usd_estimated`, while a running session estimates from its live token usage and `prices`.
dopflow ships no prices: they change, and which price a subscription stands for is the user's call.

### Extra settings and hooks

A session runs with the settings its harness adapter writes for it, and with no hooks.
An account that needs a session's own guards and hooks, such as an orchestrator session, names them:

```yaml
accounts:
  claude-orchestrator:
    harness: claude
    settings: [~/.config/dopflow/orchestrator-settings.json]
    hooks:
      PreToolUse:
        - matcher: Bash
          hooks: [{ type: command, command: my-guard }]
```

`settings` lists paths to settings files; `~` expands to the home directory, and a relative path resolves against the directory of the policy file.
Loading the policy fails when a listed file does not exist.
`hooks` takes the runner's own hook format; for `claude` that is the `hooks` object of its settings.
Every node routed to the account gets both; a node routed to another account gets neither.

The engine hands both to the runner adapter (`SessionRequest.settings_files` and `SessionRequest.hooks`).
An adapter that merges them declares `merges_settings = True`; one without it fails a node whose account names either, instead of running the session without them.
`claude` merges them into the session's settings file: first each settings file in the listed order, then `hooks` under the key `hooks`.
A merge combines mappings key by key, adds the items of a list that the list does not hold yet, and lets any other value replace the earlier one.
So a hook entry adds to the hooks of the same event, and an `env` value or a `permissions.allow` entry adds to or replaces what dopflow sets.
A settings file that is no JSON object ends the session in an error before the runner starts.
`agy` merges nothing.

`dop plan` shows them in the node's route as `+ settings: <file>, …, hooks: <event>, …`.

## Routes

A node's module declares what it needs in `requires` ([workflow.md](workflow.md)):

- `llm(<kind>:<tier>)`, such as `llm(task:{{task.tier}})` or `llm(task:mechanical)`, gives a kind and a tier.
  When the tier part renders empty, the task's tier is used.
- `llm(<kind>)`, such as `llm(repair)`, gives a kind and no tier.
- `llm(role: reviewer, tier: <tier>)` gives the kind `review` (`role: review` as well; any other role is the kind itself) and the tier, else the task's tier.
- A module without `requires` asks for the kind `task` with the task's tier.

The kind `unit` reads as `task`.
A task's tier comes from the task provider ([tasks.md](tasks.md)).
A tier is an opaque string: dopflow names no tier, and the tiers of a policy are the tiers of its route keys (`task:<tier>`) and of its `models` maps.
A review node that follows its task's tier asks `llm(review:{{task.tier}})`.

`routes` maps a route key to an ordered list of account names, or to a mapping of `accounts`, `prefer`, `on_busy`, optional `fallback` accounts and optional `after` branches.
A route key is an opaque string: `task:<tier>`, `review`, a security review's key or any key a module names in `requires: llm(<key>)`.
The router applies `prefer` to every route alike and names no route key.

```yaml
policy:
  prefer: least-busy
routes:
  "task:mechanical": { accounts: [agy-gemini, claude-sub, agy-claude], prefer: least-headroom }
  "task:reasoning": { accounts: [claude-sub, agy-claude, agy-gemini], prefer: most-headroom }
  "review:standard": { accounts: [claude-sub, agy-claude, agy-gemini], prefer: most-headroom }
  applecake: [claude-sub, agy-gemini]
```

The router takes the first route that exists of:

1. `routes["<kind>:<tier>"]`, when the node has a tier;
2. `routes["<kind>"]`, which covers every tier of its kind.

When the policy declares no route of the kind at all (no `<kind>` and no `<kind>:<tier>` key), every account is a candidate, in the order the policy declares them, with `policy.prefer`.
When the policy declares routes of the kind and none covers the node, the node is unroutable: a task whose tier no `<kind>:<tier>` route covers, or a task without a tier when the policy declares no `<kind>` route.
A `<kind>` route also routes a task without a tier, so `dop validate` warns when an account of it has a tier map for the kind, which names no model for such a task, and the task runs the harness's default model; a route per tier (`<kind>:<tier>` keys) leaves no such task routed.
The router never falls back to another tier, and names none: a task without tier uses `routes["task"]` only when the policy declares it.
`dop plan` names every such task it lists as starting or waiting, and the planned task, under `Unroutable` before the run, and at run time the node fails with the same reason.
The run ends with that reason as its error.

An `opt_in` account whose harness the run does not allow, and names that are no account, are dropped from the list.

From the list, the router skips blocked accounts and chooses among the others by the route's `prefer`; `on_busy` decides what it does when a preferred one is at `max_concurrent` ([Busy accounts](#busy-accounts-on_busy)).
A route given as a list, and a mapping without `prefer`, take `policy.prefer` (default `least-busy`).
`prefer` takes:

- `order`: the first account in list order.
- `least-busy`: the account with the fewest running sessions, ties going to the earlier one in the list.
- `least-headroom`: the account with the least quota headroom, ties going to the earlier one in the list.
- `most-headroom`: the account with the most quota headroom, ties going to the earlier one in the list.

An account's headroom is its smallest `stop_at` threshold minus its current utilization, over the windows with a known utilization (5 h and 7 d).
A window whose reset time has passed counts as unused.
An account whose utilization is unknown (its adapter's `read_usage` returned nothing and no session reported a window) counts as full headroom under `most-headroom` and as no headroom under `least-headroom`.
So small work routed `least-headroom` uses up the scarce buckets first, and reasoning and review routed `most-headroom` start where the most quota is left.
Weighing the headroom by the time to the window's reset, so that quota which expires soon is cheaper to use, is a possible next step; the router does not do it.

The preference applies to the first choice of an account for a session.
A node that resumes its session keeps its account and model, and so does an experiment arm; a node with a fresh session (`session: fresh`) chooses again by the route's preference among the free accounts, even when its unit ran earlier nodes on other accounts.
`node_started` journals the key of the route that chose the account as `route` and the preference as `prefer`, and `dop plan` shows each route's preference and each node's.

When every account is blocked, the node waits for the soonest reset ([scheduler.md](scheduler.md) describes the limits of that wait).

`dop run --harness <name>` overrides routing: the router considers only the accounts whose harness is `<name>`, those in the route list first, then the others in declaration order.
With no such account, the node runs on that harness with its default model and no account.
A `dop run` or `dop resume` with a `<name>` that is not installed stops before any task changes its status and lists the installed harnesses.
An override skips experiments.

### Busy accounts (`on_busy`)

An account is busy while it has quota left and no free slot (`max_concurrent`).
`on_busy` says what a route does about one:

- `wait` (the default): the node waits for a slot of the preferred accounts, and only an account blocked by its quota or a cooldown gives way to a less preferred one.
  Under `prefer: order` the preferred account is the first one in `accounts` that is not blocked, so the node waits for it while later accounts are free.
  Under `least-busy`, `least-headroom` and `most-headroom` the accounts of the list are peers: the router chooses among the free ones, and the node waits only when every account that is not blocked is busy.
  Accounts in `fallback` are used only once every account in `accounts` is blocked; among themselves they follow the same rule.
- `fallback`: the router skips a busy account as it skips a blocked one, and goes on to the later accounts and then to `fallback`.
  The node waits only when it finds no free account there either.

`policy.on_busy` sets it for every route; a route and an `after` branch may set their own, and a branch without one takes its route's.
`--on-busy` replaces them all for one run ([Overriding routes for one run](#overriding-routes-for-one-run)).

```yaml
policy:
  on_busy: wait
routes:
  "task:reasoning": { accounts: [claude-sub, agy-claude], prefer: order }
  commit: { accounts: [agy-gemini, claude-sub], prefer: order, on_busy: fallback }
```

Here a reasoning task stays on `claude-sub` as long as its quota lasts, and a commit message goes to `claude-sub` while `agy-gemini` has no free slot.

A node that waits tries again when this run or another one releases a slot, and then takes an account by the same rule.
An experiment arm waits for its account under either value.
The number of lanes a run starts follows from the combined `max_concurrent` of the accounts ([scheduler.md](scheduler.md#accounts-quotas-and-limits)), so with `wait` more lanes can run than the preferred accounts have slots; their nodes then wait in turn.
`dop plan` shows each route's `on_busy` and where it comes from.

### Conditional branches (`after`) and fallback accounts (`fallback`)

A route mapping may declare `after`, a mapping from account name to an ordered list of accounts or `{ accounts, prefer, on_busy, fallback }`.
When a fresh agent node of route kind `K` runs after an earlier agent node of another route kind in the same pass, the router looks up that earlier node's account in `after`.
Wave-level nodes outside a pool run in their own pass and never see the accounts of unit runs inside the pool.
If an entry matches, the router uses its `accounts` instead of the route's default list, its `fallback` accounts if set, and its `prefer` and `on_busy` when set (else the route's, else those of `policy`).

A route mapping and any `after` branch may also declare `fallback`, an ordered list of last-resort accounts (default empty).
The router considers `fallback` accounts only when every account in `accounts` is blocked, regardless of `prefer`; with `on_busy: fallback`, also when each of them is blocked or at `max_concurrent`.
When a `fallback` account is chosen, dopflow logs a warning and journals a `route_fallback` warning event (`node_id`, `task_id`, `route`, `account`, `reason`), which `dop run`, `dop status` and `dop report` surface as a run warning.

```yaml
routes:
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

Consecutive nodes of the same route kind (such as `review` followed by `security-review`, both `review`) still see the account of the most recent node of a different kind (`implement`, `task`).
When no agent node of another route kind has run in the pass yet (for example in a `pr-land` flow where `fetch-pr` replaces `implement`), dopflow checks the task's labels for `impl-model:<value>`, where `<value>` is either an account name or a model name declared under an account's `models` map, and resolves it to that account for `after` matching.
When the route has `after` branches and `<value>` matches no account and no model, the run logs a warning and takes the route's own accounts; when several accounts declare the model, it logs a warning and takes the first in policy order.
A resumed node keeps its sticky route, and on `dop resume` replayed agent nodes restore the prior account history while `impl-model:<value>` is read again from the task so later fresh nodes take the same `after` branch.
`node_started` journals the route key as `<key> (after <account>)` when a branch matches, and `dop plan` lists each `after` branch and its `fallback` accounts in the `Routes` table and previews them along the planned flow.
A step that several `switch` cases lead to, or a land flow after a pool, can follow different accounts; when these lead to different routes, `dop plan` shows `depends on the path:` with each of them.
An explicit `--route` override for the route, its kind or `*` replaces the route's accounts and bypasses both `after` and `fallback`; `--prefer` overrides the branch's `prefer`.
Loading the policy fails when an `after` key, an `after` branch or a `fallback` names an account that does not exist, or when a branch lists no accounts.
`dop validate` also checks that every account in a branch or a `fallback` declares a model for every `(kind, tier)` the workflow can request there; an account that is only an `after` key needs none.

### Overriding routes for one run

`dop run`, `dop resume` and `dop plan` take four options that change the policy's routes for the choices made in that invocation, so that policy.yaml stays as it is.
They leave routing a set of policy parameters: they change the accounts, the preference and the `on_busy` a route has, and add no routing logic.

- `--prefer <value>` replaces `policy.prefer` and every route's own `prefer`; `<value>` is one of `order`, `least-busy`, `least-headroom` and `most-headroom`.
- `--route <key>=<accounts>[:<prefer>]` replaces the accounts of the route `<key>`, a comma-separated list in the order to try them, and with `:<prefer>` its preference.
  Give the option once per route.
  The key is an opaque string, as in `routes:`, and the core names none; a key the policy defines no route for makes one.
  A key `<kind>` replaces the route of every tier of its kind: the route `<kind>` and each `<kind>:<tier>` the policy names.
  A key `<kind>:<tier>` replaces that tier's route alone, and wins over `<kind>`.
  The key `*` stands for every route, including the fallback to every account when no route exists, and `<kind>` and `<kind>:<tier>` keys win over `*`.
  A key that no node of the workflow asks for prints a warning that names it, and the command goes on.
  A node asks for `<kind>` and `<kind>:<tier>` of its `requires:`; with `{{task.tier}}` the tiers are those the policy's `routes:` and `models:` keys name.
  A `:<prefer>` on `--route` wins over `--prefer` for that route, and a route that sets neither takes `--prefer`, then its own `prefer`, then `policy.prefer`.
- `--allow-harness <harness>` lets the routes take the `opt_in` accounts on `<harness>`, in the place a route lists them (see [Opt-in accounts](#opt-in-accounts)).
  Give the option once per harness.
- `--on-busy <value>` replaces `policy.on_busy` and the `on_busy` of every route and `after` branch; `<value>` is `wait` or `fallback` (see [Busy accounts](#busy-accounts-on_busy)).
  A route whose accounts `--route` replaces keeps its `on_busy` without this option.

```
dop run --prefer most-headroom                        # every route's prefer, for this run
dop run --route '*=claude-sub,agy-claude,agy-gemini'  # every route's accounts and their order
dop run --route review=claude-sub:most-headroom       # every review tier: accounts, then their prefer
dop run --route review:reasoning=claude-sub           # one tier of review
dop run --on-busy fallback                            # no waiting for a slot while another account is free
```

To use one subscription up first after its quota reset, name it first on every route and prefer list order:

```
dop run --route '*=claude-sub,agy-claude,agy-gemini' --prefer order
```

Every new session then goes to `claude-sub`, waiting for a slot while it is at `max_concurrent`, until its `stop_at` blocks it, and then to the next account in the list.
With `--on-busy fallback`, a session also goes to the next account while `claude-sub` is at `max_concurrent`.

The command stops before it starts anything, and names the allowed values, when a `--prefer` value is none of the four, an `--on-busy` value is neither `wait` nor `fallback`, a `--route` value is not `<key>=<accounts>[:<prefer>]`, an account is not in `accounts:`, a key is given twice, an `--allow-harness` names a harness without an `opt_in` account, or the run has no policy.
The checks on `--route` are those `dop validate` applies to the `routes:` of a policy.
An override names only accounts of the policy, so it adds no harness a route's tier or model mapping cannot serve: the model of a session comes from the chosen account's `models` as for any route.

The override applies to the first choice of an account for a session, as `prefer` does.
A node that resumes its session keeps its account, a started unit keeps its account and model ([ADR-0001](../adr/0001-architecture.md) P6), and an experiment arm keeps its account.
A node with a fresh session, and a node that takes over after an account limit, choose by the override.
`--harness` still restricts the accounts to one harness, ordered by the overridden route.

A scheduler, and a wave run with its unit runs, apply one override to every lane.
`run_started` journals the override as `route_override`, with the `prefer`, the `routes` entries, the `allow_harnesses` and the `on_busy` as given, on the first start and on each resume, and `node_started` journals the `route` and `prefer` that chose the account.
`dop plan` prints the override and shows each route with the accounts, the preference and the `on_busy` it takes, marking what the override replaced as `(--route)`, `(--prefer)` and `(--on-busy)`; `*` appears as a row of its own.
`dop run --detach` and `dop resume --detach` pass the options to the scheduler they start.

### Opt-in accounts

An account with `opt_in: true` runs automatically only in a run that allows its harness.
The policy decides it per account, because the billing is the account's: the same harness may run on a subscription in one account and on a key billed per token in another.

```yaml
accounts:
  claude-sub: {harness: claude}
  claude-api: {harness: claude, opt_in: true}
routes:
  task: [claude-sub, claude-api]
```

- Without `--allow-harness`, the router skips the account in every route and in the fallback to every account, and `dop plan` marks it `(opt_in)` in the routes table.
- A route whose accounts are all such held-back accounts fails its node with a reason that names the `--allow-harness` options that would allow them; `dop plan` lists the node under `Unroutable`.
- `dop run --allow-harness claude` makes `claude-api` a candidate where the routes list it, after `claude-sub` in this example, and in the fallback to every account; `--route` may place it as well, and `dop plan` marks it `(--allow-harness)`.
- `dop run --harness claude` runs the node on the accounts of `claude`, `opt_in` ones included, and needs no `--allow-harness`.
- An experiment arm takes no `opt_in` account: validation fails the policy.
- `dop validate` warns about an `opt_in` account that no route lists, since `--allow-harness` then adds it only to the kinds the policy does not route.
- The lane cap and the quota stop of the scheduler count an `opt_in` account only in a run that allows its harness ([scheduler.md](scheduler.md)).

## Model and effort

Once an account is picked, the node's model is the first that applies of:

1. the `model` of the node's experiment arm (see [Experiments](#experiments));
2. `models[<kind>][<tier>]` of the account, for the node's kind and tier;
3. the default model the harness's adapter declares (`default_model`): `opus` for `claude`, `gemini-4-neon-medium` for `agy`; `default` for a harness whose adapter is not installed or declares none.

A run without a policy has no account: every agent node runs on its one harness with the model of rule 3.

There is no fallback from one tier or kind to another.
An account whose `models[<kind>]` is a single model name instead of a tier map runs that model for every tier of the kind and for a node without tier; a tier map has no model for a node without tier.

```yaml
accounts:
  claude-sub:
    harness: claude
    models:
      task: { mechanical: claude-sonnet-5-5-low, standard: claude-sonnet-5-5-medium, reasoning: claude-sonnet-5-5-high }
      review: { mechanical: claude-opus-5-5-low, standard: claude-opus-5-5-medium, reasoning: claude-opus-5-5-high }
      repair: claude-opus-5-5-medium
```

So `llm(task:reasoning)` on this account runs `claude-sonnet-5-5-high`, and `llm(review:standard)` runs `claude-opus-5-5-medium`.
`dop validate <workflow.yaml> --policy <policy.yaml>` fails when an account in a route lacks the model of a kind and tier the workflow can request there, and names the account, the kind and the tier.
A node that requests `{{task.tier}}` can request every tier of the policy.
A kind without a route of its own takes every account; `dop validate` warns when no account declares a model for it.

A model is a name or a mapping of `model` and `effort`:

- `model`: the model name (required).
- `effort`: the effort its sessions run at, passed to the runner as written (default none).

A mapping with a `model` or `effort` key is read as such an entry, so neither is a tier name.
A route per size then sets the effort of its session:

```yaml
accounts:
  claude-sub:
    harness: claude
    models:
      review:
        large: { model: claude-opus-5-5, effort: max }
        small: { model: claude-opus-5-5, effort: low }
routes:
  "review:large": [claude-sub]
  "review:small": [claude-sub]
```

A node asking `llm(review:large)` runs `claude-opus-5-5` at `max`, and one asking `llm(review:small)` at `low`.

An entry's `effort` applies to the entry's model only: a session that runs an experiment arm's `model` gets none.
It wins over a suffix of the model name that the adapter splits off, and over the effort derived from the tier.
`dop validate --policy` fails on an `effort` for a model whose name fixes the effort and is not split, as for `agy`.

A model name fixes its own effort when the adapter says so (`fixes_effort`):

- `claude` reads a trailing `-low`, `-medium`, `-high`, `-xhigh` or `-max` as the effort (`split_effort`): `claude-opus-5-5-high` runs as `--model claude-opus-5-5 --effort high`.
- `agy` takes such a name as it is and gets no effort flag; for `agy`, a name containing `orchestrator` fixes the effort as well.

A model name without an effort suffix runs at the effort requested on the command line, else at its entry's `effort`, else at the effort the adapter derives from the node's tier (`default_effort`), else at the harness's own default.
`claude` derives no effort from the tier: a claude model name without suffix runs at the CLI default effort.
`agy` maps `mechanical` to `low`, `standard` to `medium` and `reasoning` to `high`; no tier or any other tier gets no effort flag.
A harness whose adapter is not installed gets only a requested or an entry's effort.

`node_started` journals the model and the effort the session runs with: `claude-opus-5-5` and `high` for `claude-opus-5-5-high`.

The code is `PolicyRouter.model_for` and `PolicyRouter.session_model` in `src/dopflow/routing.py`, which ask the adapter; the rules themselves are in the adapters (`src/dopflow/harnesses/`).
`dop plan` shows each node's account, harness, model and effort; `dop status` and `dop run --log` show the runner and model a node actually runs on.

## Experiments

`experiments` holds deterministic A/B experiments, by name.
Each takes:

- `applies_to`: the route key it applies to, `<kind>:<tier>` or `<kind>`, such as `task:standard`.
- `arms`: at least two arms, by name.
  Each arm takes `account` (`pool:` is its deprecated name), `weight` (default 50, at least 1), an optional `model` and an optional `flow`.
- `assign_by: hash(task.id)` (the default and only value).
- `on_limit`: `fallback` (default) or `wait`.
- `enabled` (default true).
- `hypothesis`, `metrics` and `min_samples_per_arm` (default 10) describe the experiment for its evaluation; routing does not read them.
  `dop compare` reads `min_samples_per_arm` to tell whether the experiment is ready to decide ([runs.md](runs.md#dop-compare)).

The first enabled experiment whose `applies_to` matches the node's `<kind>:<tier>` or `<kind>` assigns the task an arm.
The arm follows from the SHA-256 of the task id and the arm weights, so a task always gets the same arm.
A package of several tasks ([workflow.md](workflow.md#packages)) is one pass and walks one flow, so the engine refuses a split that puts tasks into one package when an enabled experiment assigns them different arms, whether the arms differ by `flow`, `account` or `model`; the pass's arm is the one its tasks share.
The node runs on the arm's account, with the arm's `model` when it sets one.
When that account is at `max_concurrent`, the node waits for a slot.
When it is blocked, `on_limit: wait` waits for its reset and `on_limit: fallback` routes the node as if no experiment applied.
An arm's `flow` replaces the flow a `pool` step of the task runs, when the workflow has that flow; a `subflow` step keeps its flow.
`dop plan` shows the experiment and arm per node.
`dop report --json` lists each task's arms under `experiments`, these and the ones a workflow picks itself through an `experiment.<name>` output ([workflow.md](workflow.md#recorded-outputs-and-experiment-arms)).
An experiment here and an `experiment.<name>` output of the same name fail `dop validate --policy`.
`dop compare [<experiment>]` sets the arms side by side across runs; the decision taken on them goes into an expectation file ([runs.md](runs.md#dop-expectations)).

## Policy options

`policy` holds:

- `prefer` (default `least-busy`): the preference of every route that sets none, one of `order`, `least-busy`, `least-headroom` and `most-headroom` ([Routes](#routes)).
  `spread_across_subscriptions` is its deprecated name: `true` reads as `prefer: least-busy`, `false` as `prefer: order`, and `dop validate` and `dop plan` warn about it.
- `on_busy` (default `wait`): what every route that sets none does while a preferred account with quota left has no free slot, `wait` or `fallback` ([Busy accounts](#busy-accounts-on_busy)).
- `wait_for_reset_up_to_min` (default 20, at least 0): how long a node waits for an account's reset before it parks or switches ([scheduler.md](scheduler.md)); with 0 no node, scheduler or wave pool waits for a reset.
- `limit_retries` (default 3, at least 1): how often one node attempt continues after its session ended on an account limit.
- `silent_step_after_min` (default 20, at least 0): how many minutes a running agent or `exec` step may write nothing to its log before the run reports it ([runs.md](runs.md#silent-steps)); 0 turns the report off.
  A policy without accounts sets it too.

## Locks

`locks` maps a lock name to how many nodes holding that lock may run at once on this machine, over every `dop` process (an integer of at least 1):

```yaml
locks:
  tests: 2
```

A workflow declares which lock a node needs with `lock: <name>` ([workflow.md](workflow.md)), and `policy.yaml` says how many of it this machine fits.
A listed lock counts across runs ([Limits across runs](#limits-across-runs)).
A lock not listed under `locks` counts 1 within one `dop` process, shared by its lanes: a name such as `base` belongs to one repository.
`dop plan` shows each node's lock and its count.

## Limits across runs

`max_concurrent` of an account and the counts under `locks` describe the machine, so runs started side by side share them, also runs of different repositories.
A process holds one slot for each node it runs on a capped account, and one for each node that holds a listed lock.

```mermaid
flowchart LR
    A["dop run<br/>repository A"] -->|"holds slots"| S[("slots directory<br/>one locked file per slot")]
    B["dop run<br/>repository B"] -->|"holds slots"| S
    D["dop status"] -->|reads| S
```

- A slot is a file held by `flock` under `$XDG_STATE_HOME/dopflow/slots`, else `~/.local/state/dopflow/slots`, a directory of mode `0700`; no policy key moves it.
  Processes share slots when they see the same directory, so the runs of another user, or with another `XDG_STATE_HOME`, count apart.
- Accounts are the same when their names are equal, and so are locks, whatever policy file names them.
- With different counts in two policies, each process admits against its own count over the slots all processes hold: with 3 slots held by runs under `max_concurrent: 3`, a run under `max_concurrent: 2` starts no node until fewer than 2 are held.
- Only a process whose policy sets a count holds slots for that name.
  An account without `max_concurrent` stays unlimited, and its sessions are not counted against another policy's cap.
- A slot of a process that died is free at once, also after `SIGKILL` or a reboot: there is nothing to clean up.
  Processes the holder started do not hold it.
- Processes take no turns: a waiting one tries again about once a second, and a run with more nodes queued can take a freed slot again before another run does.
  Within one process, waiting nodes take slots in the order they came.
- A `dop` process started inside a step of a run (the step's environment sets `DOP_RUN_ID`) counts its limits within itself, because the run that started it may hold the slot it would wait for.
- When the slots directory cannot be written, `dop` warns once and counts within its process; the run goes on.
- A dopflow version without slots holds none, so its sessions are not counted.
- `stop_at` reserves nothing: each run reads the usage when it starts a session, so runs started side by side can both start a session just below the threshold.

While a node waits for a slot, the quota windows are read in worker threads, so a runner's usage probe does not stall the other lanes.

A node that waits for a slot journals the runs that hold it ([runs.md](runs.md#the-journal)), and `dop status` lists the slots in use by all runs ([runs.md](runs.md#dop-status)).

## Paths

`paths` says where dopflow keeps its runtime directories on this machine (ADR-0001 P4: the places are local, so they live here and not in a project file):

```yaml
paths:
  runs: "{repo}/.dopflow/runs"
  worktrees: "{repo}/.dopflow/worktrees"
  feedback: "{repo}/docs/evaluations/feedback.jsonl"
  findings: "{repo}/.dopflow/findings.jsonl"
  evaluations: "{repo}/docs/evaluations"
  expectations: "{checkout}/.dopflow/expectations"
  audit: "{repo}/.dopflow/audit"
  audit_checks: "{repo}/.dopflow/audit/checks"
```

- `runs`: the runs directory, where every run keeps its journal ([runs.md](runs.md#the-run-directory)) (default `{repo}/.dopflow/runs`).
- `worktrees`: the directory the `git-worktree` workspace provider creates its lanes in (default `{repo}/.dopflow/worktrees`).
- `feedback`: the feedback file `dop feedback` appends to and `dop report`, `dop compare` and `dop audit` read ([runs.md](runs.md#dop-feedback)) (default `{repo}/docs/evaluations/feedback.jsonl`).
  `--feedback` and `$DOP_FEEDBACK` win over it.
- `findings`: the residual findings triage JSONL file `dop findings` writes and reads ([runs.md](runs.md#dop-findings)) (default `{repo}/.dopflow/findings.jsonl`).
  `--output` / `-o`, a positional path argument and `$DOP_FINDINGS` win over it.
- `evaluations`: the directory the `evaluate-wave` skill keeps its reports and raw data in (default `{repo}/docs/evaluations`).
  dopflow itself writes nothing there; the skill reads the place from `dop paths`.
- `expectations`: the directory of the expectation files ([runs.md](runs.md#dop-expectations)) that `dop validate` checks, `dop expectations` reads and `dop compare --html` marks on the wave axis (default `{checkout}/.dopflow/expectations`).
- `audit`: the directory of the skill audit CSVs `dop skill-audit` reads (default `{repo}/.dopflow/audit`).
- `audit_checks`: the directory of the check files it records and reads back (default `{repo}/.dopflow/audit/checks`).

A value may contain two placeholders:

- `{repo}` is the repository's main checkout as the workspace provider names it.
  For `git-worktree` that is the parent of `git rev-parse --git-common-dir`, so the main checkout and each of its linked worktrees name the same directory.
  For a provider that names none, such as `dir`, `{repo}` is the directory `dop` runs from (`--repo` where a command has it, else the current directory).
- `{checkout}` is the root of the checkout (worktree) `dop` runs from (the nearest directory with a `.git` entry for `--repo`, else the current directory, falling back to that directory outside git).

Runtime state (`runs`, `worktrees`, and `pm`) defaults to `{repo}` and is gitignored when it lies inside the repository.
Versioned files (`expectations`) default to `{checkout}`, so each worktree reads its own branch's files.
Records (`feedback`, `findings`, `evaluations`, `audit`, `audit_checks`) sit at `{repo}` by default or at an absolute path.
`{repo}` and `{checkout}` are the only placeholders, and any other is an error.
A value may also start with `~`, or be absolute, or relative to the directory `dop` runs from.

`dop paths` prints every place resolved for the repository (`--json` as an object keyed `runs`, `worktrees`, `feedback`, `findings`, `evaluations`, `expectations`, `audit`, `audit_checks`), so a skill or script reads where the files are instead of naming them; `$DOP_FEEDBACK` and `$DOP_FINDINGS` show there as the files they replace.

With the defaults every worktree of a repository shares one runs directory, so removing a linked worktree removes no journal, and `dop audit <run>/<task>/<node>#<attempt>` still answers.
`--runs-dir` on a command wins over `paths.runs`.
Every command that reads or writes runs takes its default from `paths.runs`, and so does `dopflow-pm` unless its `pm.runs_dir` names a directory.
`dop validate` reads both keys to tell a relative path into a runtime directory ([workflow.md](workflow.md#commands-that-leave-the-worktree)).
A command reads only `paths` for this, so an invalid account or route elsewhere in the file does not stop `dop status`.

A policy without a `paths` key, or without a policy file, uses the defaults.

### Audit

`audit` configures how `dop skill-audit` reads the audit rows ([runs.md](runs.md#dop-skill-audit)):

```yaml
audit:
  renames:
    ms-variants: ms-spike-look   # old rows count under the new skill name
  exempt_categories: ["review.*", keep]   # names or fnmatch patterns that never form an open cluster
```

Both keys default to empty.
A command reads only `audit` and `paths` for this.
A policy that declares no accounts, routes or experiments is valid; a run under it routes as a run without a policy does.

Journals under an earlier runs directory stay readable: name it with `--runs-dir`.
An unfinished run that started in a linked worktree keeps its lane under that worktree's `.dopflow/worktrees`; set `paths.worktrees` back to `{repo}/.dopflow/worktrees` of that worktree until it ends, or finish such runs first.

### dop init

`dop init` sets dopflow up in a repository:

- It writes a starter `workflow.yaml`, `prompts/` and an opt-in `yard-tui.toml` under `.dopflow/`.
  `--dir` names another directory, and `--workflow`, `--prompts-dir` and `--yard-tui` place each of them on its own; `--no-yard-tui` leaves the manifest out.
  The manifest's `cwd` names the repository relative to the manifest.
- It asks for `paths.runs`, `paths.worktrees`, `paths.feedback`, `paths.findings`, `paths.evaluations`, `paths.expectations`, `paths.audit` and `paths.audit_checks` with their current values as the defaults, and writes the answers to the policy (`--policy`, else `$DOP_POLICY`, else `~/.config/dop/policy.yaml`), creating the file when missing.
  `--runs-dir`, `--worktrees-dir`, `--feedback-file`, `--findings-file`, `--evaluations-dir`, `--expectations-dir`, `--audit-dir` and `--audit-checks-dir` answer one question each, and `--yes` takes the defaults for the rest.
  The answers are written as given, with `{repo}` and `{checkout}` unexpanded, because the policy is one file for every repository on the machine.
  The edit works on the file's lines: everything else in it, comments included, stays as it is, and a `paths:` written in flow style is refused.
- It adds `.dopflow/runs/` and `.dopflow/worktrees/` to the repository's `.gitignore` (each answer that lies inside the repository, as a path relative to it), never `.dopflow/` as a whole, so the other files under `.dopflow/` can be committed.
  A `.gitignore` that already ignores `.dopflow/` whole stays as it is and `dop init` warns that git ignores the scaffold.
- It validates the written workflow.

`dop init` refuses to overwrite an existing scaffold file, lists them, and writes nothing, policy and `.gitignore` included, unless `--force` is given.
`--dry-run` prints what it would create, overwrite and change, and writes nothing.

## Notifiers

`notifiers: [<name>, …]` names notifiers registered under the entry_points group `dopflow.notifiers`; each is built without arguments and receives the events below in the order they happen.
The core sends them and reports nowhere itself: a notifier turns them into messages.
A round is a wave run.
While a notifier receives an event, the environment variable `DOP_RUNS_DIR` holds the absolute runs directory the run writes its journals to, whether `paths.runs`, `--policy` or `--runs-dir` set it.

- `RoundStarted` when the wave run starts, with its units.
- `VerifyResults` when a run ends, with the criteria its review checked and the findings left open.
- `UnitEnded` when a unit ends, with the run's report data; a run outside a wave sends it too, with no round.
- `RoundEnded` when the wave run ends, with the wave run's report data.
- `RunLanded` when a run landed, on its base or, for a unit of a round (`round_id` set), on the wave lane, with its review findings anchored to the landed commit: a finding whose line lies outside the hunks between the lane's tip and the landed file moves by the hunks' offset, and one inside a changed hunk becomes a finding of its file (no `line`) marked `changed_during_landing: true`.
  A finding whose file git cannot diff (a path outside the repository) stays as it is.

A notifier that raises is journaled as `notifier_failed` and never fails the run or the round.
An unknown name fails validation naming the installed notifiers.
`pr-live` keeps a live section of a wave run in the wave's pull request ([Live pull request section](pr-live.md)).

## Enforcement

A node's access level ([workflow.md](workflow.md)) is enforced only where this machine's policy.yaml asks for it.

### Sandbox

`enforcement: {sandbox: <provider>}` selects a sandbox provider registered under the entry_points group `dopflow.sandboxes`.
A provider's `enforces(access)` says which levels it confines, and `wrap(argv, access=, cwd=)` returns the confined argv.
`dop run` wraps each exec command and agent session process of a node whose level the provider enforces.
A harness adapter without `applies_sandbox` fails such a node instead of running it unconfined.
`none`, the default and the only built-in name, enforces nothing and changes nothing in the environment.
An unknown name fails validation naming the installed providers.
`dop plan` prints the selected sandbox and, per node, `<access>: <provider>` or `<access>: not enforced`.

### Credential isolation

`enforcement: {isolate_credentials: true}` (default off) runs every node below `lane-push` without push credentials in its environment.
That covers agent sessions and exec nodes alike, since the gate runs tests an agent wrote.
Such a node lacks the variables in `credential_variables` (default `SSH_AUTH_SOCK`, `SSH_ASKPASS`, `GIT_ASKPASS`, `GH_TOKEN`, `GITHUB_TOKEN`).
git's credential helpers are disabled for it through `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n` and `GIT_CONFIG_PARAMETERS` (`credential.helper` set empty), so no git config file is written.
A push from such a node fails at the remote for lack of credentials, not because a command was recognised.
`lane-push` nodes keep their credentials.
So with isolation on, an exec node that needs them (a private dependency fetched by `uv` or npm, a `gh` call) declares `lane-push`.
A harness adapter without `withholds_credentials` fails an isolated node instead of running it with credentials.

This only changes the environment, so it stops accidental pushes, not a determined session.
Without a sandbox, a session can turn a configured helper back on (`env -u GIT_CONFIG_COUNT git push`, `git -c credential.helper=… push`).
It can reach credentials stored in files or keyrings (`~/.git-credentials`, gh's stored token, an unencrypted SSH key), or call `gh` directly.
Server-side branch protection remains the guarantee for the main branch.
`dop plan` says so next to `isolate_credentials=on|off` and marks isolated nodes `push credentials withheld from env`.
Regexes over commands and client-side git hooks are no boundary, and no provider is built on them.

### Disposable checkout for read-only nodes

`enforcement: {read_only: disposable-checkout}` (default `lane`) runs every `read-only` exec and agent node in a throwaway checkout of its lane instead of the lane.
The workspace provider snapshots the lane (a create-only `refs/dop/snapshots/*` commit of tracked and untracked work).
It checks out a detached worktree of the lane's HEAD in a temporary directory and fills its working tree from the snapshot.
So `git status` and `git diff <base>` there show the lane's change, untracked files included; ignored files such as a venv are not copied.
Whatever the node writes stays in the copy, which is removed after the attempt, failed or not.
Declared outputs still arrive through `DOP_OUTPUT_DIR` or stdout.
This needs no OS sandbox, but a node can still write outside its checkout (the run directory, the shared git object store, other paths).
A workspace provider without `checkout_copy` fails such a node instead of running it in the lane.
`dop plan` prints `read_only=lane|disposable-checkout` and marks those nodes `disposable checkout`.
When the workspace provider makes no copies, it marks them `disposable checkout unsupported by workspace '<name>': node fails`.
Their `node_started` journal event carries `checkout: disposable`.
