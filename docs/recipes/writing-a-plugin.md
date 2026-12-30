# Writing a plugin

A plugin is a Python distribution that registers one or more classes under a dopflow entry-point group.
The reference plugin in `examples/plugin/` (distribution `dopflow-example-plugin`) registers a notifier and a task provider; copy it to start your own.
This page walks through it.
The protocols themselves are on the [plugin API](../reference/api.md) page.

## The sockets

| Group | You write | Selected by |
|---|---|---|
| `dopflow.notifiers` | a `Notifier` | `notifiers` in `policy.yaml` |
| `dopflow.task_providers` | a `TaskProvider` with `from_workflow` | `tasks.provider` in the workflow |
| `dopflow.workspace_providers` | a `WorkspaceProvider` with `from_repo` | the repository kind |
| `dopflow.harnesses` | a `RunnerAdapter` | an account's `harness` in `policy.yaml` |
| `dopflow.sandboxes` | a `SandboxProvider` | the policy's sandbox settings |

The reference plugin covers the first two.
The other three follow the same steps: a class, a `contract_version`, an entry point, and the contract test kit.

## Layout

```text
examples/plugin/
  pyproject.toml
  src/dopflow_example_plugin/notifier.py
  src/dopflow_example_plugin/provider.py
  tests/test_example_plugin.py
```

## Steps

1. Import dopflow only through `dopflow.plugin`.
   Every other module of `dopflow` is private and may change in any release.
   Done when `grep -rn "from dopflow" src` shows `dopflow.plugin` and nothing else.
2. Write the class.
   It sets `name` and `contract_version` as a string literal such as `"4.17"`, never `CONTRACT_VERSION`; dopflow refuses a class built against another major version or a newer minor version when it loads it.
   Importing `CONTRACT_VERSION` defeats the check because the value comes from the installed core at run time and always matches it, so an old plugin loads after a breaking change and fails during the run.
   The notifier is built without arguments, so `LogNotifier` reads its options from the environment (`DOP_EXAMPLE_LOG`), and `notify` only appends one JSON line, because it blocks every lane while it runs.
   The task provider is built through `from_workflow(wf, *, workflow_path, tasks_path, repo)` and stores canonical statuses, so it needs no `StatusRule`.
   Done when the class satisfies its protocol under `mypy --strict`.
3. Register the class under its group in `pyproject.toml`.
   The entry-point name is the name users write in the workflow or the policy.
   Done when `importlib.metadata.entry_points(group=...)` lists it after the install.

   ```toml
   [project.entry-points."dopflow.notifiers"]
   example-log = "dopflow_example_plugin.notifier:LogNotifier"

   [project.entry-points."dopflow.task_providers"]
   example-json = "dopflow_example_plugin.provider:JsonTaskProvider"
   ```

4. Declare the optional parts in `capabilities`.
   `JsonTaskProvider` declares `can_sync` and defines `sync`; it declares no `can_create`, so dopflow never calls `create_task`.
   Done when each capability names a method the class defines.
5. Run the contract kit from `dopflow.testing` against the provider.
   `TASK_PROVIDER_CONTRACT_CHECKS`, `WORKSPACE_PROVIDER_CONTRACT_CHECKS` and `CONTRACT_CHECKS` (runner adapters) are parametrized with a case that builds your class.
   Done when every check passes.
6. Run a workflow on the plugin.
   The reference test writes a `tasks.json` board, a one-module workflow with `tasks.provider: example-json` and a policy with `notifiers: [example-log]`, runs `dop run`, and asserts that the board moved to `done` and the log holds `verify_results` and `unit_ended`.
   Done when the run succeeds and the plugin's effect is visible.
7. Add the package to the workspace and to CI.
   In this repository `examples/plugin` is a uv workspace member, its tests are in `testpaths`, and CI runs them with the rest.
   Done when `uv run pytest -q` runs the plugin's tests.

## Use it

```bash
uv pip install ./examples/plugin
dop run workflow.yaml --policy policy.yaml
```

```yaml
# policy.yaml
version: 1
notifiers: [example-log]
```

```yaml
# workflow.yaml
tasks:
  provider: example-json
```

`dop plan` lists the loaded plugins with their contract versions.
An agent writing a plugin follows the `write-plugin` skill in `.claude/skills/write-plugin/`.
