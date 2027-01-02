"""Plugin protocols and canonical domain models for dopflow."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

CanonicalStatus = Literal["todo", "ready", "in_progress", "in_review", "done", "blocked"]
AccessLevel = Literal["read-only", "worktree-write", "lane-push", "base-write"]
Severity = Literal["high", "medium", "low"]
Verifier = Literal["agent", "human"]
CommitScope = Literal["run", "unit", "wave"]
HUMAN_MARKER = "(human)"

# The version of this module's contract, MAJOR.MINOR. Every adapter (runner adapter, task provider,
# workspace provider, sandbox provider) declares the version it was built against as the class
# attribute `contract_version`; the registries refuse an adapter of another major version or of a
# newer minor version when they load it. A change an installed adapter can break on (a removed or
# renamed field, method or parameter, a changed type or meaning, a new member adapters must
# provide) raises the major version; an addition an older adapter keeps working with (an optional
# field, an optional capability) raises the minor version.
CONTRACT_VERSION = "4.18"


def verifier_of(text: str) -> Verifier:
    """`human` for a criterion text that starts with the marker `(human)`, else `agent`."""
    return "human" if text.lstrip().lower().startswith(HUMAN_MARKER) else "agent"


SEVERITY_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}


class ChecklistItem(BaseModel):
    """One acceptance criterion or definition-of-done item, as the task provider numbers it.

    `checked` says whether the board shows it ticked; `verifier` says who verifies it."""

    number: int
    text: str
    checked: bool = False
    verifier: Verifier = "agent"


class Task(BaseModel):
    """Canonical task representation shared across all TaskProvider plugins."""

    id: str
    title: str
    description: str = ""
    status: CanonicalStatus = "ready"
    kind: str = "task"
    tier: str | None = None
    parent_id: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    criteria: list[ChecklistItem] = Field(default_factory=list)
    """Acceptance criteria; a plain string becomes an item numbered by its position."""
    dod: list[ChecklistItem] = Field(default_factory=list)
    """Definition-of-done items; a plain string becomes an item numbered by its position."""
    runs: list[str] = Field(default_factory=list)
    """Run IDs that ran this task, oldest first, as recorded on the board."""
    meta: dict[str, Any] = Field(default_factory=dict)
    """What the provider adds about the task. `run_started` journals it whole, so its values are
    JSON-serialisable. `notes`, a string or a list of strings, holds the task's notes; a wave's
    `wave.landed_tasks` takes its ruling paragraphs from it."""

    @field_validator("criteria", "dod", mode="before")
    @classmethod
    def _checklist(cls, value: Any) -> Any:
        """Each plain string as an item numbered by its position and verified by `verifier_of` its
        text; a mapping without `number` or `verifier` filled in the same way."""
        if not isinstance(value, list):
            return value
        out: list[Any] = []
        for pos, item in enumerate(value, start=1):
            if isinstance(item, str):
                out.append({"number": pos, "text": item, "verifier": verifier_of(item)})
            elif isinstance(item, dict):
                out.append({"number": pos, "verifier": verifier_of(str(item.get("text", ""))), **item})
            else:
                out.append(item)
        return out


DraftStatus = Literal["ready", "todo"]


class TaskSpec(BaseModel):
    """A task to create on the board: a task draft, as a node describes it and a `file-tasks` step
    hands it to `TaskProvider.create_task`.

    `status` is the canonical status the task starts in, `ready` or `todo` (default `todo`).
    `dependencies` holds IDs of existing tasks and, in a node's list of drafts, the 0-based index of
    an earlier draft of the same list; the engine replaces each index with the ID of the task it
    created for that draft, so a provider receives task IDs only. `labels` are written as given; a
    `file-tasks` step adds its own `labels:` to them."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    description: str = ""
    criteria: list[str] = Field(default_factory=list)
    """Acceptance criteria, in order."""
    status: DraftStatus = "todo"
    labels: list[str] = Field(default_factory=list)
    parent_id: str | None = None
    dependencies: list[Annotated[StrictInt, Field(ge=0)] | StrictStr] = Field(default_factory=list)
    kind: str = "task"
    tier: str | None = None

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("title must not be blank")
        return value.strip()


class CreatedTask(BaseModel):
    """What `TaskProvider.create_task` returns: the task as the board holds it, and each label of
    the `TaskSpec` the board could not take (a board without labels drops them all)."""

    task: Task
    labels_dropped: list[str] = Field(default_factory=list)


class Criterion(BaseModel):
    """One verdict of `review.criteria`: acceptance criterion or definition-of-done item `index` of
    the task `task`. `index` is unique only within one task, so a review of a package of several
    tasks names the task of each item; without `task` an item belongs to the pass's own task."""

    kind: Literal["ac", "dod"]
    index: int
    met: bool
    evidence: str = ""
    task: str | None = None


class Workspace(BaseModel):
    """Isolated working directory managed by a WorkspaceProvider.

    `base_ref` is the commit the lane was cut from, None when the provider has no commits (never a
    ref name); `base_name` names the base so that it follows
    the base as it moves (a branch such as `main`); `base_dir` is the base checkout; `env` holds
    optional environment variables the provider merges into node processes run in this workspace.
    """

    lane: str
    path: Path
    branch: str | None = None
    base_ref: str | None = None
    base_name: str | None = None
    base_dir: Path | None = None
    env: dict[str, str] = Field(default_factory=dict)


class FileChange(BaseModel):
    """One file of a `LaneDiff`; `added` and `deleted` are None for a binary file."""

    path: str
    added: int | None = None
    deleted: int | None = None


class LaneDiff(BaseModel):
    """What a lane or a commit changes, as `dop diff` shows it.

    `base` is the commit compared against, `patch` the unified diff with one `diff --git` section per
    change and no content of binary files, `subject` the subject of a shown commit and `problem`
    what the provider could not read, so the diff lacks it. `not_compared` names the files that a
    filter converts and the provider cannot compare without it: those among `files` count no lines,
    the others may or may not have changed.
    """

    base: str
    files: list[FileChange] = Field(default_factory=list)
    patch: str = ""
    subject: str = ""
    problem: str = ""
    not_compared: list[str] = Field(default_factory=list)


class RateWindow(BaseModel):
    """Normalized quota window reported by a harness or subscription API."""

    status: Literal["allowed", "allowed_warning", "rejected"] = "allowed"
    five_hour_util: float | None = None
    five_hour_resets_at: int | None = None
    seven_day_util: float | None = None
    seven_day_resets_at: int | None = None


class SessionRequest(BaseModel):
    """Input handed to a RunnerAdapter for one agent invocation."""

    cwd: Path
    prompt: str
    model: str
    access: AccessLevel = "worktree-write"
    effort: str | None = None
    resume_session_id: str | None = None
    # cumulative totals the resumed session already reported (from the journal; the cost holds
    # measured and estimated parts together); adapters whose runner reports session-cumulative
    # figures subtract them to return this attempt's delta
    prior_tokens: int = 0
    prior_cached_tokens: int = 0
    prior_cost_usd: float = 0.0
    prior_usage: TokenUsage | None = None
    env: dict[str, str] = Field(default_factory=dict)
    # set by the engine when policy.yaml isolates credentials: variables the session runs without;
    # the session's git also runs without credential helpers. None leaves credentials alone.
    withheld_credentials: list[str] | None = None
    name: str = "session"
    kind: str = "agent"
    push_refspec: str | None = None
    artifacts_dir: Path | None = None
    log_path: Path | None = None
    # set by the engine from the routed account in policy.yaml: settings files and hooks
    # (event -> entries) the adapter merges into the session's own settings, in this order
    settings_files: list[Path] = Field(default_factory=list)
    hooks: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    # set by the engine when a sandbox provider enforces `access`: wraps the runner's argv
    wrap_argv: Callable[[list[str]], list[str]] | None = Field(default=None, exclude=True, repr=False)

    def confined(self, argv: list[str]) -> list[str]:
        """`argv` as the session's process runs it: wrapped by the sandbox, if one enforces `access`."""
        return self.wrap_argv(list(argv)) if self.wrap_argv is not None else list(argv)


class TokenUsage(BaseModel):
    """The token split a runner reports for a session: input, output (thinking included), the
    thinking part of the output, cache reads (apart from input), and cache writes."""

    input: int = 0
    output: int = 0
    thinking: int = 0
    cache_read: int = 0
    cache_write: int = 0


class SessionResult(BaseModel):
    """Normalized outcome returned by a RunnerAdapter."""

    ok: bool
    session_id: str | None = None
    text: str = ""
    end_kind: Literal["ok", "limit", "connection", "error", "timeout", "cancelled"] = "ok"
    tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None  # dollar cost the runner reports (None: it reports none)
    usage: TokenUsage | None = None  # token split the runner reports (None: it reports none)
    denials: int = 0
    error: str | None = None
    resume_failed: bool = False
    rate: RateWindow | None = None
    exec_runs: int = 0
    exec_failures: int = 0
    model: str | None = None  # model the runner reports it ran (None: unknown)


class Finding(BaseModel):
    """One finding of a review: an item of a declared `<module>.findings` output.

    `id` names the finding across rounds: the engine gives a finding delivered without one an id
    unique in the run (`F1`, `F2`, ...) when it journals it, and a later round that finds the same
    thing again delivers it under that id."""

    id: str | None = None
    file: str | None = None
    line: int | None = None
    severity: Severity = "medium"
    body: str
    actionable: bool = True


class Verdict(BaseModel):
    """One item of a declared `<module>.verdicts` output: what the node an `on_findings` edge went
    back to says it did with finding `id`, `fixed` or `rejected` with a `reason`. It is the fixing
    agent's claim; the engine checks only that `id` names a finding of the run."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    verdict: Literal["fixed", "rejected"]
    reason: str | None = None

    @model_validator(mode="after")
    def _rejected_has_reason(self) -> Verdict:
        if self.verdict == "rejected" and not (self.reason or "").strip():
            raise ValueError(f"verdict rejected for finding {self.id} needs a reason")
        return self


class TaskPark(BaseModel):
    """The declared output `task.park`: a session met a question only a person can answer.
    `reason` says what the person is asked or must decide; `kind` names the sort of park
    (such as `question` or `decision`) for the board and the reports."""

    reason: str = Field(min_length=1)
    kind: str = Field(min_length=1)


class RouteRequest(BaseModel):
    """Routing query sent to the router before starting a node."""

    kind: str
    tier: str | None = None
    task_id: str | None = None
    model_override: str | None = None
    effort_override: str | None = None
    after_account: str | None = None


class RouteDecision(BaseModel):
    """Routing choice returned by the router."""

    account: str | None = None
    harness: str | None = None
    model: str | None = None
    effort: str | None = None
    flow_override: str | None = None
    experiment: str | None = None
    arm: str | None = None
    route: str | None = None  # the key of the route that chose the account; None for an experiment arm or no route
    prefer: str | None = None  # the route's preference that chose the account; None for an experiment arm
    fallback: bool = False  # True when the account came from the route's `fallback:` list
    busy: bool = False
    wait_seconds: int | None = None
    wait_account: str | None = None  # with `wait_seconds`: the account that frees up first
    refused: bool = False  # no route covers the request: waiting changes nothing, `reason` says why
    reason: str | None = None


EventCallback = Callable[[dict[str, Any]], None]


class DoneTasks(BaseModel):
    """What `TaskProvider.list_done_tasks` found outside `list_tasks`: the done `tasks`, and in
    `unread` how many it could not read. `searched` is False when it could not look through all the
    places that hold done tasks, such as a folder it cannot enter."""

    tasks: list[Task] = Field(default_factory=list)
    unread: int = 0
    searched: bool = True


class StatusRule(Protocol):
    """Maps a board's own status and labels to a `CanonicalStatus`.

    A task provider receives this rule from the core (`TaskProviderWorkflow.rules()`) and derives
    every task's canonical status through it; it imports nothing from `dopflow.rules` and builds
    no status rule of its own.
    """

    def canonical_status(
        self, board_status: str, labels: Sequence[str], status_map: Mapping[str, str | Sequence[str]]
    ) -> CanonicalStatus:
        """Canonical status of a board status plus labels; `status_map` maps canonical -> one board status or a list of them."""
        ...


class TaskProvider(Protocol):
    """Board adapter protocol.

    `append_note(task_id, body)` (optional) appends a note to `task_id` without altering its status
    or labels; `dop board note` calls it and fails on a provider without it. `record_run(task_id,
    run_id)` (optional) records `run_id` in the task's `runs` list on the board so a later run reads
    only the latest earlier run's journal. `commit_writes(reason, *, scope="run")` (optional) puts
    the writes made since the last call under version control, `reason` naming the run they belong
    to and `scope` (`"run"`, `"unit"` or `"wave"`) saying whether a standalone run, a wave's unit
    run or a wave run ended; the engine calls it once when each run ends, however it ends, passes
    `scope` when the method accepts it, and a failure only logs a warning. `list_done_tasks()`
    (optional) returns `DoneTasks`: the done tasks the board keeps outside `list_tasks`, none for a
    board that keeps none, and the number it could not read; `dop board search` reads them, and without the method it says that done tasks
    were not searched. It only reads: the tasks it returns never show up in `list_tasks`, and it
    may be called while another thread writes to the board. `count_unread_tasks()` (optional)
    returns how many tasks `list_tasks` leaves out because they could not be read, or None when
    it cannot tell, such as for a folder of them it cannot enter; `dop board search` says so. It may be called while another thread writes to the board, too."""

    name: str
    contract_version: str
    capabilities: set[str]

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]: ...
    def get_task(self, task_id: str) -> Task:
        """The task `task_id` as the board holds it now.

        Raises:
            KeyError: the board holds no task `task_id`. Any other error means the board could not
                be read, and a wave pool reading the task fails rather than keeping it out.
        """
        ...
    def claim(self, task_id: str, owner: str) -> bool: ...
    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        """Write `status`, append `note`, and with `owner` assign the task to it."""
        ...
    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None: ...
    def add_comment(self, task_id: str, body: str) -> None: ...
    def create_task(self, spec: TaskSpec) -> CreatedTask:
        """Create one task from `spec` and return it with the labels the board dropped.

        Only called when `capabilities` holds `can_create`. `spec.dependencies` holds task IDs only:
        the engine resolves a draft's indices before it calls. The provider picks the new task's ID.

        Args:
            spec: The task to create; `status` is `ready` or `todo`.

        Returns:
            The created task, and in `labels_dropped` each label of `spec` the board cannot hold.

        Raises:
            Exception: The board refused the write; the engine fails the `file-tasks` step with it.
        """
        ...
    def sync(self) -> None:
        """Read the board again, so `list_tasks` and `get_task` show what others changed since the
        last read. Only called when `capabilities` holds `can_sync`."""
        ...
    def check_criteria(self, task_id: str, ac: list[int], dod: list[int]) -> None:
        """Only called when `capabilities` holds `can_check_criteria`."""
        ...


class LaneRelease(BaseModel):
    """What `WorkspaceProvider.release` did with a lane: `released` when it gave the lane back,
    `reason` says why it kept the lane, or what it removed."""

    released: bool
    reason: str


class WorkspaceProvider(Protocol):
    """`release` (optional) gives back the lane of a run that landed, when that is safe; a provider
    without it keeps its lanes. `acquire_branch(branch, base_ref)` (optional) returns a worktree
    checked out on integration branch `branch` (creating it from `base_ref` when absent, reusing an
    existing worktree, and refusing a branch checked out in the base checkout); when a provider
    omits it, the engine falls back to `acquire(f"branch-{branch}", base_ref)`. `checkout_copy(ws,
    label)` and `remove_copy(copy)` (optional) make and delete a disposable checkout of a lane for
    read-only nodes (policy.yaml `enforcement.read_only: disposable-checkout`); the engine fails
    such a node on a provider without them. `diff_stats(ws)` (optional) returns `[(path, added,
    deleted)]` per file the lane changed since it forked from its base, or None when it cannot
    tell (a file that a filter converts and the provider cannot compare without it counts 0 lines,
    and is left out when the provider cannot tell that it changed); the engine builds `diff.files`, `diff.lines` and `diff.touches_tests` from it, and a
    provider without it leaves them to a node's outputs. `lane_diff(lane, base_commit, base_name)`
    and `commit_diff(commit)` (optional, together) serve `dop diff`: `lane_diff` returns the
    `LaneDiff` of the lane's commits, uncommitted and new files against the commit its run started on
    (`base_commit`, else where the lane forks from `base_name`; after a rebase onto a moved
    `base_name`, the new fork), or None when there is no such lane; `commit_diff` returns that of a
    commit against its first parent, or None when the repository lacks it. Both, and `diff_stats`, only read: they leave
    the lane's index, files and the repository's objects as they are and take no lock, as an agent
    may be working in the lane. A provider without them cannot show a diff.
    `commit_stats(ws, since, head)` (optional)
    returns `[(path, added, deleted)]` per file the commits from `since` to `head` change, or None
    when `head` does not build on `since` or the provider cannot tell; the engine journals their sum
    as a node's `commit_size` when the node ends, and a provider without it journals none.
    `contains(ws, commit)` (optional) returns
    whether `commit` is reachable from the workspace's `HEAD` (still in the lane); a provider
    without commits omits it. `dirty(ws)` (optional) returns whether the workspace at `ws.path`
    holds uncommitted changes (staged, unstaged or untracked), or None when the provider cannot
    tell; a provider without commits omits it. `restore(ws, ref, label)` (optional) keeps the
    lane's work as `reset` does, then brings the lane back to the state its `snapshot` `ref` holds,
    commit and uncommitted work, and returns the kept refs; it raises, changing nothing, when it
    cannot. `--on-harness-switch restart` uses it to take a writing node back to its start; without
    it the engine calls `reset` to the node's start HEAD when the node started on a clean
    workspace, and parks the run when it did not. `commits_beyond_base(ws, ref)` and
    `drop_commits(ws, commits, label)` (optional, together) keep a kept unit lane free of other
    work: `commits_beyond_base` returns the commits `ref` (a commit or `HEAD`) reaches and
    `ws.base_ref` does not, parents first, and none for a `ref` that does not resolve;
    `drop_commits` keeps the lane's work as `reset` does, then rebuilds the lane as `ws.base_ref`
    plus its other commits, its uncommitted work in place, and returns the kept refs; it raises,
    leaving the lane unchanged, when it cannot. Before a unit run's first node the engine drops the
    commits an earlier wave lane brought onto its lane, and fails the unit when that raises; a
    provider without them takes a kept lane over as it is. `has_lane(lane)` (optional) returns
    whether the lane `lane` exists, so that `acquire` would continue it rather than create it anew,
    or None when the provider cannot tell; with commits, the lane is its worktree, whatever branch
    that is on, and without one its branch. A pool asks it before it counts on the passes earlier unit runs left on a
    unit lane; without it, or on None, the run journals alone decide what a lane holds. It only
    reads. `landing_branch(base_name)` and
    `landing_checkout(branch)` (optional, together) keep a landing on its target:
    `landing_branch` returns the branch of the base checkout a landing on `base_name` writes
    (`base_name` when it is a branch, else the branch the base checkout is on, None when detached),
    `landing_checkout` the checkout that has `branch` checked out (for None, the base checkout
    while detached), or None. The engine reads the target once as a run starts, and parks a run
    that lands into the base checkout when no checkout has it; a provider without them lands
    wherever the base checkout stands. `main_checkout()` (optional) returns the
    repository's main checkout, the same for the main checkout and every linked worktree of it, or
    None when it names none; `{repo}` in the policy's `paths` is that directory, else the directory
    `dop` runs from. A provider whose `from_repo(repo)` also takes the keyword `worktrees_root` is
    given the directory `paths.worktrees` sets and keeps its lanes there."""

    name: str
    contract_version: str

    def acquire(self, lane: str, base_ref: str) -> Workspace: ...
    def keep(self, ws: Workspace, label: str) -> list[str]: ...
    def reset(self, ws: Workspace, base_ref: str, label: str) -> list[str]: ...
    def snapshot(self, ws: Workspace, label: str) -> str | None:
        """A create-only ref to the workspace state (committed and uncommitted), or None."""
        ...
    def head(self, ws: Workspace) -> str | None:
        """The commit the workspace at `ws.path` stands on, or None when it has none."""
        ...


class RunnerAdapter(Protocol):
    """A runner adapter. One that spawns its session through `SessionRequest.confined(argv)` sets
    `applies_sandbox = True`; the engine refuses a sandboxed node on an adapter without it. One
    that hands `SessionRequest.withheld_credentials` to its process spawner sets
    `withholds_credentials = True`; the engine refuses a credential-isolated node on one without it.
    One that merges `SessionRequest.settings_files` and `SessionRequest.hooks` into its session's
    settings sets `merges_settings = True`; the engine refuses a node whose account names extra
    settings on one without it.

    The `SessionResult` of `run` holds this attempt's figures: an adapter whose runner reports
    session-cumulative totals subtracts `SessionRequest.prior_*`. A session that hit a usage limit
    ends `end_kind="limit"`; one whose runner was stopped by SIGINT or SIGTERM ends `"cancelled"`;
    a `run` cancelled by the engine raises `asyncio.CancelledError`, after closing its session log.
    `dopflow.testing.runner_contract` checks these points against recorded runner output.

    An adapter that booked session-cumulative totals as an attempt's own figures before it
    subtracted them sets `resumed_usage_since` to the first `contract_version` it is built against
    that subtracts them. `dop report` and `dop compare` mark as counted too high every attempt of
    a resumed session that a journal holds from an older contract of this adapter.

    An adapter that writes its session log (`SessionRequest.log_path`) in a format of its own may
    implement `LogDecoder`; `dop tail` then shows that log through it, else as raw lines. With
    `LogReader`, `dop session log` shows the whole log as steps, else as raw lines.

    The router and policy validation ask the adapter about its runner; the registry builds it
    without arguments for that (`dopflow.harnesses.adapter_for`). `default_model` is the model a
    node runs when its account names none. `fixes_effort(model)` says whether the model name
    already fixes the thinking effort, so the session gets no other effort; `default_effort(tier)` is
    the effort of a node of that tier with no effort set, None for the runner's own default. An
    adapter whose runner takes model and effort apart may implement `split_effort(model)`, returning
    the model and the effort a name with an effort suffix runs as; the route then carries both.

    `read_usage(bucket)` returns the account's current `RateWindow`, or None when the runner
    reports none. The router reads it for an account with a `quota_bucket` (passed as `bucket`)
    on every routing decision, and for an account without one (`bucket` None) until one of its
    sessions reports a window. A read that fails may raise: the router logs one warning naming
    the account and the exception's message, and treats the account's utilization as unknown."""

    name: str
    contract_version: str
    supports_subagents: bool
    default_model: str

    def fixes_effort(self, model: str) -> bool: ...
    def default_effort(self, tier: str | None) -> str | None: ...

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult: ...
    def read_usage(self, bucket: str | None = None) -> RateWindow | None: ...


class LogDecoder(Protocol):
    """Optional capability of a `RunnerAdapter`: read its own session log.

    `decode_log_line(line)` turns one line of the session log into one readable line (a tool call,
    the first line of assistant text, …), or returns None for a line not worth showing.
    """

    def decode_log_line(self, line: str) -> str | None: ...


class LogStep(BaseModel):
    """One step of a session as its log holds it, for a person to read (`LogReader`).

    `kind` says what the step is: `session` (the runner started or continued a session, `title` its
    model), `text` (the assistant wrote `text`, Markdown), `tool` (a call of the tool `title` with
    the main input `text` and its `output`) or `result` (the session ended, `title` how, `text` an
    error or a final text no earlier step holds). `failed` marks a failed tool call or session.
    """

    kind: Literal["session", "text", "tool", "result"]
    title: str = ""
    text: str = ""
    output: str = ""
    failed: bool = False


class LogReader(Protocol):
    """Optional capability of a `RunnerAdapter`: read a whole session log as steps.

    `read_log(lines)` returns the steps of the log's lines in order, each tool call together with
    its output and each assistant text whole. It skips lines it does not know, and reads the log of
    a session that still runs. A log can hold several sessions, one after the other.
    """

    def read_log(self, lines: Sequence[str]) -> list[LogStep]: ...


class SessionStats(BaseModel):
    """What a session log says a session took (`SessionStatsReader`): `duration_ms`, `tokens`,
    the dollar cost the runner reported (`cost_usd`), `model`, and the token split (`usage`), each
    None when the log does not say."""

    duration_ms: int | None = None
    tokens: int | None = None
    cost_usd: float | None = None
    model: str | None = None
    usage: TokenUsage | None = None


class SessionStatsReader(Protocol):
    """Optional capability of a `RunnerAdapter`: read what a session log of its runner says the
    session took.

    `read_session_stats(lines)` returns the `SessionStats` of the log's lines, or None when they are
    no log of this runner. `dop feedback --from-session` reads a session log once through it, so
    no report parses a runner's log (ADR-0001 P1). A figure the log does not hold stays None, never 0.
    """

    def read_session_stats(self, lines: Sequence[str]) -> SessionStats | None: ...


class SandboxProvider(Protocol):
    """Enforces node access levels on this machine, selected by `enforcement.sandbox` in policy.yaml.

    Registered under the entry_points group `dopflow.sandboxes`. `enforces(access)` says whether
    the provider confines a node of that access level; `wrap(argv, access=, cwd=)` returns the
    argv that runs `argv` confined to `access` in `cwd`. `dop run` wraps every exec command and
    agent session process of an enforced node with it, and `dop plan` names the provider for those
    nodes.
    """

    name: str
    contract_version: str

    def enforces(self, access: AccessLevel) -> bool: ...
    def wrap(self, argv: list[str], *, access: AccessLevel, cwd: Path) -> list[str]: ...


class RoundStarted(BaseModel):
    """A round starts: a wave run walks its entry flow. `round_id` is the wave run's id and `units`
    the units the intake admitted."""

    kind: Literal["round_started"] = "round_started"
    round_id: str
    units: list[str]


class UnitEnded(BaseModel):
    """A unit ended: `unit_id` is the task of its run `run_id`, `round_id` the wave run it belongs
    to (None for a run outside a wave). `status` is `ok`, `failed`, `parked`, `interrupted` or
    `not_started`; `landed` says whether its lane landed (on the wave lane within a wave). `report`
    is the run's `dop report` data, None for a unit that never started."""

    kind: Literal["unit_ended"] = "unit_ended"
    round_id: str | None = None
    unit_id: str
    run_id: str | None = None
    status: str
    landed: bool = False
    error: str | None = None
    report: dict[str, Any] | None = None


class VerifyResults(BaseModel):
    """What verified one run: the acceptance criteria the review module checked
    (`review.criteria`: `{kind, index, met, ...}`) and the findings it left open (`{file, line,
    severity, body, ...}`), as the run ended."""

    kind: Literal["verify_results"] = "verify_results"
    round_id: str | None = None
    unit_id: str
    run_id: str
    ok: bool
    criteria: list[dict[str, Any]] = Field(default_factory=list)
    open_findings: list[dict[str, Any]] = Field(default_factory=list)


class RoundEnded(BaseModel):
    """A round ended: the wave run `round_id` ended `ok` or not, `landed` on its base or not, with
    the wave run's `dop report` data."""

    kind: Literal["round_ended"] = "round_ended"
    round_id: str
    ok: bool
    landed: bool = False
    error: str | None = None
    units: list[str] = Field(default_factory=list)
    report: dict[str, Any] = Field(default_factory=dict)


class RunLanded(BaseModel):
    """A run's lane landed as `commit`: on its base, or, for a unit run of a round (`round_id`), on
    the wave lane (the wave lands on its base once, later). `findings` are the review findings of the run,
    re-anchored to that commit: a finding whose line lies outside the hunks the landing changed in
    its file moves by the hunks' offset; one inside a changed hunk loses its line and carries
    `changed_during_landing: true`, so it stays a finding of its file."""

    kind: Literal["run_landed"] = "run_landed"
    round_id: str | None = None
    run_id: str
    task_id: str
    commit: str | None = None
    findings: list[dict[str, Any]] = Field(default_factory=list)


NotifierEvent = Annotated[
    RoundStarted | UnitEnded | VerifyResults | RoundEnded | RunLanded, Field(discriminator="kind")
]


class Notifier(Protocol):
    """Turns round and run events into messages, named in policy.yaml under `notifiers`.

    Registered under the entry_points group `dopflow.notifiers`, built without arguments. `notify`
    receives each event once, in the order they happen, on the engine's thread: it blocks every
    running lane until it returns, so it returns quickly (a notifier that sends over a network
    hands the message to its own thread or queue); a notifier that raises is journaled as
    `notifier_failed` and never fails the run or the round. While `notify` runs, the environment
    variable `DOP_RUNS_DIR` holds the absolute runs directory the run writes its journals to.
    """

    name: str
    contract_version: str

    def notify(
        self, event: RoundStarted | UnitEnded | VerifyResults | RoundEnded | RunLanded
    ) -> None: ...
