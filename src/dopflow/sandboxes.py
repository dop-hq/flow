"""Sandbox provider registry: `none` plus the `dopflow.sandboxes` entry points.

`none` is the only name dopflow knows itself; it enforces nothing and changes nothing in the
environment. Regexes over commands and client-side git hooks are no boundary, so dopflow ships no
provider built on them.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import cast

from dopflow.plugins import check_contract
from dopflow.protocols import SandboxProvider

SANDBOX_GROUP = "dopflow.sandboxes"
NO_SANDBOX = "none"
NOT_ENFORCED = "not enforced"


def available_sandboxes() -> list[str]:
    """`none` followed by the installed sandbox providers, sorted."""
    installed = {ep.name for ep in entry_points(group=SANDBOX_GROUP)} - {NO_SANDBOX}
    return [NO_SANDBOX, *sorted(installed)]


def load_sandbox(name: str) -> SandboxProvider | None:
    """The provider registered as `name`; None for `none`."""
    if name == NO_SANDBOX:
        return None
    for ep in entry_points(group=SANDBOX_GROUP):
        if ep.name == name:
            factory = ep.load()
            check_contract("sandbox provider", name, factory)
            return cast(SandboxProvider, factory())
    raise KeyError(f"unknown sandbox provider '{name}' (installed: {', '.join(available_sandboxes())})")


# node types whose processes dopflow spawns itself and can therefore wrap
CONFINABLE_NODE_TYPES = frozenset({"exec", "agent"})


def confining(node_type: str, access: str, sandbox: SandboxProvider | None) -> SandboxProvider | None:
    """The sandbox that confines a node of `node_type` and `access`, or None.

    `dop run` wraps exactly the nodes this returns a provider for, and `dop plan` reports from the
    same answer, so plan and run cannot diverge.
    """
    if sandbox is None or node_type not in CONFINABLE_NODE_TYPES:
        return None
    return sandbox if sandbox.enforces(access) else None  # type: ignore[arg-type]


def enforcement_of(node_type: str, access: str, sandbox: SandboxProvider | None) -> str:
    """How a node is enforced: the confining provider's name, or `not enforced`."""
    confined_by = confining(node_type, access, sandbox)
    return confined_by.name if confined_by is not None else NOT_ENFORCED


# access levels below `lane-push`: nodes at these levels have no reason to hold push credentials
CREDENTIAL_FREE_ACCESS = frozenset({"read-only", "worktree-write", "base-write"})
CREDENTIALS_WITHHELD = "push credentials withheld from env"


def withheld_credentials(node_type: str, access: str, withheld: list[str] | None) -> list[str] | None:
    """The variables a node of `node_type` and `access` runs without, or None if it keeps them.

    `withheld` is the list policy.yaml isolates (`enforcement.withheld_credentials()`); None means
    credentials are not isolated. Every node below `lane-push` whose process dopflow spawns loses
    them, exec nodes included: an exec node such as the gate runs code an agent wrote. `dop run`
    and `dop plan` both decide here.
    """
    if withheld is None or node_type not in CONFINABLE_NODE_TYPES or access not in CREDENTIAL_FREE_ACCESS:
        return None
    return list(withheld)


DISPOSABLE_CHECKOUT = "disposable-checkout"
DISPOSABLE = "disposable checkout"


def disposable(node_type: str, access: str, read_only: str | None) -> bool:
    """Whether a node of `node_type` and `access` runs in a disposable checkout of its lane.

    `read_only` is policy.yaml's `enforcement.read_only`. Only read-only nodes whose processes
    dopflow spawns run there; `dop run` and `dop plan` both decide here.
    """
    return read_only == DISPOSABLE_CHECKOUT and access == "read-only" and node_type in CONFINABLE_NODE_TYPES


def makes_copies(workspace: object) -> bool:
    """Whether a workspace provider makes disposable checkouts (`checkout_copy` and `remove_copy`)."""
    return getattr(workspace, "checkout_copy", None) is not None and getattr(workspace, "remove_copy", None) is not None


def workspace_name(workspace: object) -> str:
    return str(getattr(workspace, "name", "none"))


def checkout_of(node_type: str, access: str, read_only: str | None, workspace: object) -> str | None:
    """Where `dop plan` says a node runs, when not simply in its lane: `disposable checkout`, or,
    when the workspace provider makes no copies, that the node fails as `dop run` fails it."""
    if not disposable(node_type, access, read_only):
        return None
    if makes_copies(workspace):
        return DISPOSABLE
    return f"{DISPOSABLE} unsupported by workspace '{workspace_name(workspace)}': node fails"


def enforcement_label(
    node_type: str,
    access: str,
    sandbox: SandboxProvider | None,
    *,
    checkout: str | None = None,
    withheld: list[str] | None = None,
) -> str:
    """How `dop plan` shows a node's enforcement: the confining provider and `checkout` (from
    `checkout_of()`), else `not enforced`; then `push credentials withheld from env` when the node
    runs without them."""
    confined_by = confining(node_type, access, sandbox)
    parts = [confined_by.name] if confined_by is not None else []
    if checkout is not None:
        parts.append(checkout)
    label = ", ".join(parts) or NOT_ENFORCED
    if withheld_credentials(node_type, access, withheld) is not None:
        label += f", {CREDENTIALS_WITHHELD}"
    return label
