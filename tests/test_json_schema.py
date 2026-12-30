from __future__ import annotations

import re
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


def _schema_errors(data: object) -> list[str]:
    import jsonschema

    return [e.message for e in jsonschema.Draft202012Validator(json_schema("workflow")).iter_errors(data)]


def test_schema_accepts_the_extends_example_of_the_workflow_reference() -> None:
    import yaml

    page = (ROOT / "docs" / "reference" / "workflow.md").read_text(encoding="utf-8")
    example = next(block for block in re.findall(r"```yaml\n(.*?)```", page, re.DOTALL) if block.startswith("extends:"))
    assert _schema_errors(yaml.safe_load(example)) == []


_PARTIAL = [
    {"modules": {"gate": {"cmd": "true"}}},
    {"modules": {"gate": {"retry_on_exit": {"max": 2}}}},
    {"tasks": {"transitions": {"start": {"labels": {"add": ["wip"]}}}}},
    {"flows": {"build": {"description": "The build"}}},
]


@pytest.mark.parametrize("partial", _PARTIAL, ids=["module", "retry_on_exit", "transition", "flow"])
def test_schema_requires_the_keys_of_a_mapping_only_without_extends(partial: dict[str, object]) -> None:
    whole = {"name": "w", "modules": {}, "flows": {}}

    assert _schema_errors({"extends": "base.yaml", **partial}) == []
    assert _schema_errors({**whole, **partial}) != []
