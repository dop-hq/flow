"""`dop skill-audit`: the audit rows skills keep, summed per skill and category since the last check.

A skill run leaves one audit file, a CSV with the columns
`date,skill,skill_version,model,category,task,ktokens,minutes,fixed_in` (empty cost cells read as 0;
`skill_version` and `model` are carried along, a field holds no comma). The files sit in the audit
directory (`paths.audit`); a check file in `paths.audit_checks` names every CSV it has read, and the
next check skips those. Rows of earlier checks that no fix names (`fixed_in` empty) and that make
three or more in one skill and category stay as open clusters. `audit:` of the policy renames
skills and exempts categories from the clusters. Judging the numbers is the skill's work.

A plugin may register a figure under the `dopflow.metrics` entry-point group as a callable
`(repo: Path, arg: str) -> float`; `--metric NAME=ARG` prints it with the check.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from dopflow.expectations import METRICS_GROUP
from dopflow.schema import AuditSpec

CLUSTER_MIN = 3
COLUMNS = (
    "date",
    "skill",
    "skill_version",
    "model",
    "category",
    "task",
    "ktokens",
    "minutes",
    "fixed_in",
)
_CSV_NAME = re.compile(r"[\w.-]+\.csv")


class SkillAuditError(Exception):
    """An audit file or a metric argument that cannot be read."""


@dataclass(frozen=True)
class AuditRow:
    date: str
    skill: str
    skill_version: str
    model: str
    category: str
    task: str
    ktokens: float
    minutes: float
    fixed_in: str
    file: str


def _number(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        return 0
    return int(number) if number.is_integer() else number


def parse_csv(text: str, file: str, spec: AuditSpec) -> list[AuditRow]:
    """The rows of one audit CSV, skills renamed by `spec.renames`."""
    lines = [line for line in text.split("\n") if line.strip()]
    if not lines:
        return []
    head = [h.strip() for h in lines[0].split(",")]
    missing = [c for c in COLUMNS if c not in head]
    if missing:
        raise SkillAuditError(f"{file}: missing column {', '.join(missing)}")
    rows = []
    for line in lines[1:]:
        cells = line.split(",")
        row = {h: (cells[i] if i < len(cells) else "").strip() for i, h in enumerate(head)}
        rows.append(
            AuditRow(
                date=row["date"],
                skill=spec.renames.get(row["skill"], row["skill"]),
                skill_version=row["skill_version"],
                model=row["model"],
                category=row["category"],
                task=row["task"],
                ktokens=_number(row["ktokens"]),
                minutes=_number(row["minutes"]),
                fixed_in=row["fixed_in"],
                file=file,
            )
        )
    return rows


def files_read(check_texts: Iterable[str]) -> set[str]:
    """The CSV names the earlier check files mention."""
    return {m for text in check_texts for m in _CSV_NAME.findall(text)}


def _sums(rows: Iterable[AuditRow]) -> list[dict[str, Any]]:
    sums: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = f"{r.skill} · {r.category}"
        s = sums.setdefault(
            key,
            {
                "key": key,
                "skill": r.skill,
                "category": r.category,
                "rows": 0,
                "ktokens": 0,
                "minutes": 0,
            },
        )
        s["rows"] += 1
        s["ktokens"] += r.ktokens
        s["minutes"] += r.minutes
    return sorted(sums.values(), key=lambda s: (-s["ktokens"], -s["minutes"], -s["rows"]))


def _exempt(category: str, spec: AuditSpec) -> bool:
    return any(fnmatch.fnmatchcase(category, pattern) for pattern in spec.exempt_categories)


def _open_clusters(older: list[AuditRow], fresh: list[AuditRow], spec: AuditSpec) -> list[AuditRow]:
    """The older rows without `fixed_in` whose skill and category hold `CLUSTER_MIN` such rows, fresh ones counted."""
    counts: dict[str, int] = {}
    for r in [*older, *fresh]:
        if not r.fixed_in and not _exempt(r.category, spec):
            key = f"{r.skill} · {r.category}"
            counts[key] = counts.get(key, 0) + 1
    return [
        r
        for r in older
        if not r.fixed_in and counts.get(f"{r.skill} · {r.category}", 0) >= CLUSTER_MIN
    ]


def skill_audit(
    csv_files: Iterable[tuple[str, str]], check_texts: Iterable[str], spec: AuditSpec
) -> dict[str, Any]:
    """Sum the rows no check has read yet. `csv_files` are `(file name, text)`; the result is JSON-ready."""
    read = files_read(check_texts)
    fresh: list[AuditRow] = []
    older: list[AuditRow] = []
    for name, text in csv_files:
        (older if name in read else fresh).extend(parse_csv(text, name, spec))
    return {
        "files": {"fresh": sorted({r.file for r in fresh}), "read": sorted(read)},
        "rows": len(fresh),
        "ktokens": sum(r.ktokens for r in fresh),
        "minutes": sum(r.minutes for r in fresh),
        "sums": _sums(fresh),
        "clusters": _sums(_open_clusters(older, fresh, spec)),
    }


def evaluate_metrics(repo: Path, args: list[str]) -> dict[str, float]:
    """Each `NAME=ARG` through the plugin registered under `dopflow.metrics` as `NAME`."""
    registered = {ep.name: ep for ep in entry_points(group=METRICS_GROUP)}
    out: dict[str, float] = {}
    for arg in args:
        name, sep, value = arg.partition("=")
        if not sep:
            raise SkillAuditError(f"--metric '{arg}' is not NAME=ARG")
        if name not in registered:
            raise SkillAuditError(
                f"unknown metric '{name}' (registered: {', '.join(sorted(registered)) or 'none'})"
            )
        function = registered[name].load()
        if not callable(function):
            raise SkillAuditError(f"metric '{name}' is not a callable (repo, arg) -> number")
        out[name] = function(repo, value)
    return out


def _hours(minutes: float) -> str:
    return f"{minutes / 60:.1f}"


def render(
    result: dict[str, Any],
    *,
    title: str = "Audit since the last check",
    metrics: dict[str, float] | None = None,
) -> str:
    out = [
        f"**{title}** ({result['rows']} rows, {result['ktokens']}k tokens, {_hours(result['minutes'])} h)",
        "",
    ]
    out += [f"Read: {', '.join(result['files']['fresh']) or 'no new files'}", ""]
    if result["sums"]:
        out += ["| Skill · category | rows | ktokens | min |", "| --- | ---: | ---: | ---: |"]
        out += [
            f"| {s['key']} | {s['rows']} | {s['ktokens']} | {s['minutes']} |"
            for s in result["sums"]
        ]
        out.append("")
    if result["clusters"]:
        out += [f"Open clusters from earlier checks (>= {CLUSTER_MIN} rows without fixed_in):", ""]
        out += [
            f"- {s['key']}: {s['rows']} older rows, {s['ktokens']}k, {s['minutes']} min"
            for s in result["clusters"]
        ]
        out.append("")
    if metrics:
        out += [f"{name} = {value:g}" for name, value in metrics.items()]
        out.append("")
    return "\n".join(out)


def record_check(checks_dir: Path, label: str, text: str, today: datetime | None = None) -> Path:
    """Write the check file `<date>-<label>.md` with the numbers; its `Read:` line is what the next check skips."""
    date = (today or datetime.now(UTC)).strftime("%Y-%m-%d")
    path = checks_dir / f"{date}-{label}.md"
    if path.exists():
        raise SkillAuditError(f"{path} exists; continue writing there")
    checks_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Audit check {date} · {label}\n\n{text}\n## Answers\n\n", encoding="utf-8")
    return path
