"""Machine-local `dopflow.notifiers` plugin (`pm`) forwarding escalation and wave events.

Delivers `UnitEnded` (failed, parked, exhausted loop) and `RoundEnded` (wave completion) events
asynchronously to the local PM daemon without blocking or failing any dopflow run.
"""

from __future__ import annotations

import json
import queue
import socket
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dopflow.plugin import (
    CONTRACT_VERSION,
    NotifierEvent,
    RoundEnded,
    UnitEnded,
)
from dopflow_pm.config import SocketDirError, check_socket_dir, load_pm_config

_EXHAUSTED_MARKERS = ("exhaust", "max attempts", "loop bound", "max_attempts", "retries exhausted")


def classify_event(event: NotifierEvent) -> str | None:
    """Classify a `NotifierEvent` into a PM trigger kind, or `None` when not actionable."""
    if isinstance(event, RoundEnded):
        return "wave_completed"
    if isinstance(event, UnitEnded):
        if event.status == "parked":
            return "run_parked"
        if event.status == "failed":
            err = (event.error or "").lower()
            if any(marker in err for marker in _EXHAUSTED_MARKERS):
                return "loop_exhausted"
            return "run_failed"
    return None


def serialize_trigger(event: NotifierEvent, trigger_kind: str) -> dict[str, Any]:
    """Serialize a `NotifierEvent` into the JSON envelope delivered to the PM daemon."""
    return {
        "trigger": trigger_kind,
        "received_at": datetime.now(UTC).isoformat(),
        "event": event.model_dump(mode="json"),
    }


class PmNotifier:
    """`dopflow.notifiers` plugin that forwards actionable run and wave events to `dopflow-pm`.

    Built without arguments by `dopflow.notifiers.load_notifier`. Delivery happens on a background
    daemon thread over a local Unix domain socket (falling back to an append-only `inbox.jsonl`
    spool), so `notify()` returns immediately and never raises or blocks the engine.
    """

    name: str = "pm"
    contract_version: str = CONTRACT_VERSION

    def __init__(
        self,
        *,
        socket_path: Path | None = None,
        inbox_path: Path | None = None,
        socket_timeout: float = 0.5,
        max_queue: int = 256,
    ) -> None:
        if socket_path is None or inbox_path is None:
            cfg = load_pm_config()
            socket_path = socket_path or cfg.resolved_socket_path()
            inbox_path = inbox_path or cfg.resolved_inbox_path()
        self._socket_path = socket_path
        self._inbox_path = inbox_path
        self._socket_timeout = socket_timeout
        self._warned_socket_dir = False
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max_queue)
        self._worker = threading.Thread(target=self._drain, name="dopflow-pm-notifier", daemon=True)
        self._worker.start()

    def notify(self, event: NotifierEvent) -> None:
        """Enqueue actionable PM events without blocking or raising."""
        try:
            trigger_kind = classify_event(event)
            if trigger_kind is None:
                return
            payload = serialize_trigger(event, trigger_kind)
            self._queue.put_nowait(payload)
        except Exception:  # noqa: BLE001 - a notifier must never block or fail a dopflow run
            return

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait up to `timeout` seconds for queued events to be delivered (for tests/shutdown)."""
        done = threading.Event()

        def _wait() -> None:
            self._queue.join()
            done.set()

        waiter = threading.Thread(target=_wait, daemon=True)
        waiter.start()
        return done.wait(timeout=timeout)

    def _drain(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                self._deliver(item)
            except Exception:  # noqa: BLE001, S110 - swallow transport errors to protect the run
                pass
            finally:
                self._queue.task_done()

    def _deliver(self, payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        if self._send_socket(encoded):
            return
        self._append_inbox(encoded)

    def _send_socket(self, encoded: bytes) -> bool:
        try:
            check_socket_dir(self._socket_path.parent)
            if not self._socket_path.exists():
                return False
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self._socket_timeout)
                sock.connect(str(self._socket_path))
                sock.sendall(encoded)
            return True
        except SocketDirError as exc:
            if not self._warned_socket_dir:
                self._warned_socket_dir = True
                print(f"dopflow-pm notifier: {exc}; spooling events to the inbox instead", file=sys.stderr)
            return False
        except OSError:
            return False

    def _append_inbox(self, encoded: bytes) -> None:
        try:
            self._inbox_path.parent.mkdir(parents=True, exist_ok=True)
            with self._inbox_path.open("ab") as fh:
                fh.write(encoded)
        except OSError:
            return
