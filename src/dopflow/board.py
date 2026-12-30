"""Engine-mediated board channel (`dop board`) over a local Unix domain socket (`DOP_SOCKET`).

While an agent session runs, the engine exposes a private Unix stream socket whose path is passed
in `DOP_SOCKET`. `"$DOP_BIN" board create|comment|note|label` sends one JSON request line to that
socket; the broker validates the request, serialises writes across parallel lanes through the
engine's shared board lock, applies it live through the `TaskProvider`, journals a `board_write`
event and returns the provider's result (such as the real ID of a created task).

On resume of an interrupted execution (or after an account-limit retry), the broker loads the
execution's already-journaled successful `board_write` events and returns their recorded results
without calling the `TaskProvider` again, so a resumed session does not repeat journaled writes.

`board search|show` are reads: the broker answers them from the `TaskProvider` without the board
lock and without a journal event.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import selectors
import shutil
import socket
import tempfile
import threading
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from dopflow.journal import BoardWriteEvent, EventJournal
from dopflow.plain_console import printable
from dopflow.protocols import CreatedTask, DoneTasks, Task, TaskProvider, TaskSpec
from dopflow.rulings import marked, rulings, signed

SOCKET_ENV = "DOP_SOCKET"
"""Environment variable naming the running session's board broker Unix domain socket."""

_MAX_MESSAGE_BYTES = 1_048_576
_MAX_MATCHES = 50
# terminal escapes aside (`printable`), the characters that reorder or break a line in a viewer
_REORDERING = re.compile("[\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
# an ID a provider could take for a path, or that is more than one word, never reaches `get_task`
_UNSAFE_ID = re.compile(r"[/\\\s\x00-\x1f\x7f-\x9f]")
_SERVER_CONN_TIMEOUT_S = 30.0
_CLIENT_TIMEOUT_S = 150.0
_UNIX_PATH_LIMIT = 104  # conservative AF_UNIX sun_path ceiling across macOS (104) and Linux (108)


class BoardError(RuntimeError):
    """A `dop board` request could not be validated, sent, or applied to the board."""


# ------------------------------------------------------------------ shared task creation


def create_board_task(
    tasks: TaskProvider | None,
    spec: TaskSpec,
    *,
    lock: threading.Lock | None = None,
) -> CreatedTask:
    """Validate `spec` and create one task through `tasks.create_task`, optionally under `lock`.

    Shared by the `file-tasks` step and `dop board create`. `spec.dependencies` must already hold
    task IDs only (strings, never unresolved integer draft indices).

    Raises:
        BoardError: no task provider is configured, the provider lacks `can_create`, `spec` holds
            an unresolved draft index, or the provider refused the write.
    """
    if tasks is None:
        raise BoardError("no task provider is configured for this run")
    if "can_create" not in tasks.capabilities:
        raise BoardError(f"task provider '{tasks.name}' cannot create tasks (no can_create)")
    if any(isinstance(dep, int) for dep in spec.dependencies):
        raise BoardError("dependencies must be task IDs, not draft indices")
    guard: Any = lock if lock is not None else contextlib.nullcontext()
    with guard:
        try:
            return tasks.create_task(spec)
        except Exception as exc:
            raise BoardError(str(exc) or type(exc).__name__) from exc


# ------------------------------------------------------------------ wire models


class CreateRequest(BaseModel):
    """Broker request for `dop board create`."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["create"] = "create"
    spec: TaskSpec
    key: str | None = None

    @model_validator(mode="after")
    def _string_dependencies_only(self) -> CreateRequest:
        if any(isinstance(dep, int) for dep in self.spec.dependencies):
            raise ValueError("dependencies must be task IDs, not draft indices")
        return self


class CommentRequest(BaseModel):
    """Broker request for `dop board comment`."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["comment"] = "comment"
    task_id: str | None = None
    body: str = Field(min_length=1)
    key: str | None = None

    @field_validator("body")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("comment body must not be blank")
        return value


class NoteRequest(BaseModel):
    """Broker request for `dop board note`."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["note"] = "note"
    task_id: str | None = None
    body: str = Field(min_length=1)
    key: str | None = None

    @field_validator("body")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("note body must not be blank")
        return value


class LabelRequest(BaseModel):
    """Broker request for `dop board label`."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["label"] = "label"
    task_id: str | None = None
    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)
    key: str | None = None

    @model_validator(mode="after")
    def _non_empty(self) -> LabelRequest:
        self.add = list(dict.fromkeys(x.strip() for x in self.add if x.strip()))
        self.remove = list(dict.fromkeys(x.strip() for x in self.remove if x.strip()))
        if not self.add and not self.remove:
            raise ValueError("label requires at least one --add or --remove label")
        return self


class SearchRequest(BaseModel):
    """Broker request for `dop board search`."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["search"] = "search"
    words: list[str]

    @model_validator(mode="after")
    def _has_a_word(self) -> SearchRequest:
        self.words = [word for text in self.words for word in text.split()]
        if not self.words:
            raise ValueError("search requires at least one word")
        return self


class ShowRequest(BaseModel):
    """Broker request for `dop board show`."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["show"] = "show"
    task_id: str = Field(min_length=1)


ReadRequest = SearchRequest | ShowRequest
WriteRequest = CreateRequest | CommentRequest | NoteRequest | LabelRequest

BoardRequest = Annotated[
    CreateRequest | CommentRequest | NoteRequest | LabelRequest | SearchRequest | ShowRequest,
    Field(discriminator="op"),
]

_REQUEST_ADAPTER: TypeAdapter[BoardRequest] = TypeAdapter(BoardRequest)


class BoardResponse(BaseModel):
    """Broker reply to one `BoardRequest`."""

    ok: bool
    result: dict[str, Any] = Field(default_factory=dict)
    replayed: bool = False
    error: str | None = None


def request_key_of(req: WriteRequest, target_task_id: str | None) -> str:
    """Canonical sha256 fingerprint of a validated board write request for resume deduplication."""
    if req.key is not None:
        payload: dict[str, Any] = {"op": req.op, "key": req.key}
    elif isinstance(req, CreateRequest):
        payload = {"op": "create", "spec": req.spec.model_dump(mode="json")}
    elif isinstance(req, CommentRequest | NoteRequest):
        payload = {"op": req.op, "task_id": target_task_id, "body": req.body}
    else:
        payload = {
            "op": "label",
            "task_id": target_task_id,
            "add": sorted(req.add),
            "remove": sorted(req.remove),
        }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ reads


def _clean(value: str) -> str:
    """Outside text without control characters; its line breaks stay."""
    return _REORDERING.sub("", printable(value.replace("\r\n", "\n").replace("\t", " ")))


def _line(value: str) -> str:
    """Outside text as one line without control characters."""
    return " ".join(_clean(value).split())


def _summary(task: Task) -> dict[str, Any]:
    return {
        "id": _line(task.id),
        "title": _line(task.title),
        "status": task.status,
        "labels": [_line(label) for label in task.labels],
    }


def _listed(tasks: TaskProvider) -> tuple[dict[str, Task], set[str], DoneTasks | None]:
    """The active tasks and the done ones the board keeps elsewhere, by ID, an active one winning;
    the IDs only kept elsewhere; and what `list_done_tasks` returned, None without that method."""
    found = {task.id: task for task in tasks.list_tasks()}
    list_done = getattr(tasks, "list_done_tasks", None)
    done: DoneTasks | None = list_done() if list_done is not None else None
    kept: set[str] = set()
    for task in done.tasks if done is not None else []:
        if task.id not in found:
            found[task.id] = task
            kept.add(task.id)
    return found, kept, done


def _search(tasks: TaskProvider, words: Sequence[str]) -> dict[str, Any]:
    """The tasks whose id, title or description holds every one of `words`, case aside: open ones
    first, at most `_MAX_MATCHES`, `left_out` counting the rest."""
    found, kept, done = _listed(tasks)
    count_unread = getattr(tasks, "count_unread_tasks", None)
    wanted = [word.casefold() for word in words]
    matches = [
        task
        for task in found.values()
        if all(word in f"{task.id}\n{task.title}\n{task.description}".casefold() for word in wanted)
    ]
    matches.sort(key=lambda task: task.status == "done" or task.id in kept)
    return {
        "tasks": [_summary(task) for task in matches[:_MAX_MATCHES]],
        "left_out": max(0, len(matches) - _MAX_MATCHES),
        "done_searched": done is not None and done.searched,
        "done_unread": done.unread if done is not None else 0,
        "active_unread": count_unread() if count_unread is not None else 0,
    }


def _show(tasks: TaskProvider, task_id: str) -> dict[str, Any]:
    """One task with its description, criteria, rulings and the paragraphs of its notes that name
    the session or run that wrote them.

    Raises:
        BoardError: the board holds no task `task_id`.
    """
    unknown = BoardError(f"task not found: {_line(task_id)}")
    if _UNSAFE_ID.search(task_id):
        listed = _listed(tasks)[0].get(task_id)
        if listed is None:
            raise unknown
        task = listed
    else:
        try:
            task = tasks.get_task(task_id)
        except KeyError as exc:
            raise unknown from exc
    return {
        **_summary(task),
        "description": _clean(task.description),
        "criteria": [
            {"number": c.number, "text": _clean(c.text), "checked": c.checked} for c in task.criteria
        ],
        "rulings": [_clean(r) for r in rulings(task.meta.get("notes"))],
        "session_notes": [_clean(p) for p in marked(task.meta.get("notes"))],
    }


# ------------------------------------------------------------------ broker server


def _socket_dir() -> Path:
    """Short owner-only (0700) directory for a Unix domain socket under the OS temp dir."""
    for base in (tempfile.gettempdir(), "/tmp", "/var/tmp"):
        cand = Path(base)
        if cand.is_dir() and os.access(cand, os.W_OK):
            resolved = str(cand.resolve()).encode("utf-8")
            # Reserve room for "/dop-<8chars>/b.sock" (21 bytes) + NUL terminator.
            if len(resolved) + 24 < _UNIX_PATH_LIMIT:
                return Path(tempfile.mkdtemp(prefix="dop-", dir=cand))
    return Path(tempfile.mkdtemp(prefix="dop-", dir="/tmp"))


def _prior_board_writes(
    journal: EventJournal, *, node_id: str, task_id: str | None, attempts: Collection[int]
) -> list[BoardWriteEvent]:
    """Successful `board_write` events already journaled for one of the `attempts` of
    `(node_id, task_id)`."""
    return [
        ev
        for ev in journal.read_events()
        if isinstance(ev, BoardWriteEvent)
        and ev.ok
        and (ev.node_id, ev.task_id) == (node_id, task_id)
        and ev.attempt in attempts
    ]


def _format_validation_error(exc: ValidationError) -> str:
    first = exc.errors()[0]
    loc = ".".join(str(part) for part in first["loc"])
    msg = first["msg"]
    return f"invalid board request ({loc}: {msg})" if loc else f"invalid board request: {msg}"


class BoardBroker:
    """Per-session local Unix domain socket broker backed by the engine's `TaskProvider` and lock.

    Runs its accept loop in a dedicated daemon thread so both real subprocesses and synchronous
    in-process test harnesses can invoke `dop board` without blocking the asyncio event loop.
    All writes across parallel lanes share `lock` so no two lanes interleave or lose board writes.
    """

    def __init__(
        self,
        *,
        tasks: TaskProvider | None,
        journal: EventJournal,
        node_id: str,
        task_id: str | None,
        default_target_task: str | None,
        attempt: int,
        lock: threading.Lock,
        resume: bool = False,
        reruns: Sequence[int] = (),
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._tasks = tasks
        self._journal = journal
        self._node_id = node_id
        self._task_id = task_id
        self._default_target_task = default_target_task
        self._attempt = attempt
        self._attempts = (*reruns, attempt)  # the attempts whose writes this one does not repeat
        self._lock = lock
        self._loop = loop
        self._prior: list[BoardWriteEvent] = (
            _prior_board_writes(journal, node_id=node_id, task_id=task_id, attempts=self._attempts)
            if resume
            else []
        )
        self._sock_dir: Path | None = None
        self.socket_path: Path | None = None
        self._server: socket.socket | None = None
        self._wake_r: socket.socket | None = None
        self._wake_w: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._handlers_lock = threading.Lock()
        self._handlers: set[threading.Thread] = set()
        self._closed = False

    def __enter__(self) -> Path:
        return self.start()

    def __exit__(self, *args: object) -> None:
        self.close()

    def reload_prior(self) -> None:
        """Reload journaled successful writes for this execution (before a retry inside the same attempt)."""
        with self._lock:
            self._prior = _prior_board_writes(
                self._journal, node_id=self._node_id, task_id=self._task_id, attempts=self._attempts
            )

    def start(self) -> Path:
        """Bind the Unix domain socket and start serving requests in a daemon thread."""
        self._sock_dir = _socket_dir()
        sock_path = self._sock_dir / "b.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            srv.listen(32)
            srv.setblocking(False)
            wake_r, wake_w = socket.socketpair()
            wake_r.setblocking(False)
            wake_w.setblocking(False)
        except BaseException:
            srv.close()
            shutil.rmtree(self._sock_dir, ignore_errors=True)
            self._sock_dir = None
            raise
        self.socket_path = sock_path
        self._server = srv
        self._wake_r = wake_r
        self._wake_w = wake_w
        self._thread = threading.Thread(
            target=self._serve, name=f"dop-board-{self._node_id}-{self._attempt}", daemon=True
        )
        self._thread.start()
        return sock_path

    def close(self) -> None:
        """Stop accepting connections, wait for in-flight requests, and remove the socket directory."""
        if self._closed:
            return
        self._closed = True
        if self._wake_w is not None:
            with contextlib.suppress(OSError):
                self._wake_w.send(b"x")
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        with self._handlers_lock:
            handlers = list(self._handlers)
        for t in handlers:
            t.join(timeout=5.0)
        for sock in (self._server, self._wake_r, self._wake_w):
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()
        self._server = self._wake_r = self._wake_w = None
        if self._sock_dir is not None:
            shutil.rmtree(self._sock_dir, ignore_errors=True)
            self._sock_dir = None
        self.socket_path = None

    def _serve(self) -> None:
        assert self._server is not None and self._wake_r is not None
        sel = selectors.DefaultSelector()
        sel.register(self._server, selectors.EVENT_READ, data="accept")
        sel.register(self._wake_r, selectors.EVENT_READ, data="wake")
        try:
            while not self._closed:
                for key, _ in sel.select():
                    if key.data == "wake":
                        return
                    while True:
                        try:
                            conn, _ = self._server.accept()
                        except BlockingIOError:
                            break
                        except OSError:
                            return
                        t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
                        with self._handlers_lock:
                            self._handlers.add(t)
                        t.start()
        finally:
            sel.close()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(_SERVER_CONN_TIMEOUT_S)
            try:
                raw = _read_line(conn, limit=_MAX_MESSAGE_BYTES)
            except BoardError as exc:
                response = BoardResponse(ok=False, error=str(exc))
            except OSError:
                return
            else:
                if not raw:
                    return
                try:
                    response = self._process_raw(raw)
                except Exception as exc:  # noqa: BLE001 - always send a reply rather than closing silently
                    response = BoardResponse(ok=False, error=str(exc) or type(exc).__name__)
            data = (response.model_dump_json(exclude_none=True) + "\n").encode("utf-8")
            with contextlib.suppress(OSError):
                conn.sendall(data)
        finally:
            with contextlib.suppress(OSError):
                conn.close()
            with self._handlers_lock:
                self._handlers.discard(threading.current_thread())

    def _process_raw(self, raw: bytes) -> BoardResponse:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            return BoardResponse(ok=False, error=f"invalid board request: not UTF-8 ({exc})")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            return BoardResponse(ok=False, error=f"invalid board request: not JSON ({exc})")
        try:
            req = _REQUEST_ADAPTER.validate_python(payload)
        except ValidationError as exc:
            return BoardResponse(ok=False, error=_format_validation_error(exc))
        if isinstance(req, SearchRequest | ShowRequest):
            return self._read(req)
        return self._dispatch(req)

    def _read(self, req: ReadRequest) -> BoardResponse:
        """Answer a read. It takes no board lock and journals nothing."""
        if self._tasks is None:
            return BoardResponse(ok=False, error="no task provider is configured for this run")
        try:
            if isinstance(req, SearchRequest):
                return BoardResponse(ok=True, result=_search(self._tasks, req.words))
            return BoardResponse(ok=True, result=_show(self._tasks, req.task_id))
        except Exception as exc:  # noqa: BLE001 - provider errors are returned to the session
            return BoardResponse(ok=False, error=_line(str(exc)) or type(exc).__name__)

    def _resolve_target(self, explicit: str | None, op: str) -> str:
        if explicit is not None:
            target = explicit.strip()
            if not target:
                raise BoardError(f"{op}: --task must not be blank")
            return target
        if not self._default_target_task:
            raise BoardError(f"{op} requires --task when the session has no task")
        return self._default_target_task

    def _consume_prior(self, op: str, key: str) -> BoardWriteEvent | None:
        for idx, ev in enumerate(self._prior):
            if ev.op == op and ev.request_key == key:
                return self._prior.pop(idx)
        return None

    def _dispatch(self, req: WriteRequest) -> BoardResponse:
        try:
            target = None if isinstance(req, CreateRequest) else self._resolve_target(req.task_id, req.op)
        except BoardError as exc:
            return BoardResponse(ok=False, error=str(exc))

        key = request_key_of(req, target)
        with self._lock:
            prior = self._consume_prior(req.op, key)
            if prior is not None:
                return BoardResponse(ok=True, result=dict(prior.result), replayed=True)
            try:
                result, written_target, labels_dropped = self._apply(req, target)
            except Exception as exc:  # noqa: BLE001 - provider errors are returned to the session and journaled
                err = str(exc) or type(exc).__name__
                self._journal.append(
                    BoardWriteEvent(
                        node_id=self._node_id,
                        task_id=self._task_id,
                        attempt=self._attempt,
                        op=req.op,
                        target_task_id=target,
                        request_key=key,
                        ok=False,
                        error=err,
                    ),
                    notify_loop=self._loop,
                    catch_listener_errors=True,
                )
                return BoardResponse(ok=False, error=err)
            self._journal.append(
                BoardWriteEvent(
                    node_id=self._node_id,
                    task_id=self._task_id,
                    attempt=self._attempt,
                    op=req.op,
                    target_task_id=written_target,
                    request_key=key,
                    result=result,
                    labels_dropped=labels_dropped,
                    ok=True,
                ),
                notify_loop=self._loop,
                catch_listener_errors=True,
            )
            return BoardResponse(ok=True, result=result, replayed=False)

    def _apply(self, req: WriteRequest, target: str | None) -> tuple[dict[str, Any], str | None, list[str]]:
        if self._tasks is None:
            raise BoardError("no task provider is configured for this run")
        if isinstance(req, CreateRequest):
            created = create_board_task(self._tasks, req.spec)
            dropped = list(created.labels_dropped)
            result: dict[str, Any] = {
                "id": created.task.id,
                "title": created.task.title,
                "status": created.task.status,
                "labels": list(created.task.labels),
                "labels_dropped": dropped,
            }
            return result, created.task.id, dropped
        assert target is not None
        if isinstance(req, CommentRequest):
            self._tasks.add_comment(target, req.body)
            return {"task_id": target}, target, []
        if isinstance(req, NoteRequest):
            append_note = getattr(self._tasks, "append_note", None)
            if append_note is None:
                raise BoardError(f"task provider '{self._tasks.name}' cannot append notes (no append_note)")
            append_note(target, signed(req.body, self._journal.run_id, self._node_id))
            return {"task_id": target}, target, []
        self._tasks.edit_labels(target, req.add, req.remove)
        return {"task_id": target, "added": list(req.add), "removed": list(req.remove)}, target, []


def _read_line(conn: socket.socket, *, limit: int) -> bytes:
    """Read one `\n`-terminated line up to `limit` bytes from `conn`."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = conn.recv(4096)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            chunks.append(chunk[:nl])
            break
        total += len(chunk)
        if total > limit:
            raise BoardError(f"board request exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


# ------------------------------------------------------------------ client


def send_board_request(socket_path: str | Path, req: BoardRequest) -> BoardResponse:
    """Send `req` to the running engine broker at `socket_path` and return its `BoardResponse`.

    Raises:
        BoardError: the socket cannot be reached or the broker returned a malformed or error reply.
    """
    path = str(socket_path)
    line = (req.model_dump_json(exclude_none=True) + "\n").encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(_CLIENT_TIMEOUT_S)
            conn.connect(path)
            conn.sendall(line)
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_WR)
            raw = _read_line(conn, limit=_MAX_MESSAGE_BYTES)
    except FileNotFoundError as exc:
        raise BoardError(
            f"cannot reach dopflow board broker at {path}: socket does not exist (no running dopflow engine?)"
        ) from exc
    except ConnectionRefusedError as exc:
        raise BoardError(
            f"cannot reach dopflow board broker at {path}: connection refused (no running dopflow engine?)"
        ) from exc
    except OSError as exc:
        raise BoardError(
            f"cannot reach dopflow board broker at {path}: {exc} (no running dopflow engine?)"
        ) from exc
    if not raw:
        raise BoardError(f"dopflow board broker at {path} closed the connection without a reply")
    try:
        return BoardResponse.model_validate_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValidationError) as exc:
        raise BoardError(f"invalid reply from dopflow board broker: {exc}") from exc
