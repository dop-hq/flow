"""Edit the `pm:` block and `notifiers:` list of `policy.yaml`, leaving every other byte as it is."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml


class PolicyEditError(ValueError):
    """The policy file has a layout that cannot be edited in place."""


def _content_end(node: yaml.Node, floor: int) -> int:
    """Offset behind the last written token of `node`; comments and blank lines after it do not count."""
    if isinstance(node, yaml.ScalarNode):
        return floor if node.value == "" and node.style is None else max(floor, node.end_mark.index)
    assert isinstance(node, yaml.CollectionNode)
    if node.flow_style:
        return max(floor, node.end_mark.index)
    children = node.value
    if isinstance(node, yaml.MappingNode):
        children = [part for pair in node.value for part in pair]
    for child in children:
        floor = _content_end(child, floor)
    return floor


def _line_end(text: str, offset: int) -> int:
    """Offset behind the line that holds the last non-blank character before `offset`."""
    newline = text.find("\n", len(text[:offset].rstrip()))
    return len(text) if newline < 0 else newline + 1


def _append(text: str, block: str, eol: str) -> str:
    if text and not text.endswith("\n"):
        text += eol
    return text + block


def _root_entry(text: str, key: str) -> tuple[yaml.Node, yaml.Node] | None:
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if root is None:
        return None
    if not isinstance(root, yaml.MappingNode) or root.flow_style:
        raise PolicyEditError("the top level is not a block mapping")
    return next(((k, v) for k, v in root.value if k.value == key), None)


def _set_pm(text: str, pm_block: dict[str, Any], eol: str) -> str:
    block = yaml.safe_dump({"pm": pm_block}, sort_keys=False, allow_unicode=True).replace("\n", eol)
    entry = _root_entry(text, "pm")
    if entry is None:
        return _append(text, block, eol)
    key, value = entry
    start = key.start_mark.index - key.start_mark.column
    end = _line_end(text, _content_end(value, key.end_mark.index))
    return text[:start] + block + text[end:]


def _add_notifier(text: str, name: str, eol: str) -> str:
    entry = _root_entry(text, "notifiers")
    if entry is None:
        return _append(text, f"notifiers:{eol}- {name}{eol}", eol)
    key, value = entry
    if isinstance(value, yaml.SequenceNode) and value.value:
        last = value.value[-1]
        if value.flow_style:
            at = last.end_mark.index
            return text[:at] + f", {name}" + text[at:]
        first = value.value[0].start_mark
        indent = text[first.index - first.column : text.rfind("-", 0, first.index)]
        at = _line_end(text, _content_end(last, 0))
        return _append(text[:at], f"{indent}- {name}{eol}", eol) + text[at:]
    if isinstance(value, yaml.SequenceNode):
        at = value.end_mark.index - 1
        return text[:at] + name + text[at:]
    if isinstance(value, yaml.ScalarNode) and value.value == "" and value.style is None:
        at = text.index(":", key.end_mark.index) + 1
        return text[:at] + f" [{name}]" + text[at:]
    raise PolicyEditError("`notifiers:` is not a list")


def load_policy_text(text: str) -> dict[str, Any]:
    """Parse policy text into a mapping; an empty document is `{}`."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyEditError(f"invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise PolicyEditError("the top level is not a mapping")
    return data


def edit_policy_text(text: str, *, pm_block: dict[str, Any], add_notifier: str | None = None) -> str:
    """Return `text` with `pm:` set to `pm_block` and `add_notifier` listed under `notifiers:`.

    An unchanged `pm:` block keeps its text, comments included; a changed one is written anew.

    Raises:
        PolicyEditError: the layout does not allow an edit that changes only these two entries.
    """
    eol = "\r\n" if "\r\n" in text else "\n"
    expected = load_policy_text(text)
    new = text
    if add_notifier is not None:
        notifiers = expected.get("notifiers") or []
        if not isinstance(notifiers, list):
            raise PolicyEditError("`notifiers:` is not a list")
        if add_notifier not in notifiers:
            new = _add_notifier(new, add_notifier, eol)
            expected["notifiers"] = [*notifiers, add_notifier]
    if expected.get("pm") != pm_block:
        new = _set_pm(new, pm_block, eol)
        expected["pm"] = pm_block
    if load_policy_text(new) != expected:
        raise PolicyEditError("an in-place edit would change other settings (anchors or aliases?)")
    return new


def write_atomically(path: Path, text: str, *, mode: int | None = None) -> None:
    """Replace `path` (the target of a symlink) with `text` through a temporary file.

    The file gets `mode`, else the mode it has, else the one the umask gives a new file.
    """
    target = Path(os.path.realpath(path))
    if mode is None:
        if target.exists():
            mode = target.stat().st_mode & 0o7777
        else:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
