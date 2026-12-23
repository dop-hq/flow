"""Snapshot the public plugin API (`dopflow.plugin`) together with `CONTRACT_VERSION`.

`uv run python scripts/plugin_api_snapshot.py` refreshes `tests/data/plugin_api_snapshot.json`;
`--check` exits 1 when the live API or `CONTRACT_VERSION` differs from the tracked snapshot.
"""

from __future__ import annotations

import argparse
import dataclasses
import inspect
import json
import sys
import types
from pathlib import Path
from typing import Any, ForwardRef, Generic, Protocol, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic_core import PydanticUndefined

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SNAPSHOT = ROOT / "tests" / "data" / "plugin_api_snapshot.json"
REFRESH_COMMAND = "uv run python scripts/plugin_api_snapshot.py"


def _format_annotation(ann: Any) -> str:
    if ann is inspect.Signature.empty:
        return ""
    if isinstance(ann, str):
        return ann
    if isinstance(ann, ForwardRef):
        return ann.__forward_arg__
    if ann is None or ann is type(None):
        return "None"
    if ann is Ellipsis:
        return "..."
    # Python versions spell a union differently (`typing.Union[a, b]` or `a | b`): write one form
    origin, args = get_origin(ann), get_args(ann)
    if origin is Union or origin is types.UnionType:
        return " | ".join(_format_annotation(arg) for arg in args)
    if origin in (list, dict, set, frozenset, tuple) and args:
        return f"{origin.__name__}[{', '.join(_format_annotation(arg) for arg in args)}]"
    if isinstance(ann, type):
        if ann.__module__ == "builtins":
            return ann.__qualname__
        # Python 3.13 defines the `pathlib` classes in `pathlib._local`: write the public name
        module = "pathlib" if ann.__module__ == "pathlib._local" else ann.__module__
        return f"{module}.{ann.__qualname__}"
    return str(ann)


def _format_signature(fn: Any) -> str:
    prefix = "async def" if inspect.iscoroutinefunction(fn) else "def"
    sig = inspect.signature(fn)
    parts: list[str] = []
    seen_pos_only = False
    added_kw_sep = False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            seen_pos_only = True
        elif seen_pos_only:
            parts.append("/")
            seen_pos_only = False

        if param.kind is inspect.Parameter.KEYWORD_ONLY and not added_kw_sep:
            parts.append("*")
            added_kw_sep = True
        elif param.kind is inspect.Parameter.VAR_POSITIONAL:
            added_kw_sep = True

        piece = param.name
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            piece = f"*{piece}"
        elif param.kind is inspect.Parameter.VAR_KEYWORD:
            piece = f"**{piece}"
        if param.annotation is not inspect.Parameter.empty:
            piece = f"{piece}: {_format_annotation(param.annotation)}"
        if param.default is not inspect.Parameter.empty:
            piece = f"{piece} = {param.default!r}"
        parts.append(piece)

    if seen_pos_only:
        parts.append("/")

    ret = _format_annotation(sig.return_annotation)
    suffix = f" -> {ret}" if ret else ""
    return f"{prefix} ({', '.join(parts)}){suffix}"


def _field_entry(
    annotation: Any,
    *,
    required: bool,
    default: Any,
    default_factory: Any,
    metadata: list[Any],
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "required": required,
        "type": _format_annotation(annotation),
    }
    if not required:
        if default_factory is not None:
            entry["default_factory"] = getattr(default_factory, "__qualname__", repr(default_factory))
        else:
            entry["default"] = repr(default)
    if metadata:
        entry["metadata"] = [repr(item) for item in metadata]
    return entry


def _public_methods(cls: type, *, stop_at: tuple[type, ...]) -> dict[str, str]:
    methods: dict[str, str] = {}
    for base in reversed(cls.__mro__):
        if base in stop_at:
            continue
        for name, member in base.__dict__.items():
            if name.startswith("_") and name != "__call__":
                continue
            if isinstance(member, staticmethod):
                methods[name] = f"staticmethod {_format_signature(member.__func__)}"
            elif isinstance(member, classmethod):
                methods[name] = f"classmethod {_format_signature(member.__func__)}"
            elif inspect.isfunction(member):
                methods[name] = _format_signature(member)
    return dict(sorted(methods.items()))


def _snapshot_model(cls: type[BaseModel]) -> dict[str, Any]:
    cls.model_rebuild()
    fields: dict[str, Any] = {}
    for name in sorted(cls.model_fields):
        info = cls.model_fields[name]
        fields[name] = _field_entry(
            info.annotation,
            required=info.is_required(),
            default=None if info.default is PydanticUndefined else info.default,
            default_factory=info.default_factory,
            metadata=list(info.metadata),
        )
    entry: dict[str, Any] = {"kind": "model", "fields": fields}
    methods = _public_methods(cls, stop_at=(BaseModel, object))
    if methods:
        entry["methods"] = methods
    return entry


def _snapshot_dataclass(cls: type) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for f in sorted(dataclasses.fields(cls), key=lambda item: item.name):
        has_default = f.default is not dataclasses.MISSING
        has_factory = f.default_factory is not dataclasses.MISSING
        fields[f.name] = _field_entry(
            f.type,
            required=not (has_default or has_factory),
            default=f.default if has_default else None,
            default_factory=f.default_factory if has_factory else None,
            metadata=[],
        )
    entry: dict[str, Any] = {"kind": "dataclass", "fields": fields}
    methods = _public_methods(cls, stop_at=(object,))
    if methods:
        entry["methods"] = methods
    return entry


def _snapshot_protocol(cls: type) -> dict[str, Any]:
    attributes: dict[str, str] = {}
    properties: dict[str, str] = {}
    methods: dict[str, str] = {}
    skip = (Protocol, Generic, object)
    for base in reversed(cls.__mro__):
        if base in skip:
            continue
        for name, ann in inspect.get_annotations(base).items():
            if not name.startswith("_"):
                attributes[name] = _format_annotation(ann)
        for name, member in base.__dict__.items():
            if name.startswith("_") and name != "__call__":
                continue
            if isinstance(member, property):
                ret = ""
                if member.fget is not None:
                    ret = _format_annotation(inspect.signature(member.fget).return_annotation)
                properties[name] = f"property -> {ret}" if ret else "property"
            elif isinstance(member, staticmethod):
                methods[name] = f"staticmethod {_format_signature(member.__func__)}"
            elif isinstance(member, classmethod):
                methods[name] = f"classmethod {_format_signature(member.__func__)}"
            elif inspect.isfunction(member):
                methods[name] = _format_signature(member)
    return {
        "kind": "protocol",
        "attributes": dict(sorted(attributes.items())),
        "properties": dict(sorted(properties.items())),
        "methods": dict(sorted(methods.items())),
    }


def _snapshot_export(obj: Any) -> dict[str, Any]:
    if isinstance(obj, type):
        if issubclass(obj, BaseModel):
            return _snapshot_model(obj)
        if getattr(obj, "_is_protocol", False):
            return _snapshot_protocol(obj)
        if dataclasses.is_dataclass(obj):
            return _snapshot_dataclass(obj)
    if inspect.isfunction(obj):
        return {"kind": "function", "signature": _format_signature(obj)}
    if isinstance(obj, (str, int, float, bool, dict, list, tuple, set, frozenset)):
        return {"kind": "constant", "value": repr(obj)}
    return {"kind": "alias", "type": _format_annotation(obj)}


def snapshot_api() -> dict[str, Any]:
    from dopflow import plugin

    exports = {
        name: _snapshot_export(getattr(plugin, name))
        for name in sorted(plugin.__all__)
        if name != "CONTRACT_VERSION"
    }
    return {
        "contract_version": plugin.CONTRACT_VERSION,
        "exports": exports,
    }


def diff_snapshots(recorded: dict[str, Any], live: dict[str, Any]) -> list[str]:
    changes: list[str] = []
    rec_exports: dict[str, Any] = recorded.get("exports", {})
    live_exports: dict[str, Any] = live.get("exports", {})

    for name in sorted(set(rec_exports) | set(live_exports)):
        if name not in live_exports:
            changes.append(f"- {name}")
            continue
        if name not in rec_exports:
            changes.append(f"+ {name}")
            continue
        old = rec_exports[name]
        new = live_exports[name]
        if old == new:
            continue
        if old.get("kind") != new.get("kind"):
            changes.append(f"~ {name} (kind: {old.get('kind')} -> {new.get('kind')})")
            continue
        kind = new.get("kind")
        if kind in {"protocol", "model", "dataclass"}:
            sections = ("attributes", "properties", "fields", "methods")
            for section in sections:
                old_map: dict[str, Any] = old.get(section, {})
                new_map: dict[str, Any] = new.get(section, {})
                for member in sorted(set(old_map) | set(new_map)):
                    if member not in new_map:
                        changes.append(f"- {name}.{member}")
                    elif member not in old_map:
                        changes.append(f"+ {name}.{member}")
                    elif old_map[member] != new_map[member]:
                        changes.append(f"~ {name}.{member}: {old_map[member]} -> {new_map[member]}")
        else:
            changes.append(f"~ {name}: {old} -> {new}")
    return changes


def check_snapshot(recorded: dict[str, Any], live: dict[str, Any]) -> str | None:
    changes = diff_snapshots(recorded, live)
    rec_ver = recorded.get("contract_version")
    live_ver = live.get("contract_version")
    if not changes and rec_ver == live_ver:
        return None
    if changes and rec_ver == live_ver:
        lines = [
            f"Plugin API changed while CONTRACT_VERSION stayed at {live_ver}.",
            "Bump CONTRACT_VERSION in src/dopflow/protocols.py, add a CHANGELOG.md entry, and run:",
            f"  {REFRESH_COMMAND}",
            "Changed members:",
            *[f"  {line}" for line in changes],
        ]
        return "\n".join(lines)
    lines = [
        f"Plugin API snapshot is at CONTRACT_VERSION {rec_ver}, live is {live_ver}.",
        "Refresh the snapshot with:",
        f"  {REFRESH_COMMAND}",
    ]
    if changes:
        lines.append("Changed members:")
        lines.extend(f"  {line}" for line in changes)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refresh or check the dopflow.plugin API snapshot.")
    parser.add_argument("--check", action="store_true", help="Exit 1 when the snapshot is out of date.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_SNAPSHOT,
        help="Path to the snapshot JSON file.",
    )
    args = parser.parse_args(argv)
    live = snapshot_api()
    if args.check:
        if not args.output.is_file():
            print(f"Missing plugin API snapshot: {args.output}", file=sys.stderr)
            return 1
        recorded = json.loads(args.output.read_text(encoding="utf-8"))
        error = check_snapshot(recorded, live)
        if error is not None:
            print(error, file=sys.stderr)
            return 1
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(live, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
