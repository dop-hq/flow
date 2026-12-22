# dopflow-pm

External PM agent companion for `dopflow` ([ADR-0009](https://github.com/dop-hq/flow/blob/main/docs/adr/0009-pm-agent.md)):

- `dopflow.notifiers` plugin (`pm`) forwarding failure, parked, exhausted-loop, and wave-completion events without blocking runs.
- Deterministic stalled-run heartbeat (`dop pm heartbeat`).
- Shared file-backed memory across Slack Socket Mode and local terminal harnesses (`claude`, `agy`).
- Class A evidence briefings and explicit `Go`-gated commands.
- Opt-in Stage 3 bounded task dispatch (`dop pm dispatch`).

## Quickstart

Run the interactive step-by-step setup wizard (covers local memory, `policy.yaml`, and Slack Socket Mode):

```bash
dop pm setup
```

## Documentation

- [PM agent setup and Slack configuration](https://github.com/dop-hq/flow/blob/main/docs/recipes/pm-agent-setup.md) — installation, `policy.yaml` reference, step-by-step Slack Socket Mode setup, CLI usage, and troubleshooting.
- [PM agent operating manual](https://github.com/dop-hq/flow/blob/main/docs/recipes/pm-agent-manual.md) — operating loop (Branches A–E), Class A evidence rules, and memory close-out.
