"""The live section: its markers, its state and its rendering, and the merge into a body."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

BEGIN_MARKER = "<!-- dopflow:live:begin -->"
END_MARKER = "<!-- dopflow:live:end -->"


def merge_section(body: str, content: str) -> str:
    """`body` with the text between the markers replaced by `content`.

    Everything outside the marker pair stays byte-for-byte. A body without a well-formed pair
    (a marker missing, or the end before the begin) gets the section appended at its end."""
    section = f"{BEGIN_MARKER}\n{content.strip(chr(10))}\n{END_MARKER}"
    start = body.find(BEGIN_MARKER)
    end = body.find(END_MARKER, start + len(BEGIN_MARKER)) if start >= 0 else -1
    if start >= 0 and end >= 0:
        return body[:start] + section + body[end + len(END_MARKER) :]
    if not body:
        return section + "\n"
    gap = "\n" if body.endswith("\n") else "\n\n"
    return f"{body}{gap}{section}\n"


@dataclass
class UnitState:
    """What the section says of one unit."""

    status: str = "pending"
    landed: bool = False
    reason: str = ""
    review_rounds: int | None = None
    run_id: str | None = None


@dataclass
class RoundState:
    """What the section says of one wave run; persisted in the run folder so a resume continues it."""

    round_id: str
    units: dict[str, UnitState] = field(default_factory=dict)
    verify: str = "no verify yet"
    phase: str = "running"
    red_reason: str = ""
    red_log: str = ""
    red_commented: bool = False
    labelled: bool = False

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> RoundState:
        units = {name: UnitState(**u) for name, u in (data.get("units") or {}).items()}
        return cls(
            round_id=str(data["round_id"]),
            units=units,
            verify=str(data.get("verify", "no verify yet")),
            phase=str(data.get("phase", "running")),
            red_reason=str(data.get("red_reason", "")),
            red_log=str(data.get("red_log", "")),
            red_commented=bool(data.get("red_commented", False)),
            labelled=bool(data.get("labelled", False)),
        )


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|") or "—"


def render_section(state: RoundState, run_folder: str) -> str:
    """The Markdown between the markers for `state`."""
    lines = [
        "### Live run",
        "",
        f"- Run: `{state.round_id}`",
        f"- Run folder: `{run_folder}`",
        f"- State: {state.phase}",
        f"- Last verify: {_cell(state.verify)}",
    ]
    if state.red_reason:
        lines.append(f"- Red: {_cell(state.red_reason)}")
    lines += ["", "| Unit | Status | Review rounds | Reason |", "| --- | --- | --- | --- |"]
    for unit, st in state.units.items():
        status = "landed" if st.landed else st.status
        rounds = "—" if st.review_rounds is None else str(st.review_rounds)
        lines.append(f"| {_cell(unit)} | {_cell(status)} | {rounds} | {_cell(st.reason)} |")
    return "\n".join(lines)
