"""Contract kit for `WorkspaceProvider`s: checks of the behaviour `dopflow.plugin.WorkspaceProvider`
promises, including optional `release`, `checkout_copy`/`remove_copy`, `has_lane` and `diff_stats`.

A provider package describes its provider in a `WorkspaceProviderContractCase` and runs every check,
for example with pytest:

    @pytest.mark.parametrize("check", WORKSPACE_PROVIDER_CONTRACT_CHECKS, ids=lambda c: c.__name__)
    def test_contract(check, tmp_path):
        check(MY_CASE, tmp_path)

A check returns None when the provider meets that point and raises AssertionError when it does not.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dopflow.plugin import LaneRelease, Workspace, WorkspaceProvider
from dopflow.plugins import contract_compatible


@dataclass
class WorkspaceProviderContractCase:
    """A `WorkspaceProvider` under the contract.

    `make_provider(tmp_dir)` builds a provider on a fresh root/repository inside `tmp_dir` and
    returns `(provider, base_ref)`. `has_commits` says whether the provider tracks commits
    (`base_ref` and `head(ws)` are commit SHAs, `snapshot` returns a ref). `resets_files` says
    whether `reset` restores the lane directory to `base_ref` after keeping changes.
    `has_from_repo` says whether the class exposes the entry-point constructor hook `from_repo`.
    """

    name: str
    make_provider: Callable[[Path], tuple[WorkspaceProvider, str]]
    has_commits: bool = False
    resets_files: bool = False
    has_from_repo: bool = False


def _fresh(tmp_path: Path, label: str) -> Path:
    path = tmp_path / label
    path.mkdir(parents=True, exist_ok=False)
    return path


def check_declares_identity_and_contract(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """The provider names itself, declares a compatible `contract_version`, and (for entry-point
    providers) defines `from_repo`."""
    provider, _ = case.make_provider(_fresh(tmp_path, "id"))
    assert isinstance(provider.name, str) and provider.name, "provider.name is a non-empty string"
    assert isinstance(provider.contract_version, str) and contract_compatible(provider.contract_version), (
        f"incompatible contract_version: {provider.contract_version!r}"
    )
    if case.has_from_repo:
        assert callable(getattr(type(provider), "from_repo", None)), (
            "an entry-point workspace provider defines `from_repo`"
        )


def check_acquires_and_reuses_a_lane(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """`acquire` returns a `Workspace` whose `path` is an existing directory, and re-acquiring the
    same lane reuses it."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "acquire"))
    ws = provider.acquire("lane-contract", base_ref)
    assert isinstance(ws, Workspace)
    assert ws.lane == "lane-contract"
    assert ws.path.is_dir(), f"acquired workspace path must be an existing directory: {ws.path}"
    assert ws.base_name, "workspace reports base_name"
    assert ws.base_dir is not None and ws.base_dir.is_dir(), "workspace reports base_dir"
    again = provider.acquire("lane-contract", base_ref)
    assert again.path.resolve() == ws.path.resolve(), "re-acquiring the same lane reuses its path"


def check_reports_head_and_snapshot(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """`head` and `snapshot` match whether the provider tracks commits, and `snapshot` leaves the
    lane's files untouched."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "head"))
    ws = provider.acquire("lane-snap", base_ref)
    marker = ws.path / "contract-snap.txt"
    marker.write_text("hello\n", encoding="utf-8")
    head = provider.head(ws)
    snap = provider.snapshot(ws, "run/T-1/step-1")
    if case.has_commits:
        assert isinstance(head, str) and head, "commit-backed provider reports a non-empty head"
        assert ws.base_ref is not None and ws.base_ref, "commit-backed provider sets ws.base_ref"
        assert isinstance(snap, str) and snap, "commit-backed provider returns a snapshot ref"
    else:
        assert head is None, "provider without commits returns head=None"
        assert ws.base_ref is None, "provider without commits sets ws.base_ref=None"
        assert snap is None, "provider without commits returns snapshot=None"
    assert marker.read_text(encoding="utf-8") == "hello\n", "snapshot leaves lane files untouched"


def check_keeps_and_resets_without_losing_work(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """`keep` records refs without altering the lane, never overwrites an existing ref, and `reset`
    returns kept refs (and restores the lane when `resets_files` is True)."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "reset"))
    ws = provider.acquire("lane-reset", base_ref)
    dirty = ws.path / "contract-wip.txt"
    dirty.write_text("v1\n", encoding="utf-8")
    kept1 = provider.keep(ws, "contract-label")
    assert isinstance(kept1, list) and all(isinstance(r, str) for r in kept1)
    assert dirty.read_text(encoding="utf-8") == "v1\n", "keep leaves the working tree untouched"

    if case.resets_files:
        assert kept1, "commit-backed provider keeps uncommitted changes on a ref"
        dirty.write_text("v2\n", encoding="utf-8")
        kept2 = provider.keep(ws, "contract-label")
        assert kept2 and set(kept2).isdisjoint(kept1), "keep never overwrites an existing ref"
        reset_refs = provider.reset(ws, ws.base_ref or base_ref, "contract-reset")
        assert isinstance(reset_refs, list) and reset_refs
        assert not dirty.exists(), "reset cleans untracked files after keeping them"
    else:
        reset_refs = provider.reset(ws, base_ref, "contract-reset")
        assert isinstance(reset_refs, list)


def check_restore_returns_to_a_snapshot_when_supported(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """Optional `restore` keeps the lane's work, then brings its files back to a `snapshot` of it."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "restore"))
    restore = getattr(provider, "restore", None)
    if restore is None:
        return
    ws = provider.acquire("lane-restore", base_ref)
    before = ws.path / "contract-before.txt"
    before.write_text("v1\n", encoding="utf-8")
    head = provider.head(ws)
    snap = provider.snapshot(ws, "contract/restore-start")
    assert snap, "a provider with restore takes snapshots"
    before.write_text("v2\n", encoding="utf-8")
    after = ws.path / "contract-after.txt"
    after.write_text("new\n", encoding="utf-8")
    refs = restore(ws, snap, "contract-restore")
    assert isinstance(refs, list) and refs, "restore keeps the lane's work first"
    assert before.read_text(encoding="utf-8") == "v1\n", "restore brings back uncommitted work"
    assert not after.exists(), "restore removes what the snapshot does not hold"
    assert provider.head(ws) == head


def check_drops_commits_only_as_a_pair_when_supported(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """Optional `commits_beyond_base` and `drop_commits` come together: a fresh lane holds no commit
    beyond its base, an unknown ref none either, and dropping none keeps the lane's files."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "drop"))
    beyond = getattr(provider, "commits_beyond_base", None)
    drop = getattr(provider, "drop_commits", None)
    if beyond is None and drop is None:
        return
    assert beyond is not None and drop is not None, "commits_beyond_base and drop_commits must be provided together"
    ws = provider.acquire("lane-drop", base_ref)
    assert beyond(ws, "HEAD") == [], "a fresh lane holds no commit beyond its base"
    assert beyond(ws, "0" * 40) == [], "a ref that does not resolve holds no commit"
    wip = ws.path / "contract-wip.txt"
    wip.write_text("wip\n", encoding="utf-8")
    head = provider.head(ws)
    refs = drop(ws, [], "contract-drop")
    assert isinstance(refs, list) and refs, "drop_commits keeps the lane's work first"
    assert wip.read_text(encoding="utf-8") == "wip\n", "uncommitted work stays in the lane"
    assert provider.head(ws) == head


def check_has_lane_follows_the_lane_when_supported(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """Optional `has_lane` never says a lane exists that was not acquired, nor that an acquired one
    is gone; None says it cannot tell."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "has-lane"))
    has_lane = getattr(provider, "has_lane", None)
    if has_lane is None:
        return
    assert has_lane("lane-contract") in (False, None), "a lane nobody acquired does not exist"
    provider.acquire("lane-contract", base_ref)
    assert has_lane("lane-contract") in (True, None), "an acquired lane exists"


def check_landing_checkout_has_the_landing_branch_when_supported(
    case: WorkspaceProviderContractCase, tmp_path: Path
) -> None:
    """Optional `landing_branch` and `landing_checkout` come together: the branch a landing on the
    base writes is checked out where `landing_checkout` says."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "landing"))
    branch_of = getattr(provider, "landing_branch", None)
    checkout_of = getattr(provider, "landing_checkout", None)
    if branch_of is None and checkout_of is None:
        return
    assert branch_of is not None and checkout_of is not None, (
        "landing_branch and landing_checkout must be provided together"
    )
    ws = provider.acquire("lane-landing", base_ref)
    branch = branch_of(ws.base_name or base_ref)
    if branch is None:
        return
    checkout = checkout_of(branch)
    assert isinstance(checkout, Path) and checkout.is_dir(), "the landing branch is checked out somewhere"
    assert checkout_of("contract-no-such-branch") is None


def check_release_reports_a_lane_release_when_supported(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """An optional `release` returns a `LaneRelease` with a boolean `released` and a non-empty `reason`."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "release"))
    release = getattr(provider, "release", None)
    if release is None:
        return
    ws = provider.acquire("lane-release", base_ref)
    result = release(ws)
    assert isinstance(result, LaneRelease), "release returns a LaneRelease"
    assert isinstance(result.released, bool) and result.reason, "LaneRelease carries released and a reason"


def check_disposable_copy_isolates_writes_when_supported(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """Optional `checkout_copy` and `remove_copy` expose the lane's files at a different path, keep
    writes out of the lane, and remove the copy cleanly."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "copy"))
    checkout_copy = getattr(provider, "checkout_copy", None)
    remove_copy = getattr(provider, "remove_copy", None)
    if checkout_copy is None and remove_copy is None:
        return
    assert checkout_copy is not None and remove_copy is not None, (
        "checkout_copy and remove_copy must be provided together"
    )
    ws = provider.acquire("lane-copy", base_ref)
    lane_file = ws.path / "lane-file.txt"
    lane_file.write_text("original\n", encoding="utf-8")
    copy = checkout_copy(ws, "contract/copy-1")
    assert isinstance(copy, Workspace)
    assert copy.path.resolve() != ws.path.resolve(), "checkout_copy must return a different path"
    assert copy.path.is_dir(), "checkout_copy path must exist"
    assert (copy.path / "lane-file.txt").read_text(encoding="utf-8") == "original\n"
    (copy.path / "lane-file.txt").write_text("scribbled\n", encoding="utf-8")
    (copy.path / "stray.txt").write_text("stray\n", encoding="utf-8")
    assert lane_file.read_text(encoding="utf-8") == "original\n", "writes in the copy must not reach the lane"
    assert not (ws.path / "stray.txt").exists(), "new files in the copy must not reach the lane"
    remove_copy(copy)
    assert not copy.path.exists(), "remove_copy deletes the disposable copy"
    assert lane_file.read_text(encoding="utf-8") == "original\n", "remove_copy leaves the lane intact"


def check_diff_stats_shape_when_supported(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """Optional `diff_stats` returns None or a list of `(path, added, deleted)` tuples."""
    provider, base_ref = case.make_provider(_fresh(tmp_path, "diff"))
    diff_stats = getattr(provider, "diff_stats", None)
    if diff_stats is None:
        return
    ws = provider.acquire("lane-diff", base_ref)
    (ws.path / "diff-sample.txt").write_text("one\ntwo\n", encoding="utf-8")
    stats = diff_stats(ws)
    if stats is None:
        return
    assert isinstance(stats, list)
    for entry in stats:
        assert isinstance(entry, tuple) and len(entry) == 3
        path, added, deleted = entry
        assert isinstance(path, str) and isinstance(added, int) and isinstance(deleted, int)
        assert added >= 0 and deleted >= 0


WORKSPACE_PROVIDER_CONTRACT_CHECKS: list[Callable[[WorkspaceProviderContractCase, Path], None]] = [
    check_declares_identity_and_contract,
    check_acquires_and_reuses_a_lane,
    check_reports_head_and_snapshot,
    check_keeps_and_resets_without_losing_work,
    check_restore_returns_to_a_snapshot_when_supported,
    check_drops_commits_only_as_a_pair_when_supported,
    check_has_lane_follows_the_lane_when_supported,
    check_landing_checkout_has_the_landing_branch_when_supported,
    check_release_reports_a_lane_release_when_supported,
    check_disposable_copy_isolates_writes_when_supported,
    check_diff_stats_shape_when_supported,
]


def check_workspace_provider_contract(case: WorkspaceProviderContractCase, tmp_path: Path) -> None:
    """Run every check of `WORKSPACE_PROVIDER_CONTRACT_CHECKS` against `case`, each in its own directory."""
    for check in WORKSPACE_PROVIDER_CONTRACT_CHECKS:
        check(case, tmp_path / check.__name__)
