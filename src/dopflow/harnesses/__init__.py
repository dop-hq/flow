"""Harness adapter registry (`dopflow.harnesses` entry points plus programmatic registration).

An entry point's factory is checked against the contract version (`check_contract`) when it is
loaded; a factory registered in process is checked when it declares a `contract_version`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from importlib.metadata import entry_points
from typing import Any, cast

from dopflow.plugins import check_contract, missing_provider_message
from dopflow.protocols import LogStep, RunnerAdapter, SessionStats

HarnessFactory = Callable[..., RunnerAdapter]

HARNESS_GROUP = "dopflow.harnesses"
HARNESS = "runner adapter"

_REGISTRY: dict[str, HarnessFactory] = {}
# adapters built by `adapter_for`, by name; registering or unregistering a harness empties it
_DECLARED: dict[str, RunnerAdapter | None] = {}


def register_harness(name: str, factory: HarnessFactory) -> None:
    """Register (or replace) a harness factory under `name`."""
    if getattr(factory, "contract_version", None) is not None:
        check_contract(HARNESS, name, factory)
    _REGISTRY[name] = factory
    _DECLARED.clear()


def unregister_harness(name: str) -> None:
    _REGISTRY.pop(name, None)
    _DECLARED.clear()


def available_harnesses() -> list[str]:
    names = set(_REGISTRY)
    names |= {ep.name for ep in entry_points(group=HARNESS_GROUP)}
    return sorted(names)


def resolve_harness(override: str | None, installed: list[str] | None = None) -> str:
    """The harness a run without policy uses: `override` (`--harness`) when given, else the only
    installed harness. With none or several installed, raises ValueError naming them."""
    if override:
        return override
    names = available_harnesses() if installed is None else sorted(installed)
    if len(names) == 1:
        return names[0]
    if not names:
        raise ValueError(
            "no harness is installed; install a runner adapter, an extra of dopflow or a package "
            f"that registers a `{HARNESS_GROUP}` entry point"
        )
    raise ValueError(
        f"several harnesses are installed ({', '.join(names)}) and no policy.yaml routes them; "
        "pass --harness <name>"
    )


def _factory_of(name: str) -> HarnessFactory | None:
    """The factory of the harness registered or installed as `name`, an installed one checked
    against the contract version; None for an unknown name."""
    factory = _REGISTRY.get(name)
    if factory is not None:
        return factory
    for ep in entry_points(group=HARNESS_GROUP):
        if ep.name == name:
            loaded = ep.load()
            check_contract(HARNESS, name, loaded)
            return cast(HarnessFactory, loaded)
    return None


def load_harness(name: str) -> HarnessFactory:
    """The factory of the harness adapter registered as `name`, checked against the contract
    version; raises KeyError for an unknown name and ContractMismatch for an incompatible one."""
    factory = _factory_of(name)
    if factory is None:
        raise KeyError(missing_provider_message("harness", name, available_harnesses(), label="available"))
    return factory


def build_harness(name: str, **kwargs: Any) -> RunnerAdapter:
    """Instantiate the harness adapter registered as `name`."""
    return load_harness(name)(**kwargs)


def adapter_for(name: str) -> RunnerAdapter | None:
    """The adapter registered as `name`, built without arguments, to read what it declares
    (`default_model`, `fixes_effort`, `split_effort`, `default_effort`); None when no adapter of that
    name is installed or it cannot be built. One instance per name is kept."""
    if name not in _DECLARED:
        try:
            _DECLARED[name] = build_harness(name)
        except Exception:  # noqa: BLE001 - an adapter that cannot be built here declares nothing
            _DECLARED[name] = None
    return _DECLARED[name]


def harness_log_decoder(name: str) -> Callable[[str], str | None] | None:
    """The `decode_log_line` of the harness registered as `name` (`LogDecoder`), or None when it
    has none or cannot be built."""
    decode = getattr(adapter_for(name), "decode_log_line", None)
    return decode if callable(decode) else None


def harness_resumed_usage_since(name: str) -> str | None:
    """The `resumed_usage_since` of the harness registered as `name`, or None when it declares none
    or cannot be built."""
    since = getattr(adapter_for(name), "resumed_usage_since", None)
    return since if isinstance(since, str) else None


def harness_session_stats(name: str) -> Callable[[Sequence[str]], SessionStats | None] | None:
    """The `read_session_stats` of the harness registered as `name` (`SessionStatsReader`), or None
    when it has none or cannot be built."""
    read = getattr(adapter_for(name), "read_session_stats", None)
    return read if callable(read) else None


def harness_log_reader(name: str) -> Callable[[Sequence[str]], list[LogStep]] | None:
    """The `read_log` of the harness registered as `name` (`LogReader`), or None when it has none
    or cannot be built."""
    read = getattr(adapter_for(name), "read_log", None)
    return read if callable(read) else None
