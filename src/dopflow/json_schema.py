"""JSON Schema of the workflow and policy formats, generated from the pydantic models."""

from __future__ import annotations

import json
from typing import Any

from dopflow.schema import PolicySpec, WorkflowSpec

SCHEMA_BASE_URL = "https://dop-hq.github.io/flow/schemas/v1"
"""Where the docs site publishes the schemas; `v1` is the `version` key of both formats."""

_MODELS: dict[str, type[WorkflowSpec | PolicySpec]] = {
    "workflow": WorkflowSpec,
    "policy": PolicySpec,
}

SCHEMA_NAMES = tuple(_MODELS)


def schema_url(name: str) -> str:
    """Return the published URL of the schema called `name`."""
    return f"{SCHEMA_BASE_URL}/{name}.schema.json"


def json_schema(name: str) -> dict[str, Any]:
    """Return the JSON Schema of `workflow` or `policy`.

    Args:
        name: `workflow` or `policy`.

    Raises:
        KeyError: `name` is neither.
    """
    schema = _MODELS[name].model_json_schema()
    _add_shorthands(name, schema)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": schema_url(name),
        **schema,
    }


def render_schema(name: str) -> str:
    """Return the schema as the text `dop schema` prints and the docs publish."""
    return json.dumps(json_schema(name), indent=2, ensure_ascii=False) + "\n"


def _add_shorthands(name: str, schema: dict[str, Any]) -> None:
    """Add the input forms the models read through `before` validators to the schema.

    A pydantic JSON Schema describes the validated shape, so it would reject the shorthands a
    file may use: an `outputs` entry written as a mapping, a flow written as `{description, steps}`,
    a workflow that `extends` another and a route written as a list of accounts.
    """
    if name == "workflow":
        from dopflow.schema import OutputDecl

        # `extends` is consumed before the models see the file
        schema["properties"] = {
            "extends": {
                "type": "string",
                "description": (
                    "The workflow file this one is merged over, relative to this file; mappings merge key by key "
                    "and every other value replaces the base's. Environment variables are expanded."
                ),
            },
            **schema["properties"],
        }

        defs = schema.setdefault("$defs", {})
        decl = OutputDecl.model_json_schema(ref_template="#/$defs/{model}")
        defs.update(decl.pop("$defs", {}))
        defs["OutputDecl"] = decl
        outputs = defs["ModuleSpec"]["properties"]["outputs"]
        outputs["items"] = {"anyOf": [outputs["items"], {"$ref": "#/$defs/OutputDecl"}]}
        flows = schema["properties"]["flows"]
        steps = flows["additionalProperties"]
        flows["additionalProperties"] = {
            "anyOf": [
                steps,
                {
                    "type": "object",
                    "properties": {"description": {"type": "string"}, "steps": steps},
                    "additionalProperties": False,
                },
            ]
        }
        schema["if"] = {"required": ["extends"]}
        schema["else"] = _take_required_of_mappings(schema)
    else:
        routes = schema["properties"]["routes"]["additionalProperties"]
        schema["properties"]["routes"]["additionalProperties"] = {
            "anyOf": [routes, {"type": "array", "items": {"type": "string"}}]
        }
        after = schema["$defs"]["RouteSpec"]["properties"]["after"]["additionalProperties"]
        schema["$defs"]["RouteSpec"]["properties"]["after"]["additionalProperties"] = {
            "anyOf": [after, {"type": "array", "items": {"type": "string"}}]
        }


def _take_required_of_mappings(schema: dict[str, Any]) -> dict[str, Any]:
    """Remove the required keys of every mapping of the workflow schema that a file reaches through
    mappings only, and return the subschema that requires them.

    A file with `extends` merges such a mapping key by key with its base's, so it states only the
    keys that differ. A list replaces the base's, so what it holds keeps its required keys.
    """
    defs = schema["$defs"]
    module = defs["ModuleSpec"]
    transitions = defs["TaskTransitions"]["properties"]
    to = {"required": defs["TaskTransition"].pop("required")}
    codes = {"required": defs["RetryOnExit"].pop("required")}
    module_keys = {"required": module.pop("required"), "properties": {"retry_on_exit": codes}}
    return {
        "required": schema.pop("required"),
        "properties": {
            "modules": {"additionalProperties": module_keys},
            "flows": {"additionalProperties": {"if": {"type": "object"}, "then": {"required": ["steps"]}}},
            "tasks": {"properties": {"transitions": {"properties": dict.fromkeys(transitions, to)}}},
        },
    }
