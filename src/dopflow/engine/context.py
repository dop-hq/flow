"""The template context of a node: rendering, `when` and `requires` evaluation, prompt files."""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import logging
import os
import re
from collections.abc import Callable, Collection, Iterable, Sequence
from pathlib import Path
from typing import Any

from dopflow.conditions import Clause, Value, parse_condition
from dopflow.engine.edges import _FAILURE_KEYS, _attempt_findings, _findings_key
from dopflow.engine.errors import _FlowFailure
from dopflow.engine.host import EngineHost
from dopflow.engine.run_files import _lane_readable
from dopflow.journal import EventJournal, attempt_ref
from dopflow.outputs import DEPRECATED_OUTPUTS, output_aliases
from dopflow.prompt_files import PLACEHOLDER, prompt_files
from dopflow.protocols import ChecklistItem, Task, Workspace
from dopflow.rulings import rulings
from dopflow.schema import ENGINE_DEFINED_OUTPUTS, TASK_CONTEXT_NAMES, ModuleSpec
from dopflow.unit_plan import details_of

log = logging.getLogger(__name__)

_SNAPSHOT_REF = re.compile(r"\{\{\s*snapshots\.([A-Za-z0-9_-]+)\s*\}\}")


_REQUIRES_LLM = re.compile(r"^llm\((.+)\)$", re.IGNORECASE)


def prompt_bases(mod: ModuleSpec, dirs: Sequence[Path], cwd: Path | None) -> tuple[Path, ...]:
    """The directories a relative prompt path of `mod` is read from, in order: `dirs`, the workflow's
    prompt directories (`WorkflowSpec.prompt_dirs`), after the lane at `cwd` for `prompt_source: lane`
    while that lane is readable."""
    if mod.prompt_source == "lane" and cwd is not None and _lane_readable(cwd):
        return (cwd, *dirs)
    return tuple(dirs)


class PromptFileError(OSError):
    """A prompt file that cannot be examined or read as UTF-8; the message names the path and the
    cause, never the file's content."""

    def __init__(self, message: str, path: str | Path) -> None:
        super().__init__(message)
        self.path = Path(path)
        """The file or folder that failed."""


def read_prompt(
    mod: ModuleSpec, dirs: Sequence[Path], cwd: Path | None, value: str, *, template: str
) -> tuple[Path, str] | None:
    """The prompt file `value` names for `mod` and its text; None for inline prompt text.

    A file of the lane (`prompt_source: lane`) that cannot be examined or read as UTF-8 gives way to
    a readable one in `dirs`. A file of `dirs` that the lane does not hold has no such replacement.

    Raises:
        PromptFileError: The named file cannot be examined or read as UTF-8, and for a file of the
            lane, `dirs` holds no readable one.
    """
    bases = prompt_bases(mod, dirs, cwd)
    if len(bases) == len(dirs):
        return _first_prompt(value, bases, template)
    try:
        found = _first_prompt(value, bases, template)
    except PromptFileError as broken:
        # the file that failed is the lane's, or one behind a lane path nobody can examine
        if broken.path != bases[0] / value and _examine_error(bases[0] / value) is None:
            raise
        found = _readable_prompt(value, dirs, template)
        if found is None:
            raise
        return found
    if found is None:
        _require_examinable(bases[0], value, template)
    return found


def _first_prompt(value: str, bases: Sequence[Path], template: str) -> tuple[Path, str] | None:
    """The first file `value` names below `bases`, with its text."""
    try:
        file = next(prompt_files(value, bases, template=template), None)
        return None if file is None else (file, file.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        raise PromptFileError(f"prompt file {file} is not valid UTF-8", str(file)) from None
    except OSError as exc:
        path = exc.filename or value
        raise PromptFileError(f"prompt file {path} cannot be read: {exc.strerror}", path) from None


def _readable_prompt(value: str, dirs: Sequence[Path], template: str) -> tuple[Path, str] | None:
    """The first file `value` names below `dirs` that can be read as UTF-8, with its text."""
    # without a placeholder a directory that cannot be examined ends the search, so each is searched
    # alone; with one, all of them are the places a named file may lie in
    groups = [dirs] if PLACEHOLDER.search(template) else [(d,) for d in dirs]
    for group in groups:
        with contextlib.suppress(OSError):
            for file in prompt_files(value, group, template=template):
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    return file, file.read_text(encoding="utf-8")
    return None


def _require_examinable(lane: Path, value: str, template: str) -> None:
    """Raise when `value`, which names no file, reads as a path inside the lane that cannot be
    examined, such as a link that loops. Without this the path itself would be the prompt text.

    The path is `value` as a whole unless a placeholder put whitespace into it, which makes it text,
    and the folder that the template's literal text before the first placeholder names."""
    paths = []
    # the placeholders put in no whitespace when `value` holds as much as the literal text does
    if _spaces(value) == sum(map(_spaces, PLACEHOLDER.split(template)[::2])):
        paths.append(str(lane / value))
    placeholder = PLACEHOLDER.search(template)
    folder = template[: placeholder.start()].rpartition("/")[0] if placeholder else ""
    if folder:
        paths.append(f"{lane / folder}/.")  # the trailing "." asks for a folder that can be entered
    for path in paths:
        if not Path(os.path.normpath(path)).is_relative_to(lane):
            continue
        if error := _examine_error(path):
            named = path.removesuffix("/.")
            raise PromptFileError(f"prompt file {named} cannot be read: {error.strerror}", named)


def _examine_error(path: str | Path) -> OSError | None:
    """Why `path` cannot be examined, such as a folder without access or a link that loops; None
    for a path that can be, or one that nothing lies at."""
    try:
        os.stat(path)
    except ValueError:  # such as a null byte: no path at all
        return None
    except OSError as exc:
        return None if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG) else exc
    return None


def _spaces(text: str) -> int:
    return sum(c.isspace() for c in text)


class _DeprecatedAlias(dict[str, Any]):
    """A context entry under a renamed name (`leaf` for `task`): it holds the same values
    and reports each lookup through it to `notify`, which warns about the old name."""

    def __init__(self, values: dict[str, Any], notify: Callable[[], None] | None) -> None:
        super().__init__(values)
        self.notify = notify


class _Section(dict[str, Any]):
    """A context section (such as `review`) holding a deprecated key: a lookup of a key in
    `deprecated` calls its warning."""

    def __init__(self, values: dict[str, Any], deprecated: dict[str, Callable[[], None] | None]) -> None:
        super().__init__(values)
        self.deprecated = deprecated


DEPRECATED_CONTEXT_NAMES = {"leaf": "task"}
"""Context names that still resolve, to the name beside them, with a deprecation warning."""

_UNIT_KEYS = ("id", "tasks")
"""The keys of the `unit` section; every other key reads the pass's task, as `unit` once named it."""


def _lookup(ctx: dict[str, Any], path: str) -> Any:
    cur: Any = ctx
    for part in path.split("."):
        if isinstance(cur, _Section) and (notify := cur.deprecated.get(part)) is not None:
            notify()
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif hasattr(cur, part):
            cur = getattr(cur, part)
        else:
            return None
        if isinstance(cur, _DeprecatedAlias) and cur.notify is not None:
            cur.notify()
    return cur


def render_template(
    text: str, ctx: dict[str, Any], *, quote: Callable[[str], str] | None = None
) -> str:
    """Replace `{{a.b}}` placeholders from `ctx` (missing keys become empty string).

    With `quote` (e.g. `shlex.quote` for shell commands) every present value is escaped, so task
    data can never break out of its argument. Missing values stay empty, not `''`.
    """

    def _sub(match: re.Match[str]) -> str:
        val = _lookup(ctx, match.group(1))
        if val is None:
            return ""
        text_val = json.dumps(val, ensure_ascii=False) if isinstance(val, list | dict) else str(val)
        return quote(text_val) if quote else text_val

    return PLACEHOLDER.sub(_sub, text)


class UnproducedOutput(LookupError):
    """A `when:` or edge condition evaluated a declared output that no node has produced yet (P3)."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _value(value: Value, ctx: dict[str, Any], unproduced: Collection[str]) -> Any:
    if value.name is None:
        return value.literal
    for key in unproduced:
        if value.name == key or value.name.startswith(key + "."):
            raise UnproducedOutput(key)
    return _lookup(ctx, value.name)


def eval_when(expr: str | None, ctx: dict[str, Any], *, unproduced: Collection[str] = ()) -> bool:
    """Safe boolean evaluator for `when:` conditions, over the grammar of `dopflow.conditions`.

    `and` and `or` short-circuit from left to right. Looking up a key of `unproduced` (a declared
    output no node has produced yet) raises `UnproducedOutput`; every other missing name reads as None.

    Raises:
        ConditionError: `expr` holds text outside the grammar.
    """

    def holds(clause: Clause) -> bool:
        left = _value(clause.left, ctx, unproduced)
        if clause.right is None:
            result = bool(left)
        elif clause.op == "in":
            container = _value(clause.right, ctx, unproduced)
            result = isinstance(container, list | tuple | set) and left in container
        else:
            result = (left == _value(clause.right, ctx, unproduced)) is (clause.op == "==")
        return result is not clause.negated

    parts = parse_condition(expr)
    return not parts or any(all(holds(clause) for clause in clauses) for clauses in parts)


def parse_requires(
    requires: str | None,
    ctx: dict[str, Any],
    *,
    default_tier: str | None = None,
    on_deprecated: Callable[[], None] | None = None,
) -> tuple[str, str | None]:
    """Parse `requires: "llm(...)"` into `(kind, tier)` for `RouteRequest`.

    The kind `unit` reads as `task`, and `on_deprecated` is called to warn about it.
    """
    if not requires:
        return "task", default_tier
    kind, tier = _parse_requires(requires, ctx, default_tier=default_tier)
    if kind == "unit":
        if on_deprecated is not None:
            on_deprecated()
        kind = "task"
    return kind, tier


def _parse_requires(requires: str, ctx: dict[str, Any], *, default_tier: str | None) -> tuple[str, str | None]:
    rendered = render_template(requires, ctx).strip()
    m = _REQUIRES_LLM.match(rendered)
    inner = m.group(1).strip() if m else rendered
    if "," in inner:
        kv: dict[str, str] = {}
        for part in inner.split(","):
            if ":" in part:
                k, v = part.split(":", 1)
                kv[k.strip().lower()] = v.strip()
        role = kv.get("role", "task")
        kind = "review" if role in {"reviewer", "review"} else role
        tier = kv.get("tier") or default_tier
        return kind, tier or None
    if ":" in inner:
        kind, tier = inner.split(":", 1)
        return kind.strip(), tier.strip() or default_tier
    return inner or "task", None


DIFF_OUTPUTS = sorted(k for k in ENGINE_DEFINED_OUTPUTS if k.startswith("diff."))
"""Outputs a node may declare for the `diff` section when the workspace provider has no `diff_stats`."""


def _quoted_block(text: str) -> str:
    """`text` as a Markdown code block it cannot end: its `~` fence is longer than any run of `~`
    in the text."""
    longest = max((len(run) for run in re.findall(r"~+", text)), default=0)
    fence = "~" * max(4, longest + 1)
    body = text.rstrip("\r\n")
    return f"{fence}\n{body}\n{fence}"


def _delivered(outputs: dict[str, Any]) -> dict[str, Any]:
    """The declared outputs delivered so far, as the context seeds them: without the engine-owned
    keys (`failure.*`, the `diff.*` figures, `task.park`), each deprecated output also under the
    name it stands for and the other way round (`DEPRECATED_OUTPUTS`)."""
    engine_owned = {*_FAILURE_KEYS, *ENGINE_DEFINED_OUTPUTS}
    delivered = {k: v for k, v in outputs.items() if k not in engine_owned}
    for old, new in DEPRECATED_OUTPUTS.items():
        if new in delivered and old not in delivered:
            delivered[old] = delivered[new]
        elif old in delivered and new not in delivered:
            delivered[new] = delivered[old]
    return delivered


def _task_context(
    task: Task | None,
    *,
    fresh: bool,
    outputs: dict[str, Any],
    run_dir: Path | None = None,
    journal: EventJournal | None = None,
    modules: Iterable[str] = (),
    extra: dict[str, Any] | None = None,
    unit: tuple[str, list[str]] | None = None,
) -> dict[str, Any]:
    """The template context: the latest delivered value of every declared output under its key,
    then the engine's own sections over them (`task`, `failure`, `diff`, `run`, `history`, …), so a
    delivered output never shadows engine context."""
    task_dict = task.model_dump() if task else {}
    milestone = task.meta.get("milestone", "") if task else ""
    ctx: dict[str, Any] = _nested(_delivered(outputs))
    ctx.update(
        {
            "task": task_dict,
            "milestone": milestone or "",
            "run": {
                "fresh": fresh,
                "id": run_dir.name if run_dir else "",
                "dir": str(run_dir.resolve()) if run_dir else "",
            },
            "runs": {"dir": str(run_dir.resolve().parent) if run_dir else ""},
            "history": journal.history(task.id) if journal and task else {},
            "snapshots": {
                **{m: [] for m in modules},
                **(journal.snapshots(task.id) if journal and task else {}),
            },
            "failure": {
                "node": outputs.get("failure.node", ""),
                "error": outputs.get("failure.error", ""),
                "quoted": _quoted_block(outputs.get("failure.error", "")),
            },
            "diff": {
                **{k.split(".", 1)[1]: outputs[k] for k in DIFF_OUTPUTS if k in outputs},
                "touches_tests": bool(outputs.get("diff.touches_tests", False)),
            },
        }
    )
    for old, new in DEPRECATED_OUTPUTS.items():
        parent, name = old.split(".", 1)
        section = ctx.get(parent, {})
        if isinstance(section, dict):
            warn = _deprecation_warning(journal, old, new, "an output read by a template or `when:`")
            ctx[parent] = _Section(section, {name: warn})
    if task is not None:
        ctx["task"] = {
            **task_dict,
            "criteria": _numbered(task.criteria),
            "dod": _numbered(task.dod),
        }
    for old, new in DEPRECATED_CONTEXT_NAMES.items():
        ctx[old] = _DeprecatedAlias(ctx[new], _context_warning(journal, old, new))
    warn_unit = _context_warning(journal, "unit", "task")
    ctx["unit"] = _Section(
        {**ctx["task"], "id": task.id if task else "", "tasks": [task.id] if task else []},
        {key: warn_unit for key in ctx["task"] if key not in _UNIT_KEYS},
    )
    if unit is not None:
        ctx["unit"].update(id=unit[0], tasks=list(unit[1]))
    if extra:
        ctx.update(extra)
    return ctx


def _context_warning(journal: EventJournal | None, old: str, new: str) -> Callable[[], None] | None:
    """The warning a lookup through the deprecated context name `old` gives: once per run."""
    return _deprecation_warning(journal, f"{{{{{old}.*}}}}", f"{{{{{new}.*}}}}", "a template or `when:` of the workflow")


def _deprecation_warning(journal: EventJournal | None, old: str, new: str, where: str) -> Callable[[], None] | None:
    """A call that journals the deprecation of `old` for `new`, once per run; None without a journal."""
    if journal is None:
        return None
    return lambda: journal.note_deprecated(old, new, where)


def _nested(outputs: dict[str, Any]) -> dict[str, Any]:
    """Declared outputs keyed `a.b` as nested mappings `{a: {b: value}}`, for templates."""
    nested: dict[str, Any] = {}
    for key, value in outputs.items():
        cur = nested
        *parents, last = key.split(".")
        for part in parents:
            nxt = cur.setdefault(part, {})
            if not isinstance(nxt, dict):
                break
            cur = nxt
        else:
            cur[last] = value
    return nested


def _lane_context(ws: Workspace) -> dict[str, Any]:
    """`base.ref` (the base, by a name that follows it as it moves), `base.dir` (the base checkout)
    and `lane.branch` of a lane's workspace."""
    return {
        "base": {
            "ref": ws.base_name or ws.base_ref or "",
            "dir": str(ws.base_dir) if ws.base_dir is not None else "",
        },
        "lane": {"branch": ws.branch or ""},
    }


def path_matches(path: str, patterns: Iterable[str]) -> bool:
    """Whether `path` (relative to the repository root, `/`-separated) matches one of the glob
    `patterns`: `*` and `?` stay inside a directory, `**` crosses directories."""
    return any(_glob_regex(p).fullmatch(path) for p in patterns)


@functools.lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out)


class _LazyWave(dict[str, Any]):
    """The `wave` section of a wave step: `landed_tasks` comes from the task provider at its first
    lookup, so a template that does not name it reads no board."""

    def __init__(self, values: dict[str, Any], load: Callable[[], list[dict[str, Any]]]) -> None:
        super().__init__({**values, "landed_tasks": None})
        self._load = load

    def __getitem__(self, key: str) -> Any:
        if key == "landed_tasks" and super().__getitem__(key) is None:
            self[key] = self._load()
        return super().__getitem__(key)


class _LazyAttempt(dict[str, Any]):
    """The `attempt` section of a node: `start_head` is read at its first lookup, so git runs only
    when a template names it."""

    def __init__(self, values: dict[str, Any], load: Callable[[], str | None]) -> None:
        super().__init__({**values, "start_head": None})
        self._load = load

    def __getitem__(self, key: str) -> Any:
        if key == "start_head" and super().__getitem__(key) is None:
            self[key] = self._load() or ""
        return super().__getitem__(key)


class _LazyDiff(dict[str, Any]):
    """The `diff` section: the figures a node delivered until the first lookup, then the engine's
    own, read from the workspace provider once (git runs only when a template or `when:` asks)."""

    def __init__(self, delivered: dict[str, Any], load: Callable[[], dict[str, Any] | None]) -> None:
        super().__init__(delivered)
        self._load: Callable[[], dict[str, Any] | None] | None = load

    def _fill(self) -> None:
        load, self._load = self._load, None
        if load is not None and (figures := load()) is not None:
            self.update(figures)

    def __contains__(self, key: object) -> bool:
        self._fill()
        return super().__contains__(key)

    def __getitem__(self, key: str) -> Any:
        self._fill()
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self._fill()
        return super().get(key, default)

    def __iter__(self) -> Any:
        self._fill()
        return super().__iter__()

    def items(self) -> Any:
        self._fill()
        return super().items()

    def keys(self) -> Any:
        self._fill()
        return super().keys()

    def values(self) -> Any:
        self._fill()
        return super().values()

    def __len__(self) -> int:
        self._fill()
        return super().__len__()


def _diff_figures(workspace: Any, ws: Workspace, test_paths: Iterable[str]) -> dict[str, Any] | None:
    """`files`, `lines` and `touches_tests` of the lane against its base, from the workspace
    provider's `diff_stats`; None when the provider cannot tell."""
    stats_of = getattr(workspace, "diff_stats", None)
    stats = stats_of(ws) if stats_of is not None and _lane_readable(ws.path) else None
    if stats is None:
        return None
    patterns = list(test_paths)
    return {
        "files": len(stats),
        "lines": sum(added + deleted for _, added, deleted in stats),
        "touches_tests": any(path_matches(path, patterns) for path, _, _ in stats),
    }


def _numbered(items: list[ChecklistItem]) -> str:
    """Items one per line as `#N [verifier: V] text`, N as the task provider numbers them and V as
    it reports who verifies the item."""
    return "\n".join(f"#{i.number} [verifier: {i.verifier}] {i.text}" for i in items)


class ContextMixin(EngineHost):
    """The template context and prompt of a `StepEngine` node.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    def _context(
        self,
        task: Task,
        *,
        fresh: bool,
        outputs: dict[str, Any],
        journal: EventJournal,
        ws: Workspace | None = None,
        attempt: tuple[str, int] | None = None,
        node: tuple[str, ModuleSpec] | None = None,
        reruns: Sequence[int] = (),
        lane_ws: Workspace | None = None,
    ) -> dict[str, Any]:
        """The template context of `task`, with `wave` in a wave run and its unit runs (a wave
        step's `task` is empty); with `attempt` (the step's name and attempt number) it
        also offers `attempt.ref`, `attempt.node` and `attempt.number`, and with `node` (the node id
        and its module) `attempt.previous_findings`: the findings output the node's previous attempt
        in this run delivered, `[]` on its first attempt, and `attempt.full_prompt`: the absolute path
        of the prompt file the node last sent in full for this task, empty before the first, and
        `attempt.start_head`: the lane's HEAD when the node first started since it last completed or
        lost that start with a removed lane (`start_dropped`), so an attempt that repeats an
        unfinished or failed one reads the HEAD from before it.
        `reruns` are the failed attempts this one runs again: the previous attempt is the one
        before them. `lane_ws` is the lane when `ws` is a disposable copy of it: `diff` is read
        from the lane."""
        extra = _lane_context(ws) if ws is not None else {}
        if attempt is not None:
            step_id, number = attempt
            extra["attempt"] = {
                "ref": attempt_ref(journal.run_id, task.id, step_id, number),
                "node": step_id,
                "number": number,
            }
            if node is not None:
                nid, mod = node
                previous = _attempt_findings(
                    journal.history(task.id), nid, number - 1 - len(reruns), _findings_key(mod)
                )
                extra["attempt"]["previous_findings"] = previous or []
                full = journal.last_full_prompt(nid, task.id)
                extra["attempt"]["full_prompt"] = str((journal.run_dir / full).resolve()) if full else ""
                extra["attempt"] = _LazyAttempt(
                    extra["attempt"],
                    lambda: journal.start_head(nid, task.id) or (self._head_of(ws) if ws is not None else None),
                )
        ctx = _task_context(
            task,
            fresh=fresh,
            outputs=outputs,
            run_dir=journal.run_dir,
            journal=journal,
            modules=self.workflow.modules,
            extra=extra or None,
            unit=self._unit_by_run.get(journal.run_id),
        )
        if ws is not None:
            workspace, paths, at = self.workspace, self.workflow.diff.test_paths, lane_ws or ws
            ctx["diff"] = _LazyDiff(ctx.get("diff", {}), lambda: _diff_figures(workspace, at, paths))
        members = self._unit_members_by_run.get(journal.run_id)
        package = self._package_by_run.get(journal.run_id)
        if package and package[0].id != task.id:
            package = None  # a node of another task (a wave step's, a stand-in) sits in no package
        flows = self._unit_flows_by_run.get(journal.run_id)
        ctx["unit"]["details"] = details_of(members or [task], flow_of=flows)
        package_ids = [t.id for t in package] if package else [task.id]
        ctx["package"] = {
            "id": task.id,
            "tasks": package_ids,
            "ids": ",".join(package_ids),
            "details": details_of(package or [task]),
        }
        wave = self._wave_by_run.get(journal.run_id)
        if wave is not None:
            ctx["wave"] = wave.context()
            if wave.id == journal.run_id:  # a wave step has no task
                ctx["wave"] = _LazyWave(wave.context(), lambda: self._landed_tasks(wave.landed_tasks))
                for name in TASK_CONTEXT_NAMES:
                    ctx[name] = {}
        return ctx

    def _pass_task_ids(self, journal: EventJournal, task: Task) -> str:
        """`$DOP_TASK_IDS`: the IDs of the tasks of the pass `task` leads, comma-separated; the task's
        own ID outside a package of several tasks."""
        package = self._package_by_run.get(journal.run_id)
        if package and package[0].id == task.id:
            return ",".join(t.id for t in package)
        return task.id

    def _landed_tasks(self, task_ids: list[str]) -> list[dict[str, Any]]:
        """Each task of `task_ids` as `{id, title, description, criteria, rulings}`, in that order; one the provider cannot
        read keeps its ID alone, since a missing title must not stop a wave whose work has landed."""
        found: list[dict[str, Any]] = []
        for task_id in task_ids:
            try:
                task = self.tasks.get_task(task_id) if self.tasks is not None else None
            except Exception as exc:  # noqa: BLE001 - a provider's read error of any kind
                log.warning("task %s: not readable for wave.landed_tasks: %s", task_id, exc)
                task = None
            if task is None:
                found.append({"id": task_id})
            else:
                found.append(
                    {
                        "id": task.id,
                        "title": task.title,
                        "description": task.description,
                        "criteria": [c.text for c in task.criteria],
                        "rulings": rulings(task.meta.get("notes")),
                    }
                )
        return found

    def _unproduced(self, outputs: dict[str, Any]) -> set[str]:
        """The declared outputs of the workflow, and the outputs its control steps deliver (`into:`),
        that nothing has delivered yet, under every name the context reads them by; the engine-owned
        `task.park` and `diff.*` keys are not among them."""
        unproduced: set[str] = set()
        for mod in self.workflow.modules.values():
            for key in mod.outputs:
                names = output_aliases(key)
                if key in ENGINE_DEFINED_OUTPUTS or any(n in outputs for n in names):
                    continue
                unproduced.update(names)
        unproduced.update(key for key in self.workflow.step_outputs() if key not in outputs)
        return unproduced

    def _holds(
        self, expr: str | None, ctx: dict[str, Any], outputs: dict[str, Any], where: str, *, cause: str | None = None
    ) -> bool:
        """`eval_when` of the condition `where` names; one that evaluates a declared output no node
        has produced yet fails the flow (P3). `cause`, the error of the node whose failure the
        condition decides on, is kept in that flow failure."""
        try:
            return eval_when(expr, ctx, unproduced=self._unproduced(outputs))
        except UnproducedOutput as exc:
            error = f"{where} reads '{exc.key}', which no node has produced"
            raise _FlowFailure(f"{error}; {cause}" if cause else error) from None

    def _prompt_sources(self, mod: ModuleSpec, ctx: dict[str, Any], cwd: Path) -> list[str]:
        """The prompt text `_resolve_prompt` may render, for `prompt` and `resume_prompt`: the rendered
        path and every file it names (per `mod.prompt_source`: the workflow directory, or the lane
        worktree first)."""
        texts: list[str] = []
        dirs = self.workflow.prompt_dirs(self.workflow_dir)
        for ref in (mod.prompt, mod.resume_prompt):
            if not ref:
                continue
            rendered_ref = render_template(ref, ctx)
            texts += [ref, rendered_ref]
            # `dirs` again on their own: a lane path that cannot be examined ends the search before them
            for bases in (prompt_bases(mod, dirs, cwd), dirs):
                with contextlib.suppress(OSError):
                    for file in prompt_files(rendered_ref, bases, template=ref):
                        with contextlib.suppress(OSError, UnicodeDecodeError):
                            texts.append(file.read_text(encoding="utf-8"))
        return texts

    def _snapshot_modules(self, ctx: dict[str, Any], cwd: Path) -> set[str]:
        """Modules whose snapshots a command or prompt of the workflow asks for (`snapshots.<module>`).

        Read when a snapshot is due, from the same prompt files `_resolve_prompt` reads per module
        (`prompt_source`), so a lane edit counts only for a module with `prompt_source: lane`.
        """
        texts: list[str] = []
        for mod in self.workflow.modules.values():
            texts.append(mod.cmd or "")
            if mod.prompt:
                texts += self._prompt_sources(mod, ctx, cwd)
        return {m for text in texts for m in _SNAPSHOT_REF.findall(text)}

    def _resolve_prompt(self, mod: ModuleSpec, ctx: dict[str, Any], cwd: Path, *, resume: bool = False) -> str:
        """The rendered `prompt` of `mod`, or its `resume_prompt` with `resume`: the file the rendered
        value names, else the rendered value itself.

        Raises:
            PromptFileError: As `read_prompt`.
        """
        ref = mod.resume_prompt if resume else mod.prompt
        assert ref is not None
        rendered_ref = render_template(ref, ctx)
        found = read_prompt(mod, self.workflow.prompt_dirs(self.workflow_dir), cwd, rendered_ref, template=ref)
        return rendered_ref if found is None else render_template(found[1], ctx)
