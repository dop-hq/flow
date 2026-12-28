## Summary

<!-- Describe what changed and why. -->

## Related issue

<!-- Link any related issue, e.g. Fixes #123. -->

## Premises and migration impact

- **ADR-0001 check:** Does this change uphold premises P1–P6 and the four-question test in `docs/adr/0001-architecture.md`? If it amends a premise, link the new ADR.
- **Migration impact:** State what this means for existing runs, journals, workflows, policies or adapters (or that nothing needs migrating).

## Checklist

- [ ] Tests cover the new or changed behaviour
- [ ] `uv run pytest -q && uv run ruff check conftest.py src tests packages examples && uv run mypy` passes
- [ ] Commit messages follow [CONTRIBUTING.md](CONTRIBUTING.md#commit-form) (subject, unwrapped body lines, trailers)
- [ ] If this breaks the format or provisional plugin API in `0.x`, a `CHANGELOG.md` entry is included
