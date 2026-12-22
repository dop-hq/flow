"""Routing is internal: no DecisionPolicy plugin protocol, no entry-point group."""

import tomllib
from pathlib import Path

from dopflow import protocols
from dopflow.routing import PolicyRouter

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_declares_no_decision_policies_group() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "dopflow.decision_policies" not in data["project"].get("entry-points", {})


def test_protocols_has_no_decision_policy() -> None:
    assert not hasattr(protocols, "DecisionPolicy")
    assert PolicyRouter.__module__ == "dopflow.routing"
    assert (ROOT / "src" / "dopflow" / "routing.py").is_file()
    assert not (ROOT / "src" / "dopflow" / "decision.py").exists()


def test_no_imports_name_dopflow_decision() -> None:
    for tree in (ROOT / "src", ROOT / "tests"):
        for path in tree.rglob("*.py"):
            if path == Path(__file__).resolve():
                continue
            text = path.read_text()
            assert "dopflow.decision" not in text, path


def test_docs_name_routing_py_not_decision_py() -> None:
    adr = (ROOT / "docs" / "adr" / "0001-architecture.md").read_text()
    assert "decision.py" not in adr
    architecture = (ROOT / "docs" / "reference" / "architecture.md").read_text()
    assert "routing.py" in architecture
    assert "decision.py" not in architecture
    assert "decision.py" not in (ROOT / "CONTEXT.md").read_text()
    assert "src/dopflow/routing.py" in (ROOT / "docs" / "reference" / "policy.md").read_text()
    assert "decision.py" not in (ROOT / "docs" / "reference" / "policy.md").read_text()


def test_docs_name_no_decision_policy_extension_point() -> None:
    docs = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
    adr = ROOT / "docs" / "adr" / "0001-architecture.md"
    for doc in docs:
        if doc == adr:
            continue
        text = doc.read_text()
        assert "DecisionPolicy" not in text, doc
        assert "dopflow.decision_policies" not in text, doc
