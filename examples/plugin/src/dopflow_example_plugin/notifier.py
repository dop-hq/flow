"""`dopflow.notifiers` socket: `example-log` appends every event to a JSON-lines file."""

from __future__ import annotations

import os
from pathlib import Path

from dopflow.plugin import CONTRACT_VERSION, NotifierEvent

DEFAULT_LOG = "example-log.jsonl"


class LogNotifier:
    """Writes one JSON line per event: `{"kind": ..., ...}`.

    dopflow builds a notifier without arguments, so options come from the environment:
    `DOP_EXAMPLE_LOG` names the file (default `example-log.jsonl` in the working directory).
    `notify` runs on the engine's thread and blocks every lane, so it only appends a line.
    """

    name = "example-log"
    contract_version = CONTRACT_VERSION  # the plugin contract this notifier is built against

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(os.environ.get("DOP_EXAMPLE_LOG") or DEFAULT_LOG)

    def notify(self, event: NotifierEvent) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as out:
            out.write(event.model_dump_json() + "\n")
