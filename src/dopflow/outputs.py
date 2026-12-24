"""Declared outputs delivered as files under DOP_OUTPUT_DIR.

For each attempt of a node that declares outputs, the engine creates an empty directory
under the run directory (outside the worktree) and writes `declared.json` into it: the
declared keys, whether each is optional, and a JSON schema for each (with its `enum`, when the
module declares one, and the `TaskSpec` list of an output a `file-tasks` step reads, with its
`shape`). The session writes
each output as `<key>.json`, either directly or with `dop output <key> <json>` (`--text` for plain text), which
checks the key and the value at once so the agent can correct it within the session.
At session end the engine reads the files and validates them with the same `validate_value`;
the engine stays the only judge (ADR-0001 P1, P3).

`task.park` (`PARK_KEY`) is always optional. A session that delivers it parks its task: the
engine ends the run with the task event `parked`, so the module's other required outputs may be
missing then.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from dopflow.protocols import Criterion, Finding, TaskPark, TaskSpec, Verdict
from dopflow.unit_plan import PLAN_KEY, PlanRefused, UnitPlan, parse_plan

OUTPUT_DIR_ENV = "DOP_OUTPUT_DIR"
DECLARED_FILE = "declared.json"

PARK_KEY = "task.park"
"""The declared output that parks the task: `{reason, kind}` (`TaskPark`)."""

DEPRECATED_OUTPUTS: dict[str, str] = {"review.has_fix_leaves": "review.has_fix_tasks"}
"""Direct outputs under an older name: a module may still declare and a workflow still read the
old key, which carries the new key's value, with a deprecation warning."""

TASK_DRAFTS = "task-drafts"
"""The shape of an output a `file-tasks` step reads (`from:`): a list of `TaskSpec`, each draft's
dependency indices naming an earlier draft of the list."""

_FINDINGS = TypeAdapter(list[Finding])
_VERDICTS = TypeAdapter(list[Verdict])
_DRAFTS = TypeAdapter(list[TaskSpec])
_CRITERIA = TypeAdapter(list[Criterion])


class OutputError(ValueError):
    """A declared node output is missing or invalid (ADR-0001 P3); a missing optional output is no
    error (ADR-0003)."""


def is_findings_key(key: str) -> bool:
    """A declared output named `<module>.findings` holds a `list[Finding]`."""
    return key.endswith(".findings")


def verdict_text(outputs: dict[str, Any]) -> str | None:
    """The word a step's output `<module>.verdict` holds, such as `pass`; None without one or for a longer text."""
    found = next((v for k, v in outputs.items() if k.endswith(".verdict") and isinstance(v, str)), "").strip()
    return found if found and len(found) <= 24 and "\n" not in found else None


def summary_text(outputs: dict[str, Any]) -> str | None:
    """What a step's outputs `<module>.summary` say; None without any."""
    found = [v.strip() for k, v in outputs.items() if k.endswith(".summary") and isinstance(v, str) and v.strip()]
    return "\n\n".join(found) or None


def is_verdicts_key(key: str) -> bool:
    """A declared output named `<module>.verdicts` holds a `list[Verdict]`: what the node says it
    did with the findings that sent it back. It is always optional and never steers."""
    return key.endswith(".verdicts")


def output_aliases(key: str) -> list[str]:
    """`key` and every name the context also reads it under: a deprecated output carries its new
    name's value, and the new name carries the deprecated one's (`DEPRECATED_OUTPUTS`)."""
    return [
        key,
        *(new for old, new in DEPRECATED_OUTPUTS.items() if old == key),
        *(old for old, new in DEPRECATED_OUTPUTS.items() if new == key),
    ]


def has_typed_shape(key: str) -> bool:
    """Whether the engine fixes the shape of output `key` (findings, verdicts, criteria, commit
    message, park, unit packages)."""
    return bool(output_schema(key))


def output_schema(key: str, enum: Sequence[str] | None = None, shape: str | None = None) -> dict[str, Any]:
    """JSON schema of one declared output; any JSON value unless the key has a typed shape, the
    module declares an `enum`, the closed set of strings it takes, or the workflow gives it a
    `shape` (`TASK_DRAFTS`)."""
    if shape == TASK_DRAFTS:
        return _DRAFTS.json_schema()
    if enum:
        return {"type": "string", "enum": list(enum)}
    if is_findings_key(key):
        return _FINDINGS.json_schema()
    if is_verdicts_key(key):
        return _VERDICTS.json_schema()
    if key == "review.criteria":
        return _CRITERIA.json_schema()
    if key == "commit.message":
        return {"type": "string", "minLength": 1}
    if key == PARK_KEY:
        return TaskPark.model_json_schema()
    if key == PLAN_KEY:
        return UnitPlan.model_json_schema()
    return {}


def validate_value(key: str, value: Any, enum: Sequence[str] | None = None, shape: str | None = None) -> Any:
    """Validate one output value and return its normalized form; raise `OutputError`. With `enum`,
    the value must be one of its strings; with `shape` `TASK_DRAFTS`, a list of task drafts."""
    if shape == TASK_DRAFTS:
        return validate_drafts(key, value)
    if enum and (not isinstance(value, str) or value not in enum):
        raise OutputError(f"invalid output {key}: {json.dumps(value)} is not one of: {', '.join(enum)}")
    if is_findings_key(key):
        if not isinstance(value, list):
            raise OutputError(f"invalid output {key}: not a list")
        try:
            return [Finding.model_validate(i).model_dump() for i in value]
        except ValidationError as exc:
            raise OutputError(f"invalid output {key}: {exc.errors()[0]['msg']}") from exc
    if is_verdicts_key(key):
        if not isinstance(value, list):
            raise OutputError(f"invalid output {key}: not a list")
        try:
            return [Verdict.model_validate(i).model_dump(exclude_none=True) for i in value]
        except ValidationError as exc:
            raise OutputError(f"invalid output {key}: {exc.errors()[0]['msg']}") from exc
    if key == "review.criteria":
        if not isinstance(value, list):
            raise OutputError("invalid output review.criteria: not a list")
        try:
            return [Criterion.model_validate(i).model_dump(exclude_none=True) for i in value]
        except ValidationError as exc:
            raise OutputError(f"invalid output review.criteria: {exc.errors()[0]['msg']}") from exc
    if key == "commit.message":
        if not isinstance(value, str) or not value.strip():
            raise OutputError("invalid output commit.message: not a non-empty string")
        return value.strip()
    if key == PARK_KEY:
        if not isinstance(value, dict):
            raise OutputError(f"invalid output {PARK_KEY}: not an object with reason and kind")
        try:
            return TaskPark.model_validate(value).model_dump()
        except ValidationError as exc:
            err = exc.errors()[0]
            where = ".".join(str(p) for p in err["loc"])
            raise OutputError(f"invalid output {PARK_KEY}: {where}: {err['msg']}") from exc
    if key == PLAN_KEY:
        try:
            return parse_plan(value).model_dump()
        except PlanRefused as exc:
            raise OutputError(f"invalid output {exc}") from exc
    return value


def validate_drafts(key: str, value: Any) -> list[dict[str, Any]]:
    """A list of task drafts (`TaskSpec`) in normalized form; a dependency index must name an
    earlier draft of the list. Raise `OutputError`."""
    if not isinstance(value, list):
        raise OutputError(f"invalid output {key}: not a list of task drafts")
    try:
        drafts = _DRAFTS.validate_python(value)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(str(p) for p in err["loc"])
        raise OutputError(f"invalid output {key}: draft {where}: {err['msg']}") from exc
    for index, draft in enumerate(drafts):
        for dep in draft.dependencies:
            if isinstance(dep, int) and dep >= index:
                raise OutputError(
                    f"invalid output {key}: draft {index} depends on draft {dep}; "
                    f"a dependency index names an earlier draft of the list"
                )
    return [draft.model_dump() for draft in drafts]


def may_leave_out(present: Collection[str], expected: Collection[str], optional: Collection[str]) -> list[str]:
    """The keys a session may leave out: `optional`, and every key once it delivered `task.park`."""
    if PARK_KEY in expected and PARK_KEY in present:
        return list(expected)
    return list(optional)


def output_path(directory: Path, key: str) -> Path:
    return directory / f"{key}.json"


def write_declared(
    directory: Path,
    keys: list[str],
    optional: Collection[str] = (),
    enums: Mapping[str, Sequence[str]] | None = None,
    shapes: Mapping[str, str] | None = None,
) -> None:
    """Create `directory` empty but for `declared.json`; an output with a `shape` carries it beside
    its schema, so `dop output` validates it the way the engine does."""
    directory.mkdir(parents=True, exist_ok=True)
    enums, shapes = enums or {}, shapes or {}
    declared: dict[str, dict[str, Any]] = {}
    for k in keys:
        declared[k] = {"optional": k in optional, "schema": output_schema(k, enums.get(k), shapes.get(k))}
        if k in shapes:
            declared[k]["shape"] = shapes[k]
    write_atomic(directory / DECLARED_FILE, json.dumps({"outputs": declared}, indent=2))


def write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def has_output_files(directory: Path, keys: list[str]) -> bool:
    return any(output_path(directory, k).is_file() for k in keys)


def read_outputs(
    directory: Path,
    keys: list[str],
    optional: Collection[str] = (),
    enums: Mapping[str, Sequence[str]] | None = None,
    shapes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read and validate every declared output from its file; raise `OutputError`. A missing
    optional output is left out of the result."""
    out: dict[str, Any] = {}
    enums, shapes = enums or {}, shapes or {}
    optional = may_leave_out([k for k in keys if output_path(directory, k).is_file()], keys, optional)
    for key in keys:
        path = output_path(directory, key)
        if not path.is_file():
            if key in optional:
                continue
            raise OutputError(f"declared output missing: {key}")
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise OutputError(f"invalid output {key}: not JSON ({exc})") from exc
        out[key] = validate_value(key, value, enums.get(key), shapes.get(key))
    return out


def deliver(directory: Path, key: str, raw: str) -> Path:
    """The `dop output` command: check `key` against declared.json, validate, write atomically."""
    try:
        declared = json.loads((directory / DECLARED_FILE).read_text(encoding="utf-8"))["outputs"]
    except (OSError, ValueError, KeyError) as exc:
        raise OutputError(f"{directory / DECLARED_FILE} is missing or unreadable") from exc
    if key not in declared:
        raise OutputError(f"undeclared output '{key}'; declared keys: {', '.join(declared) or '(none)'}")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        schema = declared[key]["schema"]
        hint = "; for plain text, add --text" if schema.get("type", "string") == "string" else ""
        raise OutputError(
            f"value of {key} is not JSON ({exc}); expected schema: {json.dumps(schema)}{hint}"
        ) from exc
    enum = declared[key]["schema"].get("enum")
    try:
        value = validate_value(key, value, enum, declared[key].get("shape"))
    except OutputError as exc:
        raise OutputError(f"{exc}; expected schema: {json.dumps(declared[key]['schema'])}") from exc
    path = output_path(directory, key)
    write_atomic(path, json.dumps(value))
    return path
