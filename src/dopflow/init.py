"""`dop init`: the files that set dopflow up in a repository, and the edits to `policy.yaml` and
`.gitignore` that go with them.

Nothing here writes: `plan_scaffold` and the `*_text` functions return what the files should hold,
and the CLI decides what to write (ADR-0001 P4: setup changes the user's environment only where
the user asked for it).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

STARTER = files("dopflow") / "starter"
RUNTIME_IGNORES = (".dopflow/runs/", ".dopflow/worktrees/")
_PROMPTS_REF = re.compile(r"^(\s*prompt:\s*)prompts/", re.MULTILINE)


@dataclass(frozen=True)
class ScaffoldFile:
    """One file `dop init` writes: its path (absolute) and its text."""

    path: Path
    text: str


def plan_scaffold(
    repo: Path, *, workflow: Path, prompts: Path, yard_tui: Path | None
) -> list[ScaffoldFile]:
    """The starter workflow, its prompts and, with `yard-tui`, the yard-tui manifest, at the given absolute
    paths. The workflow names its prompts relative to itself and the manifest's `cwd` names the
    repository relative to the manifest, so a custom directory still validates and runs.
    """
    prompts_ref = Path(os.path.relpath(prompts, workflow.parent)).as_posix()
    text = _PROMPTS_REF.sub(rf"\g<1>{prompts_ref}/", (STARTER / "workflow.yaml").read_text(encoding="utf-8"))
    out = [ScaffoldFile(workflow, text)]
    for entry in sorted((STARTER / "prompts").iterdir(), key=lambda e: e.name):
        out.append(ScaffoldFile(prompts / entry.name, entry.read_text(encoding="utf-8")))
    if yard_tui is not None:
        cwd = Path(os.path.relpath(repo, yard_tui.parent)).as_posix()
        out.append(ScaffoldFile(yard_tui, (STARTER / "yard-tui.toml").read_text(encoding="utf-8").replace("@CWD@", cwd)))
    return out


def policy_text(text: str | None, values: dict[str, str]) -> str:
    """`text` (the policy file as it reads; None when the file is missing) with `paths.<key>` set to
    each value of `values` that differs from it. Everything else in the file, comments included, stays byte for byte:
    the edit is made on the lines, never by re-dumping the YAML.

    Raises:
        TypeError: The text, or its `paths:`, is no YAML mapping.
        ValueError: `paths:` is not written as a block mapping, or the edit would change more.
    """
    data: Any = yaml.safe_load(text) if text and text.strip() else {}
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise TypeError("the policy is not a YAML mapping")
    existing = data.get("paths")
    if existing is not None and not isinstance(existing, dict):
        raise TypeError("`paths:` in the policy is not a mapping")
    expected = {**data, "paths": {**(existing or {}), **values}}
    values = {key: value for key, value in values.items() if (existing or {}).get(key) != value}
    if not values:
        return text or ""
    lines = (text or "").splitlines(keepends=True)
    head = next((i for i, line in enumerate(lines) if re.match(r"paths\s*:", line)), None)
    if head is None:
        body = "".join(lines)
        if body and not body.endswith("\n"):
            body += "\n"
        block = "paths:\n" + "".join(f"  {key}: {json.dumps(value)}\n" for key, value in values.items())
        result = body + ("\n" if body.strip() else "") + block
    else:
        after_key = re.sub(r"#.*$", "", lines[head].split(":", 1)[1]).strip()
        if after_key:
            raise ValueError("`paths:` in the policy is written in flow style; set `runs` and `worktrees` by hand")
        end = head + 1
        while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t"):
            end += 1
        while end > head + 1 and not lines[end - 1].strip():
            end -= 1
        child = next((ln for ln in lines[head + 1 : end] if ln.strip() and not ln.lstrip().startswith("#")), None)
        indent = re.match(r"\s*", child).group() if child else "  "  # type: ignore[union-attr]
        for key, value in values.items():
            new = f"{indent}{key}: {json.dumps(value)}\n"
            at = next((i for i in range(head + 1, end) if re.match(rf"\s+{re.escape(key)}\s*:", lines[i])), None)
            if at is not None:
                lines[at] = new
            else:
                if not lines[end - 1].endswith("\n"):
                    lines[end - 1] += "\n"
                lines.insert(end, new)
                end += 1
        result = "".join(lines)
    if yaml.safe_load(result) != expected:
        raise ValueError("the policy could not be edited without changing more than `paths:`; set it by hand")
    return result


def gitignore_text(text: str | None, entries: list[str]) -> str | None:
    """`text` with each of `entries` appended unless a line already holds it; None when nothing is
    to add."""
    lines = (text or "").splitlines()
    present = {line.strip().lstrip("/") for line in lines}
    missing = [e for e in entries if e not in present]
    if not missing:
        return None
    body = text or ""
    if body and not body.endswith("\n"):
        body += "\n"
    return body + "".join(f"{e}\n" for e in missing)


def ignores_dopflow_whole(text: str | None) -> bool:
    """Whether `.gitignore` text ignores `.dopflow/` as a whole, which hides the scaffold from git."""
    return any(line.strip() in (".dopflow", ".dopflow/", "/.dopflow", "/.dopflow/") for line in (text or "").splitlines())


def write_text(path: Path, text: str) -> None:
    """Write `path` (and its parent directories) atomically, keeping the mode of a file it replaces."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
