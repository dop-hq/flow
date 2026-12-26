"""What a workflow file holds once read: the bases its `extends` names merged under it, its
environment variables expanded, and which of those files states each key."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from dopflow.prompt_files import PLACEHOLDER

_VARIABLE = re.compile(r"\$(?:\{(?P<braced>[^}]*)\}|(?P<name>[A-Za-z_][A-Za-z0-9_]*))")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOTTED_KEY = re.compile(r"[a-z_]+(?:\.[a-z_]+)+")


class WorkflowFileError(ValueError):
    """A workflow that cannot be read from its files, or whose merged content is invalid; the
    message names the file."""


@dataclass(frozen=True)
class WorkflowLayer:
    """One file of a workflow with `extends`: its path and its mapping without `extends`, with
    variables expanded and the board path absolute."""

    path: Path
    data: dict[Any, Any]


@dataclass(frozen=True)
class WorkflowDocument:
    """A workflow as read: `data` is what the spec is validated from, `source` the text a run
    journals. `layers` are the file and the bases it extends, nearest first; empty without `extends`."""

    data: dict[Any, Any]
    source: bytes
    layers: tuple[WorkflowLayer, ...] = ()

    @property
    def bases(self) -> tuple[Path, ...]:
        return tuple(layer.path for layer in self.layers[1:])


def read_document(path: Path) -> WorkflowDocument:
    """Read the workflow file `path`, following `extends` through its bases.

    Mappings merge key by key, and every other value, lists included, replaces the base's.
    Environment variables are expanded in `extends`, `tasks.options.board` and prompt paths.
    In a workflow with `extends`, a relative board path is made absolute from the file that
    states it. `source` is the file's own bytes unless a base or a variable changes what it holds.

    Raises:
        OSError: `path` cannot be read.
        yaml.YAMLError: `path` is no YAML.
        TypeError: `path` holds no YAML mapping.
        WorkflowFileError: a base is missing or unreadable, `extends` forms a cycle, or a variable
            is unset.
    """
    raw = path.read_bytes()
    data = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"{path}: expected a YAML mapping")
    if "extends" not in data:
        expanded = _expanded(data, path, absolute_board=False)
        return WorkflowDocument(data=expanded, source=raw if expanded == data else _dump(expanded))

    layers: list[WorkflowLayer] = []
    seen: list[Path] = []
    # resolved, as the bases and the journaled path are: every spelling reads the same workflow
    current = path.resolve()
    while True:
        seen.append(current)
        expanded = _expanded(data, current, absolute_board=True)
        layers.append(WorkflowLayer(current, {k: v for k, v in expanded.items() if k != "extends"}))
        if "extends" not in data:
            break
        current = _base_of(data["extends"], current, seen)
        data = _read_base(current)

    merged = layers[-1].data
    for layer in reversed(layers[:-1]):
        merged = _merged(merged, layer.data)
    return WorkflowDocument(data=merged, source=_dump(merged), layers=tuple(layers))


def current_source(path: Path) -> bytes | None:
    """The `source` of the workflow file `path` as it reads now; its own bytes when it no longer
    reads as a workflow, and None when it cannot be read at all."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        return read_document(path).source
    except Exception:  # noqa: BLE001 - whatever stops the read, the file differs from what was parsed
        return raw


def stating(layers: Sequence[WorkflowLayer], loc: Sequence[Any]) -> list[Path]:
    """The files that state the key at `loc` of the merged workflow, or the nearest key above it
    that exists: one file for a value that replaces the bases', every file that adds to a mapping."""
    found = [(layer.path, layer.data) for layer in layers]
    for key in loc:
        if isinstance(key, int):  # a step of a flow written as `{description, steps}`
            for path, node in found:
                if isinstance(node, dict) and isinstance(node.get("steps"), list):
                    return [path]  # a list, so this file's steps replace those below
        inner = []
        for path, node in found:
            if isinstance(node, dict) and key in node:
                inner.append((path, node[key]))
        if not inner:
            break
        if not isinstance(inner[0][1], dict):
            return [inner[0][0]]
        found = []
        for path, value in inner:
            if not isinstance(value, dict):
                break
            found.append((path, value))
    return [path for path, _ in found]


def place_of(message: str) -> tuple[str, ...]:
    """The key a validation message without a location is about, as far as its words name one."""
    if message.startswith("entry flow"):
        return ("entry",)
    if found := _DOTTED_KEY.match(message):
        return tuple(found.group(0).split("."))
    if found := re.search(r"flow '([^']+)'", message):
        return ("flows", found.group(1))
    if found := re.search(r"module '([^']+)'", message):
        return ("modules", found.group(1))
    return ()


def stated_in(layers: Sequence[WorkflowLayer], loc: Sequence[Any], message: str) -> str:
    """The note that names the files behind a validation `message` at `loc`, the location as the
    models report it."""
    files = ", ".join(str(path) for path in stating(layers, _written_key(layers, tuple(loc), message)))
    return f" (stated in {files})"


def _written_key(layers: Sequence[WorkflowLayer], loc: tuple[Any, ...], message: str) -> tuple[Any, ...]:
    """The key of the files behind `loc`: the models move some keys before they validate them, and
    name others in the message alone."""
    words = place_of(message)
    if not loc or (len(words) > len(loc) and words[: len(loc)] == loc):
        loc = words
    if len(loc) > 1 and loc[0] == "flow_descriptions" and not _states(layers, loc[:2]):
        return ("flows", loc[1], "description", *loc[2:])
    # what an entry of `outputs` holds is reported under its module, as a key no file states there;
    # `type` is the one key a module must state itself
    if len(loc) > 2 and loc[0] == "modules" and loc[2] != "type" and not _states(layers, loc[:3]):
        return (*loc[:2], "outputs")
    return loc


def _states(layers: Sequence[WorkflowLayer], keys: Sequence[Any]) -> bool:
    """Whether a file holds the mapping path `keys`."""
    for layer in layers:
        node: Any = layer.data
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                break
            node = node[key]
        else:
            return True
    return False


def explain(exc: ValidationError, layers: Sequence[WorkflowLayer]) -> str:
    """The errors of an invalid merged workflow, each with the files that state its key."""
    chain = " extends ".join(str(layer.path) for layer in layers)
    lines = [f"{layers[0].path}: the merged workflow is invalid ({chain}):"]
    for error in exc.errors():
        loc = error["loc"]
        message = str(error["msg"]).removeprefix("Value error, ")
        where = ".".join(str(part) for part in loc)
        lines.append(f"  {where + ': ' if where else ''}{message}{stated_in(layers, loc, message)}")
    return "\n".join(lines)


def _base_of(value: Any, file: Path, seen: Sequence[Path]) -> Path:
    """The base `file` extends with `value`, resolved; `seen` holds the files read so far."""
    if not isinstance(value, str) or not value:
        raise WorkflowFileError(f"{file}: extends: expected the path of a workflow file")
    expanded = _expand(value, file, "extends")
    base = file.parent / expanded
    if not base.is_file():
        written = f" (written as '{value}')" if expanded != value else ""
        raise WorkflowFileError(f"{file}: extends: no workflow file at {base}{written}")
    base = base.resolve()
    if base in seen:
        chain = " -> ".join(str(p) for p in [*seen[seen.index(base) :], base])
        raise WorkflowFileError(f"{file}: extends forms a cycle: {chain}")
    return base


def _read_base(path: Path) -> dict[Any, Any]:
    try:
        data = yaml.safe_load(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise WorkflowFileError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkflowFileError(f"{path}: expected a YAML mapping")
    return data


def _merged(base: dict[Any, Any], over: dict[Any, Any]) -> dict[Any, Any]:
    result = dict(base)
    for key, value in over.items():
        below = result.get(key)
        result[key] = _merged(below, value) if isinstance(below, dict) and isinstance(value, dict) else value
    return result


def _expanded(data: dict[Any, Any], file: Path, *, absolute_board: bool) -> dict[Any, Any]:
    """`data` with the variables of its board path and prompt paths expanded. It copies what it
    changes, as a YAML anchor makes two keys share one object."""
    result = dict(data)
    tasks = result.get("tasks")
    if isinstance(tasks, dict) and isinstance(options := tasks.get("options"), dict):
        board = options.get("board")
        if isinstance(board, str):
            board = _expand(board, file, "tasks.options.board")
            if absolute_board:
                board = str(file.parent / board)
            result["tasks"] = {**tasks, "options": {**options, "board": board}}
    modules = result.get("modules")
    if isinstance(modules, dict):
        result["modules"] = {name: _expanded_module(module, file, name) for name, module in modules.items()}
    return result


def _expanded_module(module: Any, file: Path, name: Any) -> Any:
    if not isinstance(module, dict):
        return module
    changed = {
        key: _expand(value, file, f"modules.{name}.{key}")
        for key in ("prompt", "resume_prompt")
        if isinstance(value := module.get(key), str) and _is_path(value)
    }
    return {**module, **changed} if changed else module


def _is_path(prompt: str) -> bool:
    """Whether a `prompt` value is a path: one word, apart from its `{{...}}` placeholders. Anything
    else is prompt text, in which `$` stays as it is."""
    return not any(char.isspace() for char in PLACEHOLDER.sub("", prompt))


def _expand(value: str, file: Path, key: str) -> str:
    def variable(found: re.Match[str]) -> str:
        name = found["name"] or found["braced"] or ""
        if not _NAME.fullmatch(name):
            raise WorkflowFileError(
                f"{file}: {key}: '{found[0]}' is no variable reference; write $NAME or ${{NAME}}"
            )
        if name not in os.environ:
            raise WorkflowFileError(f"{file}: {key}: environment variable {name} is not set")
        return os.environ[name]

    return _VARIABLE.sub(variable, value)


def _dump(data: dict[Any, Any]) -> bytes:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1_000_000).encode("utf-8")
