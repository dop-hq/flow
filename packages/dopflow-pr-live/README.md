# dopflow-pr-live

A `dopflow.notifiers` plugin (`pr-live`) that keeps one marked live section of a wave run in the body of the wave's pull request.
The core holds no pull request or forge type; this package talks to the forge command (`gh` by default) only.

See [the reference page](https://github.com/dop-hq/flow/blob/main/docs/reference/pr-live.md) for the markers, options and an example policy.
