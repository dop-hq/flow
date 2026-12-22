from __future__ import annotations

from pathlib import Path

import pytest
from tracked_files import tracked
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.json_schema import SCHEMA_NAMES, json_schema, render_schema, schema_url

ROOT = Path(__file__).resolve().parent.parent
PUBLISHED = ROOT / "docs" / "schemas" / "v1"


@pytest.mark.parametrize("name", SCHEMA_NAMES)
def test_dop_schema_prints_the_generated_schema(name: str) -> None:
    result = CliRunner().invoke(app, ["schema", name])
    assert result.exit_code == 0
    assert result.output == render_schema(name)


def test_dop_schema_rejects_an_unknown_name() -> None:
    assert CliRunner().invoke(app, ["schema", "bogus"]).exit_code == 2


@pytest.mark.parametrize("name", SCHEMA_NAMES)
def test_committed_schema_matches_the_models(name: str) -> None:
    committed = (PUBLISHED / f"{name}.schema.json").read_text(encoding="utf-8")
    assert committed == render_schema(name), f"regenerate with: uv run dop schema {name} > docs/schemas/v1/{name}.schema.json"


@pytest.mark.parametrize(("example", "name"), [("build.yaml", "workflow"), ("policy.yaml", "policy")])
def test_examples_reference_the_published_schema(example: str, name: str) -> None:
    first = (ROOT / "examples" / example).read_text(encoding="utf-8").splitlines()[0]
    assert first == f"# yaml-language-server: $schema={schema_url(name)}"


def _accepted_files() -> list[tuple[str, Path]]:
    files = [("workflow", p) for p in tracked("examples/*.yaml") if p.name not in {"policy.yaml", "tasks.yaml"}]
    files += [("workflow", ROOT / "src" / "dopflow" / "starter" / "workflow.yaml"), ("workflow", ROOT / "dopflow.yaml")]
    files.append(("policy", ROOT / "examples" / "policy.yaml"))
    return files


@pytest.mark.parametrize(("name", "path"), _accepted_files(), ids=lambda v: v.name if isinstance(v, Path) else v)
def test_schema_accepts_files_the_models_accept(name: str, path: Path) -> None:
    import jsonschema
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    errors = sorted(
        jsonschema.Draft202012Validator(json_schema(name)).iter_errors(data), key=lambda e: list(e.absolute_path)
    )
    assert not errors, [f"{list(e.absolute_path)}: {e.message[:120]}" for e in errors]
