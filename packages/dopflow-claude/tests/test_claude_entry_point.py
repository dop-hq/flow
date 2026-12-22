"""The claude distribution registers its adapter in the `dopflow.harnesses` group."""

from importlib.metadata import entry_points

from dopflow.harnesses import build_harness
from dopflow_claude.harness import ClaudeHarness


def test_the_distribution_registers_the_claude_harness() -> None:
    [ep] = [ep for ep in entry_points(group="dopflow.harnesses") if ep.name == "claude"]
    assert ep.dist is not None and ep.dist.name == "dopflow-claude"
    assert ep.load() is ClaudeHarness
    assert isinstance(build_harness("claude"), ClaudeHarness)
