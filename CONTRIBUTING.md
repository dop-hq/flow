# Contributing to dopflow

Thank you for contributing to `dopflow`. Read [AGENTS.md](https://github.com/dop-hq/flow/blob/main/AGENTS.md) and the architectural premises in [ADR-0001](https://github.com/dop-hq/flow/blob/main/docs/adr/0001-architecture.md) (P1–P6 and the four-question test) before making changes.

## Setup

`dopflow` requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync
```

The repository is a uv workspace: `uv sync` installs `dopflow` and the eight adapter and plugin distributions under `packages/` (`dopflow-claude`, `dopflow-agy`, `dopflow-yaml`, `dopflow-backlog-md`, `dopflow-git-worktree`, `dopflow-dir`, `dopflow-pm`, `dopflow-pr-live`, each with its own `pyproject.toml`, tests and fixtures) in editable mode.
`uv run pytest` runs the core tests (against fake providers) and all eight package suites, including the contract test kits.

Verify your environment with a static workflow check:

```bash
uv run dop validate dopflow.yaml --policy examples/policy.yaml
```

## Checks

Work test-first: add a failing test for the missing behaviour, then implement the change that makes it pass.

`uv run pytest` runs the suite in parallel on four workers (`addopts` in `pyproject.toml`): a fixed number, so that several checkouts can test on one machine at once.
Add `-n0` to run one test in one process, such as to read its output or to use a debugger.
A test therefore holds under load and beside any other test:

- It never waits a fixed time for a state. It waits for the journal event that shows the state, or for another observable fact, with an upper bound that fails: `until`, `journaled` and `cancel_when` in `tests/waits.py`. A fake that must act after something else waits the same way, and a test that needs sessions to overlap holds them until they do (`together` of the fake harnesses).
- It reads only the repo's tracked files and never the host's config, usage or environment: a lane holds tracked files only, and the base checkout may hold the operator's untracked files and live state. List shipped files with `tracked("examples/*.yaml")` from `tests/tracked_files.py` instead of a glob or your own `git ls-files`, and rely on the autouse fixtures `_no_user_policy` in `tests/conftest.py` and `_no_live_usage` in the root `conftest.py`, and on `_no_user_policy` with `_no_live_claude_usage` or `_no_live_agy_usage` in each adapter's `tests/conftest.py`; extend them for new host state. The root `conftest.py` also drops every `DOP_*` variable the caller of the suite has set, such as a dopflow run that starts it, so a test sets the ones it needs.
- It starts no real harness CLI. The root `conftest.py` puts stubs of `claude` and `agy` ahead on `PATH` and fails the test that starts one; a test whose `dop` subprocess asks an adapter for its quota takes the `offline_harness_clis` fixture.

A test of units that run at once in a pool compares sets or sorted lists, never the order they end in: a pool collects ended unit runs as they finish, and the `pool_order` fixture in `tests/conftest.py` runs such a test with concurrent units ending both forward and reversed.
A pool test whose pool never runs two units at once cannot differ between the two, so it is marked `@pytest.mark.order_free` and runs once; it fails when two units do run at once.

Run the test suite, the linter, the type checker and the strict docs build before opening a pull request; the lane gate in `dopflow.yaml` runs the same checks:

```bash
uv run pytest -q && uv run ruff check conftest.py src tests packages examples && uv run mypy && uv run --group docs zensical build --strict
```

The type checker is mypy in strict mode over `src/` (configured under `[tool.mypy]` in `pyproject.toml`): plugin authors build against dopflow's types. mypy is the reference checker for Python typing and installs as a plain Python package in the dev group, so the gate stays one `uv run` with no Node runtime (which pyright needs).

## Documentation

Code comments, docs, prompts and ADRs are written in English and in the present tense (see [AGENTS.md](https://github.com/dop-hq/flow/blob/main/AGENTS.md)).
Where a change is documented, the page style, diagrams and links follow [Writing the docs](https://github.com/dop-hq/flow/blob/main/docs/contributing/documentation.md).

The docs build into a site with [Zensical](https://zensical.org) from `docs/` and `zensical.toml`; its tools sit in the `docs` dependency group:

```bash
uv run --group docs zensical serve            # preview at http://localhost:8000
uv run --group docs zensical build --strict   # check: fails on a broken page link or anchor
```

`docs/reference/cli.md` and `docs/reference/format.md` are generated: after a change to a command's help or to a workflow or policy model, run `uv run python scripts/gen_reference.py` and commit the result; never edit them by hand.
The built site goes to `site/`, which git ignores.

## Commit form

Release notes are generated from commit messages, so every commit follows this structure:

1. **Subject:** one line, imperative mood, at most 72 characters, no trailing period, and no task ID in the subject.
2. **Blank line**, then the **body**:
   - State what changed (named by what the code does now, not by a task or PR number), why it changed, and what it means for existing runs, journals, workflows or configs (migration steps, renamed keys, or noting explicitly when nothing needs migrating).
   - Write each paragraph as a single **unwrapped** line without hard line breaks; separate paragraphs with a blank line. Use plain text, without markdown headings.
3. **Blank line**, then optional **trailers** (`Key: value`), such as `Task: TASK-0123`, `Fixes: #42`, or `Breaking-Change: ...`. Automated dopflow runs attach one `Dopflow: <task id> | <run id> | <joke>` trailer.

Example:

```text
Add dop close to mark unfinished runs closed

`dop close <run-id>` appends a `run_closed` event to an unfinished run's journal so `dop run` and `dop resume` skip it while keeping its lane and journal intact.

Previously there was no way to stop an interrupted run from being resumed automatically.

Existing journals, runs and configs need no migration.

Fixes: #42
```

## Proposing a change

- **Bug fixes and small improvements:** open a pull request directly using the pull request template, with tests and passing checks.
- **New features or format/API changes:** open an issue first to discuss the design and check it against [ADR-0001](https://github.com/dop-hq/flow/blob/main/docs/adr/0001-architecture.md) (P1–P6 and the four-question test).
- **Premise changes:** any change that breaks or amends a premise in ADR-0001 requires a new ADR under `docs/adr/`.

## Versioning

`dopflow` follows semantic versioning and is currently in `0.x`:

- During `0.x`, a **minor** version (`0.y.0`) may break the workflow, policy or journal format and the provisional plugin API (`src/dopflow/plugin.py` and what it exports). Every such breaking change must include a `CHANGELOG.md` entry explaining what changed and what existing runs, journals, configs or adapters need to update.
- **Patch** versions (`0.x.z`) contain backwards-compatible fixes and documentation updates.
