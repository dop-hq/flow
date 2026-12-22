"""Reading a node's declared outputs from its stdout, its session text or its output files."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from dopflow.outputs import (
    OutputError,
    has_output_files,
    may_leave_out,
    read_outputs,
    validate_value,
)
from dopflow.schema import ModuleSpec

# A fence closes only on a line of its own, so a ``` quoted inside a JSON string body is not a close.
_JSON_FENCE = re.compile(
    r"```(?:json|dop-output)[ \t]*\r?\n([\s\S]*?)^```[ \t]*\r?$", re.IGNORECASE | re.MULTILINE
)


def extract_outputs(
    text: str,
    expected: list[str],
    optional: Collection[str] = (),
    enums: Mapping[str, Sequence[str]] | None = None,
    shapes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Extract the declared JSON outputs (such as `review.findings`) from node text.

    Only the last fenced JSON block is authoritative (earlier ones are quoted snippets);
    without a fence the whole text is tried. Each key in `expected` but not in `optional` must be
    present, and every present key must validate (`review.findings` as `list[Finding]`);
    otherwise `OutputError` is raised. A missing optional key is left out of the result, and so is
    every missing key once the text delivers `task.park`. With nothing expected, a parseable JSON
    object is returned as-is and `{}` otherwise.
    """
    blocks = [m.group(1).strip() for m in _JSON_FENCE.finditer(text or "")]
    blob = blocks[-1] if blocks else (text or "").strip()
    parsed: dict[str, Any] | None = None
    try:
        obj = json.loads(blob) if blob else None
    except json.JSONDecodeError:
        obj = None
    if isinstance(obj, dict):
        parsed = obj
    if not expected:
        return parsed or {}
    if parsed is None:
        required = [k for k in expected if k not in optional]
        if not required:
            return {}
        raise OutputError(f"no parseable JSON object holding declared outputs: {', '.join(required)}")
    out: dict[str, Any] = {}
    present = {k for k in expected if k in parsed or ("." in k and k.split(".", 1)[1] in parsed)}
    optional = may_leave_out(present, expected, optional)
    for key in expected:
        if key in parsed:
            out[key] = parsed[key]
        elif "." in key and key.split(".", 1)[1] in parsed:
            out[key] = parsed[key.split(".", 1)[1]]
        elif key not in optional:
            raise OutputError(f"declared output missing: {key}")
    enums, shapes = enums or {}, shapes or {}
    for key, value in out.items():
        out[key] = validate_value(key, value, enums.get(key), shapes.get(key))
    return out


def _outputs_or_error(
    text: str,
    expected: list[str],
    optional: Collection[str] = (),
    enums: Mapping[str, Sequence[str]] | None = None,
    shapes: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str | None]:
    try:
        return extract_outputs(text, expected, optional, enums, shapes), None
    except OutputError as exc:
        return {}, str(exc)


def _session_outputs(
    text: str,
    expected: list[str],
    output_dir: Path | None,
    optional: Collection[str] = (),
    enums: Mapping[str, Sequence[str]] | None = None,
    shapes: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str | None, Literal["files", "fenced"] | None]:
    """Outputs of an agent session as `(outputs, error, channel)`.

    When the output directory holds any `<key>.json`, only files count; otherwise the
    fenced JSON block in `text` delivers them. `channel` is None with nothing declared.
    """
    if not expected:
        return {}, None, None
    if output_dir is not None and has_output_files(output_dir, expected):
        try:
            return read_outputs(output_dir, expected, optional, enums, shapes), None, "files"
        except OutputError as exc:
            return {}, str(exc), "files"
    out, err = _outputs_or_error(text, expected, optional, enums, shapes)
    return out, err, "fenced"


def _absent(mod: ModuleSpec, outputs: dict[str, Any], error: str | None) -> list[str] | None:
    """The optional outputs of `mod` a session left out, for the journal (None: none, or the
    outputs failed altogether)."""
    if error is not None:
        return None
    return [k for k in mod.optional_outputs if k not in outputs] or None
