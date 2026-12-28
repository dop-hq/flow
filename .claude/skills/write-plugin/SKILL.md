---
name: write-plugin
description: Write a dopflow plugin: a notifier, task provider, workspace provider, runner adapter or sandbox provider, packaged as a distribution that registers entry points. Use it when asked to add, extend or review a plugin, adapter or notifier for dopflow.
---

# Write a dopflow plugin

Copy `examples/plugin/` (the reference plugin) and read `docs/recipes/writing-a-plugin.md` first.
Read `docs/adr/0001-architecture.md`: a plugin plugs into a socket and never reaches into the core (P1–P6).

## Steps

1. **Pick the socket.** Notifier (`dopflow.notifiers`), task provider (`dopflow.task_providers`), workspace provider (`dopflow.workspace_providers`), runner adapter (`dopflow.harnesses`) or sandbox provider (`dopflow.sandboxes`). Read its protocol on `docs/reference/api.md`.
2. **Import `dopflow.plugin` only.** `from dopflow.<other module>` is private API. `dopflow.testing` is allowed in tests.
3. **Write the failing test first.** For a task provider, workspace provider or runner adapter, parametrize the contract kit (`TASK_PROVIDER_CONTRACT_CHECKS`, `WORKSPACE_PROVIDER_CONTRACT_CHECKS`, `CONTRACT_CHECKS`). Add a test that the entry point resolves to the class and one that runs a small exec-only workflow on the plugin through `dop run`.
4. **Write the class.** Set `name` and `contract_version` as a string literal (for example `"4.10"`), never the imported `CONTRACT_VERSION`; build it the way its socket says (a notifier without arguments, a task provider through `from_workflow`, a workspace provider through `from_repo`). List the optional methods you implement in `capabilities`. A notifier returns fast and raises on failure, since dopflow journals that and goes on.
5. **Register it** under its group in `[project.entry-points."<group>"]` and depend on `dopflow>=0.1,<0.2`.
6. **Check.** `uv run pytest -q && uv run ruff check conftest.py src tests packages examples && uv run mypy`; the plugin's own source passes `mypy --strict`.
