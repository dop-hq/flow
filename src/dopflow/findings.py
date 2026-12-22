"""Finding ids and verdicts: the engine names each finding of a run, and a fixing node answers by name.

A finding delivered without an id gets `F<n>` when the engine journals it, `n` one above the
highest `F<n>` the run's journal and the delivered output hold, so ids stay unique in the run and a
resumed run, which reads its journal again, keeps the ids it gave. A later round that delivers a
finding under an earlier id names the same finding.

A `<module>.verdicts` output says, per finding id, `fixed` or `rejected` with a reason. The engine
checks only that each id names a finding of the run: a verdict is the fixing agent's claim.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from dopflow.journal import JournalEvent, NodeCompletedEvent, NodeFailedEvent
from dopflow.outputs import OutputError, is_findings_key, is_verdicts_key

_ENGINE_ID = re.compile(r"F(\d+)")


def journaled_findings(events: Iterable[JournalEvent]) -> list[dict[str, Any]]:
    """Every finding the node ends in `events` journaled, in journal order."""
    found: list[dict[str, Any]] = []
    for ev in events:
        if isinstance(ev, NodeCompletedEvent | NodeFailedEvent):
            for key, value in ev.outputs.items():
                if is_findings_key(key) and isinstance(value, list):
                    found += [f for f in value if isinstance(f, dict)]
    return found


def _highest(ids: Iterable[Any]) -> int:
    numbers = [int(m.group(1)) for i in ids if isinstance(i, str) and (m := _ENGINE_ID.fullmatch(i))]
    return max(numbers, default=0)


def settle_findings(outputs: dict[str, Any], events: Iterable[JournalEvent]) -> dict[str, Any]:
    """`outputs` with an id on every finding and every verdict checked against the run's findings.

    Raises:
        OutputError: a verdict names an id no finding of the run, journaled or delivered with it, carries.
    """
    journaled = journaled_findings(events)
    delivered = [f for k, v in outputs.items() if is_findings_key(k) and isinstance(v, list) for f in v]
    last = _highest([f.get("id") for f in journaled] + [f.get("id") for f in delivered if isinstance(f, dict)])
    settled = dict(outputs)
    for key, value in outputs.items():
        if not is_findings_key(key) or not isinstance(value, list):
            continue
        numbered = []
        for finding in value:
            if isinstance(finding, dict) and not finding.get("id"):
                last += 1
                finding = {**finding, "id": f"F{last}"}
            numbered.append(finding)
        settled[key] = numbered
    known = {f.get("id") for f in journaled} | {
        f.get("id") for k, v in settled.items() if is_findings_key(k) for f in v if isinstance(f, dict)
    }
    for key, value in settled.items():
        if is_verdicts_key(key) and isinstance(value, list):
            unknown = [v["id"] for v in value if isinstance(v, dict) and v.get("id") not in known]
            if unknown:
                raise OutputError(f"invalid output {key}: no finding of this run has the id {', '.join(unknown)}")
    return settled


def settle_or_error(outputs: dict[str, Any], events: Iterable[JournalEvent]) -> tuple[dict[str, Any], str | None]:
    """`settle_findings` as `(outputs, None)`, or `({}, error)` when a verdict names an unknown id."""
    try:
        return settle_findings(outputs, events), None
    except OutputError as exc:
        return {}, str(exc)
