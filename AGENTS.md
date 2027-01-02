# dopflow

- **Premises:** before designing or changing engine, adapter, schema or CLI behaviour, check the change against the premises in [ADR-0001](docs/adr/0001-architecture.md) (P1–P6 and the four-question test). A change that breaks a premise needs a new ADR.
- **Policy and CLI:** every setting in `policy.yaml` that governs a run must also be reachable through a CLI override on `dop run`, `dop resume` and `dop plan`, so a single run can change it without editing the policy file.
- **Language:** docs, ADRs, task text and code comments are written in English.
- **Present tense:** code, comments, tests, prompts and docs describe dopflow as it is. Name a behaviour by what it does, not by the task that introduced it. What changed, why, and what it means for existing runs, journals or configs goes into the commit message body: release notes are generated from commit messages. ADRs and the board are records and keep their history.
- **Board:** the task board is configured via your workflow's task provider (`tasks.options.board`). Run `backlog` commands with `BACKLOG_CWD=<board path> backlog …` so an ambient `BACKLOG_CWD` never redirects writes to the wrong board.
- **Docs:** before changing behaviour a reference page describes, or any page under `docs/`, README or a docstring in `plugin.py` / `protocols.py` / `harnesses/base.py`, read [docs/contributing/documentation.md](docs/contributing/documentation.md).
- **Checks and commits:** see [CONTRIBUTING.md](CONTRIBUTING.md) for setup, test/lint/type checks (`uv run pytest -q && uv run ruff check conftest.py src tests packages examples && uv run mypy && uv run --group docs zensical build --strict`), commit message format, and versioning rules; keep PR CI green.
