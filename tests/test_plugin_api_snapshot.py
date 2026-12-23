"""The plugin API snapshot tracks every protocol, model and export of `dopflow.plugin` against
`CONTRACT_VERSION`, failing when the API changes while `CONTRACT_VERSION` stays unchanged."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "plugin_api_snapshot.py"
SNAPSHOT = ROOT / "tests" / "data" / "plugin_api_snapshot.json"


def _mod() -> Any:
    assert SCRIPT.is_file(), f"missing snapshot script: {SCRIPT}"
    spec = importlib.util.spec_from_file_location("plugin_api_snapshot", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plugin_api_matches_tracked_snapshot() -> None:
    """The live `dopflow.plugin` API matches the tracked snapshot and its `CONTRACT_VERSION`."""
    mod = _mod()
    assert SNAPSHOT.is_file(), f"missing tracked snapshot: {SNAPSHOT}"
    recorded = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    live = mod.snapshot_api()
    error = mod.check_snapshot(recorded, live)
    assert error is None, error


def test_a_class_of_pathlib_has_one_spelling_on_every_python() -> None:
    """Python 3.13 defines the `pathlib` classes in `pathlib._local`."""
    local = type("Path", (), {"__module__": "pathlib._local"})
    assert _mod()._format_annotation(list[local]) == "list[pathlib.Path]"


def test_snapshot_covers_every_exported_protocol_and_model() -> None:
    from dopflow import plugin

    mod = _mod()
    snap = mod.snapshot_api()
    assert snap["contract_version"] == plugin.CONTRACT_VERSION
    expected_names = {name for name in plugin.__all__ if name != "CONTRACT_VERSION"}
    assert set(snap["exports"]) == expected_names
    # Spot-check a protocol method, protocol property, Pydantic model field, and dataclass field
    assert "canonical_status" in snap["exports"]["StatusRule"]["methods"]
    assert "tasks" in snap["exports"]["TaskProviderWorkflow"]["properties"]
    assert "meta" in snap["exports"]["Task"]["fields"]
    assert "returncode" in snap["exports"]["ProcessResult"]["fields"]


def test_changed_protocol_signature_without_version_bump_fails_and_names_member() -> None:
    mod = _mod()
    recorded = mod.snapshot_api()
    live = copy.deepcopy(recorded)
    live["exports"]["StatusRule"]["methods"]["canonical_status"] = (
        "def (self, board_status: str, labels: Sequence[str], status_map: Mapping[str, str]) -> CanonicalStatus"
    )
    error = mod.check_snapshot(recorded, live)
    assert error is not None
    assert "CONTRACT_VERSION" in error
    assert "StatusRule.canonical_status" in error


def test_changed_model_field_without_version_bump_fails_and_names_member() -> None:
    mod = _mod()
    recorded = mod.snapshot_api()
    live = copy.deepcopy(recorded)
    live["exports"]["Task"]["fields"]["meta"]["type"] = "dict[str, str]"
    live["exports"]["Task"]["fields"]["extra_field"] = {"required": True, "type": "int"}
    error = mod.check_snapshot(recorded, live)
    assert error is not None
    assert "CONTRACT_VERSION" in error
    assert "Task.meta" in error
    assert "Task.extra_field" in error


def test_added_or_removed_export_without_version_bump_fails_and_names_symbol() -> None:
    mod = _mod()
    recorded = mod.snapshot_api()
    live = copy.deepcopy(recorded)
    del live["exports"]["LaneRelease"]
    live["exports"]["NewProtocol"] = {"kind": "protocol", "attributes": {}, "properties": {}, "methods": {}}
    error = mod.check_snapshot(recorded, live)
    assert error is not None
    assert "LaneRelease" in error
    assert "NewProtocol" in error


def test_bumped_contract_version_with_stale_snapshot_asks_for_refresh() -> None:
    mod = _mod()
    recorded = mod.snapshot_api()
    live = copy.deepcopy(recorded)
    live["contract_version"] = "99.0"
    live["exports"]["Task"]["fields"]["meta"]["type"] = "dict[str, str]"
    error = mod.check_snapshot(recorded, live)
    assert error is not None
    assert "99.0" in error
    assert "scripts/plugin_api_snapshot.py" in error
    assert "Task.meta" in error


def test_script_refreshes_snapshot_and_check_flag_validates_it(tmp_path: Path) -> None:
    mod = _mod()
    out = tmp_path / "plugin_api_snapshot.json"
    assert mod.main(["--output", str(out)]) == 0
    assert out.is_file()
    assert mod.main(["--check", "--output", str(out)]) == 0

    # Tamper with the snapshot so --check fails
    data = json.loads(out.read_text(encoding="utf-8"))
    data["exports"]["Task"]["fields"]["id"]["type"] = "int"
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert mod.main(["--check", "--output", str(out)]) == 1
