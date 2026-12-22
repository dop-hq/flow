"""Expectation files: what a change to a workflow, its prompts or its gate tools promises, and which
of those promises a wave run has to answer for.

An expectation is one markdown file per change under the repository's expectations directory
(`expectations_dir`), committed with the change. Its frontmatter is the schema `Expectation`; the
prose below it states the hypothesis, and the evaluation appends one `Verdict <run-id>: <text>`
line per evaluated wave. The file's start is the commit that adds it, read from git and never
written by hand.

`dop validate` checks the frontmatter (`check_expectations`). `dop expectations` resolves a wave
run to its range (`resolve_wave`): the expectations added since the previous wave and every one
still open, the nodes whose fingerprint changed, and the changed nodes and paths no expectation
touches (reported as unannounced, never failing), and measures each expected metric for the wave
(`dopflow.measures`). Judging an expectation against its values and questions is the evaluation
skill's work, not dopflow's.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    RunStartedEvent,
    UnitRunStartedEvent,
    list_run_journals,
)
from dopflow.measures import (
    COLLECTOR_METRICS,
    METRICS_GROUP,
    Measurer,
    is_journal_metric,
    parse_arm,
    wave_of,
)
from dopflow.paths import checkout_root, main_checkout, resolve_expectations_dir

__all__ = ["COLLECTOR_METRICS", "METRICS_GROUP"]

Status = Literal["open", "kept", "reverted", "adjusted", "rejected"]
Direction = Literal["up", "down", "hold"]

_VERDICT = re.compile(r"^Verdict (\S+):", re.MULTILINE)
_FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", re.DOTALL)


# ------------------------------------------------------------------ where


def expectations_dir(repo: Path, policy_path: Path | None = None) -> Path:
    """The directory of the repository's expectation files: `paths.expectations` of the policy file
    at `policy_path` (default `{checkout}/.dopflow/expectations`, `{checkout}` the root of the
    checkout `dop` runs in, see `dopflow.paths`). The one place that names it."""
    return resolve_expectations_dir(repo, policy_path)


# ------------------------------------------------------------------ schema


def known_metrics() -> frozenset[str]:
    """The fixed metric names an expectation may use: the collector's and the plugins' registered
    ones. Journal metrics (`node.…`, `tasks.…`, `record.…`) are known by their form instead."""
    return COLLECTOR_METRICS | {ep.name for ep in entry_points(group=METRICS_GROUP)}


def _known(name: str, names: frozenset[str]) -> bool:
    return name in names or is_journal_metric(name)


class Expect(BaseModel):
    """One measure the change is expected to move, or a guard rail it must not break: the metric's
    name, optionally a second metric to divide by (`per`) and the experiment arm whose tasks count
    (`arm`, journal metrics only), the direction (`up` or `down` for a target, `hold` for a guard
    rail whose `bound` is the ceiling), an optional bound to reach and the baseline it starts from."""

    model_config = ConfigDict(extra="forbid")

    metric: str = Field(min_length=1)
    per: str | None = None
    arm: str | None = None
    direction: Direction
    bound: float | None = None
    baseline: float | None = None

    @model_validator(mode="after")
    def _shape(self) -> Expect:
        if self.direction == "hold" and self.bound is None:
            raise ValueError("a hold (guard rail) needs a bound, its ceiling")
        if self.arm is not None:
            parse_arm(self.arm)
            for name in (self.metric, self.per):
                if name is not None and not is_journal_metric(name):
                    raise ValueError(f"arm narrows journal metrics only, not '{name}'")
        return self


class Expectation(BaseModel):
    """The frontmatter of an expectation file."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    # path globs of the repository, or `<workflow name>#<node id>` for a workflow node
    touches: list[str] = Field(min_length=1)
    expects: list[Expect] = Field(min_length=1)
    questions: list[str] = Field(default_factory=list)
    review_after: int = Field(ge=1, strict=True)  # waves that evaluate it before it is judged
    status: Status = "open"
    reason: str | None = None  # why a proposal was rejected; required with `rejected`

    @field_validator("touches")
    @classmethod
    def _touches(cls, values: list[str]) -> list[str]:
        for value in values:
            if not value.strip():
                raise ValueError("a touches entry is empty")
            if "#" in value:
                workflow, _, node = value.partition("#")
                if not workflow or not node:
                    raise ValueError(f"'{value}' is not <workflow>#<node id>")
            elif value.startswith("/") or ".." in Path(value).parts:
                raise ValueError(f"'{value}' is not a path inside the repository")
        return values

    @model_validator(mode="after")
    def _reason(self) -> Expectation:
        if self.status == "rejected" and not (self.reason and self.reason.strip()):
            raise ValueError("a rejected expectation needs a reason")
        if self.status != "rejected" and self.reason is not None:
            raise ValueError("reason belongs to a rejected expectation only")
        return self


@dataclass(frozen=True)
class ExpectationProblem:
    """A file of the expectations directory that does not hold: the file, the field and what is wrong."""

    file: str
    field: str
    message: str

    def format(self) -> str:
        return f"{self.file}: {self.field}: {self.message}"


@dataclass(frozen=True)
class LoadedExpectation:
    path: Path
    expectation: Expectation
    body: str

    @property
    def verdicts(self) -> list[str]:
        """The wave runs that have a verdict line, in file order."""
        return _VERDICT.findall(self.body)


def _field(loc: Iterable[Any]) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out or "frontmatter"


def parse_expectation(path: Path, metrics: frozenset[str] | None = None) -> LoadedExpectation | list[ExpectationProblem]:
    """The file as an expectation, or the problems that keep it from being one."""
    name = path.name
    names = known_metrics() if metrics is None else metrics

    def problem(field: str, message: str) -> list[ExpectationProblem]:
        return [ExpectationProblem(name, field, message)]

    match = _FRONTMATTER.match(path.read_text(encoding="utf-8"))
    if match is None:
        return problem("frontmatter", "the file does not start with a --- frontmatter block")
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        return problem("frontmatter", f"not valid YAML: {exc}")
    if not isinstance(data, dict):
        return problem("frontmatter", "must be a mapping")
    try:
        expectation = Expectation.model_validate(data)
    except ValidationError as exc:
        return [ExpectationProblem(name, _field(e["loc"]), e["msg"]) for e in exc.errors()]
    problems: list[ExpectationProblem] = []
    if expectation.id != path.stem:
        problems.append(ExpectationProblem(name, "id", f"'{expectation.id}' differs from the file name '{path.stem}'"))
    for i, expect in enumerate(expectation.expects):
        for field, metric in (("metric", expect.metric), ("per", expect.per)):
            if metric is not None and not _known(metric, names):
                problems.append(
                    ExpectationProblem(
                        name,
                        f"expects[{i}].{field}",
                        f"unknown metric '{metric}' (a journal metric node.<node>.<figure>, tasks.<figure> or "
                        f"record.<output>, a collector field or a plugin's registered metric: {', '.join(sorted(names))})",
                    )
                )
    return problems or LoadedExpectation(path, expectation, match.group(2))


def load_expectations(directory: Path) -> tuple[list[LoadedExpectation], list[ExpectationProblem]]:
    """Every expectation file of `directory` (sorted by name) and the problems of those that fail.
    A missing directory holds none."""
    loaded: list[LoadedExpectation] = []
    problems: list[ExpectationProblem] = []
    if not directory.is_dir():
        return loaded, problems
    names = known_metrics()
    for path in sorted(directory.glob("*.md")):
        result = parse_expectation(path, names)
        if isinstance(result, LoadedExpectation):
            loaded.append(result)
        else:
            problems.extend(result)
    return loaded, problems


def check_expectations(directory: Path) -> list[ExpectationProblem]:
    """`dop validate`'s check: the problems of every expectation file in `directory`."""
    return load_expectations(directory)[1]


# ------------------------------------------------------------------ matching


def _glob_regex(pattern: str) -> re.Pattern[str]:
    if pattern.endswith("/"):
        pattern += "**"
    out, i = "", 0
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
    return re.compile(out + r"\Z")


def glob_match(pattern: str, path: str) -> bool:
    """Whether the repository path `path` is covered by the glob `pattern`: `*` stays inside one
    directory, `**` crosses them, and a pattern ending in `/` covers everything below it."""
    return _glob_regex(pattern).match(path) is not None


# ------------------------------------------------------------------ git


def _git(repo: Path, *args: str) -> str | None:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 else None


def _file_checkout(repo: Path, path: Path) -> tuple[Path, str]:
    """The git checkout `path` lies in and `path` relative to it, so git reads the history of the
    checkout holding the file rather than another worktree's HEAD."""
    resolved = path.resolve() if path.is_absolute() else (repo / path).resolve()
    root = checkout_root(resolved.parent) if resolved.parent.is_dir() else repo.resolve()
    try:
        rel = resolved.relative_to(root).as_posix()
    except ValueError:
        return repo, str(path)
    return root, rel


def start_commit(repo: Path, path: Path) -> str | None:
    """The commit that added `path`, read with git from the checkout `path` lies in; None for a
    file git does not know yet."""
    root, rel = _file_checkout(repo, path)
    out = _git(root, "log", "--diff-filter=A", "--format=%H", "--reverse", "--", rel)
    first = (out or "").split()
    return first[0] if first else None


def last_change_commit(repo: Path, path: Path) -> str | None:
    """The newest commit that touched `path`, read with git from the checkout `path` lies in; None
    for a file git does not know yet."""
    root, rel = _file_checkout(repo, path)
    out = _git(root, "log", "-1", "--format=%H", "--", rel)
    return (out or "").strip() or None


def is_ancestor(repo: Path, commit: str, descendant: str) -> bool:
    """Whether `commit` is `descendant` or one of its ancestors; False when git cannot tell."""
    return _git(repo, "merge-base", "--is-ancestor", commit, descendant) is not None


# ------------------------------------------------------------------ wave resolution


class ExpectationError(Exception):
    """The run cannot be resolved: it is no wave run or its commit is unknown."""


def _run_started(journal: EventJournal) -> RunStartedEvent | None:
    for ev in journal.read_events():
        if isinstance(ev, RunStartedEvent):
            return ev
    return None


def _fingerprints(journals: list[EventJournal], wave: EventJournal) -> dict[str, set[str]]:
    """The fingerprints each node of the wave ran with: the wave's own steps and its unit runs'."""
    members = [wave]
    for ev in wave.read_events():
        if isinstance(ev, UnitRunStartedEvent) and ev.run_id:
            members.extend(j for j in journals if j.run_id == ev.run_id)
    prints: dict[str, set[str]] = {}
    for journal in members:
        for ev in journal.read_events():
            if isinstance(ev, NodeStartedEvent) and ev.fingerprint:
                prints.setdefault(ev.node_id, set()).add(ev.fingerprint)
    return prints


def _repo_relative(path: Path, repo: Path) -> str | None:
    """`path` relative to the checkout `repo` lies in or its main checkout; None when outside both."""
    resolved = path.resolve()
    for base in (checkout_root(repo), main_checkout(repo)):
        if resolved != base and resolved.is_relative_to(base):
            return resolved.relative_to(base).as_posix()
    return None


def _item(repo: Path, loaded: LoadedExpectation, start: str | None) -> dict[str, Any]:
    e = loaded.expectation
    verdicts = loaded.verdicts
    rel = _repo_relative(loaded.path, repo)
    return {
        "id": e.id,
        "file": rel if rel is not None else str(loaded.path),
        "status": e.status,
        "start_commit": start,
        "touches": e.touches,
        "expects": [x.model_dump(exclude_none=True) for x in e.expects],
        "questions": e.questions,
        "review_after": e.review_after,
        "verdicts": verdicts,
        "due": len(verdicts) >= e.review_after,
        "reason": e.reason,
    }


def resolve_wave(
    repo: Path,
    runs_dir: Path,
    run_id: str | None = None,
    *,
    policy_path: Path | None = None,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """What the wave run `run_id` (the latest wave run by default) has to answer for.

    The range runs from the previous wave run's base commit to this one's. `added` lists the
    expectations whose start commit lies in it, `open` every open one that started by this wave's
    base commit; `changed_nodes` the nodes whose fingerprint differs from the previous wave's; and
    `unannounced` the changed nodes and paths none of those expectations touches. Each listed
    expectation's `expects` entries carry their value for this wave (`Measurer.measure`); `summary`
    is the evaluation collector's `summary`, the source of the collector's metric names."""
    journals = list_run_journals(runs_dir)
    waves: list[tuple[EventJournal, RunStartedEvent]] = []
    for journal in journals:
        started = _run_started(journal)
        if started is not None and started.wave_units is not None and started.base_commit:
            waves.append((journal, started))
    if run_id is None:
        if not waves:
            raise ExpectationError(f"no wave run in {runs_dir}")
        index = len(waves) - 1
    else:
        index = next((i for i, (j, _) in enumerate(waves) if j.run_id == run_id), -1)
        if index < 0:
            raise ExpectationError(f"{run_id} is no wave run with a base commit in {runs_dir}")
    wave, started = waves[index]
    base = started.base_commit or ""
    previous = waves[index - 1] if index > 0 else None
    prev_base = previous[1].base_commit if previous else None

    root = main_checkout(repo)
    if _git(root, "cat-file", "-e", f"{base}^{{commit}}") is None:
        raise ExpectationError(f"base commit {base} of {wave.run_id} is not in the repository at {root}")

    in_range: set[str] | None = None
    if prev_base:
        out = _git(root, "rev-list", base, f"^{prev_base}")
        in_range = set((out or "").split())

    loaded, problems = load_expectations(expectations_dir(repo, policy_path))
    added: list[dict[str, Any]] = []
    open_: list[dict[str, Any]] = []
    uncommitted: list[str] = []
    for item in loaded:
        start = start_commit(root, item.path)
        if start is None:
            uncommitted.append(item.expectation.id)
            continue
        if _git(root, "merge-base", "--is-ancestor", start, base) is None:
            continue  # added after this wave's base commit: a later wave answers for it
        entry = _item(repo, item, start)
        if in_range is None or start in in_range:
            added.append(entry)
        if item.expectation.status == "open":
            open_.append(entry)

    prints_now = _fingerprints(journals, wave)
    changed_nodes: list[dict[str, str]] = []
    if previous:
        prints_before = _fingerprints(journals, previous[0])
        for node in sorted(prints_now.keys() | prints_before.keys()):
            before, now = prints_before.get(node), prints_now.get(node)
            if before == now:
                continue
            change = "added" if before is None else "removed" if now is None else "changed"
            changed_nodes.append({"node": f"{started.workflow}#{node}", "change": change})

    changed_paths: list[str] = []
    if prev_base:
        out = _git(root, "diff", "--name-only", prev_base, base)
        rel_exp = _repo_relative(expectations_dir(repo, policy_path), repo)
        skip = rel_exp + "/" if rel_exp is not None else None
        changed_paths = [p for p in (out or "").splitlines() if skip is None or not p.startswith(skip)]

    measurer = Measurer(repo, wave_of(wave, runs_dir, base, prev_base), wave, summary)
    measured: dict[str, list[dict[str, Any]]] = {}
    for entry in [*added, *open_]:
        if entry["id"] not in measured:
            measured[entry["id"]] = [measurer.measure(x) for x in entry["expects"]]
        entry["expects"] = measured[entry["id"]]

    active = {e["id"]: e for e in [*added, *open_]}
    globs = [t for e in active.values() for t in e["touches"] if "#" not in t]
    ids = {t for e in active.values() for t in e["touches"] if "#" in t}
    return {
        "run": wave.run_id,
        "workflow": started.workflow,
        "base_commit": base,
        "previous_run": previous[0].run_id if previous else None,
        "previous_base_commit": prev_base,
        "expectations_dir": str(expectations_dir(repo, policy_path)),
        "added": added,
        "open": open_,
        "uncommitted": uncommitted,
        "invalid": [{"file": p.file, "field": p.field, "message": p.message} for p in problems],
        "changed_nodes": changed_nodes,
        "changed_paths": changed_paths,
        "unannounced": {
            "nodes": [n["node"] for n in changed_nodes if n["node"] not in ids],
            "paths": [p for p in changed_paths if not any(glob_match(g, p) for g in globs)],
        },
    }
